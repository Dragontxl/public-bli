"""B站（哔哩哔哩）专栏文章无头投稿脚本

复用 pexel-remotion 项目的登录/Cookie 方案：B 站 Cookie（含 SESSDATA、bili_jct）
由本地扫码脚本导出并存入 R2，本脚本在 CI 中从 R2 下载 Cookie，用 Playwright
无头浏览器打开专栏投稿页，自动填写标题、正文、分类、标签并发布。

投稿页面：https://member.bilibili.com/platform/upload/text/new-edit

流程：
1. 从 R2 下载最新盘前纪要 txt 与 B 站 Cookie
2. 解析 txt：首行为标题，正文转富文本 HTML
3. 启动无头浏览器，注入 Cookie，打开专栏投稿页
4. 检测登录态、关闭弹窗
5. 填写标题、正文（Quill 富文本编辑器）、分类、标签
6. 选择 AI 创作声明
7. 点击发布，等待文章创建成功，从接口响应/页面获取文章 cvid
8. 输出发布结果

用法（CI 调用）：
    python -m src.bilibili_article_uploader \
        --work-dir ./bili_work \
        --panq-file ./panq.txt \
        --cookies-path ./cookies.json
"""

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

import config


# ── txt → 富文本 HTML ──────────────────────────────────────────────────

def parse_panq_file(txt_path: str) -> tuple[str, str]:
    """解析盘前纪要 txt，返回 (标题, 正文HTML)。

    标题取首行；正文按行转 HTML：
    - 章节标题（如「一、大势与宏观」）→ <h3>
    - 列表项（- 开头）→ <p>• ...</p>
    - 普通段落 → <p>
    - 空行跳过（用于分段）
    """
    with open(txt_path, "r", encoding="utf-8") as f:
        content = f.read()

    lines = content.splitlines()
    # 去掉首部可能的空行
    while lines and not lines[0].strip():
        lines.pop(0)

    title = lines[0].strip() if lines else "盘前纪要"
    # 标题过长截断（B 站标题建议 30 字以内，最多 40 字）
    if len(title) > 40:
        title = title[:40]

    body_lines = lines[1:]
    html_parts = []
    for raw in body_lines:
        line = raw.rstrip()
        stripped = line.strip()
        if not stripped:
            continue
        # 章节标题：一、二、三... / 1. 2. 3.
        if re.match(r"^[一二三四五六七八九十]+、", stripped) or re.match(r"^\d+\.\s*\S", stripped) and len(stripped) < 30:
            html_parts.append(f"<h3>{_escape(stripped)}</h3>")
        # 列表项
        elif stripped.startswith("- ") or stripped.startswith("• "):
            html_parts.append(f"<p>• {_escape(stripped.lstrip('-• ').strip())}</p>")
        # 表格分隔行跳过（tab 分隔的表头分隔）
        elif re.match(r"^[-:|\s]+$", stripped):
            continue
        # 普通段落
        else:
            html_parts.append(f"<p>{_escape(stripped)}</p>")

    body_html = "\n".join(html_parts)
    return title, body_html


def _escape(text: str) -> str:
    """简单 HTML 转义，避免正文里的尖括号破坏结构。"""
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


# ── Playwright 专栏投稿 ─────────────────────────────────────────────────

class BilibiliArticleUploader:
    """B站专栏文章无头投稿器（Playwright 实现）"""

    def __init__(
        self,
        title: str,
        content_html: str,
        tags: list,
        cookies_path: str,
        category_id: str = "",
        ai_declaration: bool = True,
        work_dir: str = "./bili_work",
        headless: bool = True,
    ):
        self.title = title
        self.content_html = content_html
        self.tags = tags
        self.cookies_path = cookies_path
        self.category_id = category_id or config.ARTICLE_CATEGORY_ID
        self.ai_declaration = ai_declaration
        self.work_dir = work_dir
        self.headless = headless
        self.playwright = None
        self.browser = None
        self.context = None
        self.page = None
        self.article_cvid = None
        self._submit_api_responses = []

    def run(self):
        """执行投稿，返回 (cvid, url) 或 (None, None)"""
        self._launch()
        try:
            self._inject_cookies(self.cookies_path)
            self._navigate()
            self._check_login()
            self._close_notification()
            self._fill_title()
            self._fill_content()
            self._select_category()
            self._fill_tags()
            if self.ai_declaration:
                self._select_ai_declaration()
            self._submit()
            cvid = self._wait_for_cvid()
            url = f"https://www.bilibili.com/read/cv{cvid}" if cvid else None
            return cvid, url
        finally:
            self._close()

    # ---- 截图 ----
    def _take_screenshot(self, name, full_page=False):
        try:
            os.makedirs(self.work_dir, exist_ok=True)
            path = os.path.join(self.work_dir, f"{name}.png")
            self.page.screenshot(path=path, full_page=full_page)
            print(f"  📸 截图已保存: {path}")
        except Exception as e:
            print(f"  ⚠️ 截图失败: {e}")

    # ---- 启动浏览器 ----
    def _launch(self):
        from playwright.sync_api import sync_playwright

        self.playwright = sync_playwright().start()
        self.browser = self.playwright.chromium.launch(
            headless=self.headless,
            args=[
                "--no-sandbox",
                "--disable-gpu",
                "--no-first-run",
                "--no-default-browser-check",
                "--start-maximized",
                "--disable-background-networking",
                "--disable-popup-blocking",
            ],
        )
        self.context = self.browser.new_context(
            viewport={"width": 1920, "height": 1080},
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        )
        self.page = self.context.new_page()
        # 反检测：隐藏 navigator.webdriver
        self.page.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
        )
        # 监听投稿接口响应，直接拿文章 cvid
        self.page.on("response", self._on_submit_response)
        print("  🚀 浏览器已启动")

    def _on_submit_response(self, response):
        """记录专栏投稿接口响应"""
        try:
            url = response.url
            # 专栏投稿接口可能包含 /x/article/ 或 /platform/upload/text
            if "/x/article/" in url and ("add" in url or "create" in url or "publish" in url):
                self._submit_api_responses.append(response)
                print(f"  📡 捕获专栏投稿接口响应: {response.status} {url[:100]}")
            elif "/platform/upload/text" in url and response.request.method == "POST":
                self._submit_api_responses.append(response)
                print(f"  📡 捕获专栏投稿接口响应: {response.status} {url[:100]}")
        except Exception:
            pass

    # ---- Cookie 注入 ----
    def _inject_cookies(self, cookies_json_path):
        """从 JSON 文件注入 Cookie"""
        with open(cookies_json_path, "r", encoding="utf-8") as f:
            cookies = json.load(f)

        playwright_cookies = []
        for c in cookies:
            cookie = {
                "name": c["name"],
                "value": c["value"],
                "domain": c.get("domain", ".bilibili.com"),
                "path": c.get("path", "/"),
                "secure": c.get("secure", True),
            }
            same_site = c.get("sameSite", "Lax")
            if same_site in ("Strict", "Lax", "None"):
                cookie["sameSite"] = same_site
            else:
                cookie["sameSite"] = "Lax"
            playwright_cookies.append(cookie)

        self.context.add_cookies(playwright_cookies)
        sessdata = any(c["name"] == "SESSDATA" for c in playwright_cookies)
        bili_jct = any(c["name"] == "bili_jct" for c in playwright_cookies)
        print(f"  🍪 已注入 {len(playwright_cookies)} 个 Cookie (SESSDATA={sessdata}, bili_jct={bili_jct})")

    # ---- 导航 ----
    def _navigate(self):
        self.page.goto(config.BILI_ARTICLE_UPLOAD_URL, wait_until="domcontentloaded", timeout=config.BROWSER_TIMEOUT_MS)
        time.sleep(3)
        print(f"  🌐 已打开专栏投稿页: {self.page.url}")
        self._take_screenshot("01_navigate", full_page=True)

    def _check_login(self):
        """登录态检测：若跳转到登录页则失败"""
        url = self.page.url
        if "passport.bilibili.com/login" in url or "passport.bilibili.com/sso" in url:
            raise RuntimeError(f"登录态失效，页面被重定向到登录页: {url}")
        login_form = self.page.query_selector("input[type='password']")
        if login_form:
            raise RuntimeError("登录态失效，页面出现登录表单")
        print("  ✅ 登录态正常")
        self._take_screenshot("02_login_check", full_page=True)

    def _close_notification(self):
        """关闭通知弹窗（若有）"""
        self._take_screenshot("03_before_close_notification")
        selectors = [
            'button:has-text("知道了")',
            'button:has-text("暂不设置")',
            '.close-btn',
            '[class*="close"]',
        ]
        for sel in selectors:
            try:
                el = self.page.query_selector(sel)
                if el and el.is_visible():
                    el.click(timeout=2000)
                    print("  🔕 已关闭通知弹窗")
                    time.sleep(1)
                    self._take_screenshot("03_after_close_notification")
                    return
            except Exception:
                continue
        self._take_screenshot("03_after_close_notification_none")

    # ---- 填写标题 ----
    def _fill_title(self):
        """填写标题"""
        print(f"  ✏️ 填写标题: {self.title}")
        self._take_screenshot("04_before_fill_title", full_page=True)
        for attempt in range(5):
            try:
                # 专栏标题输入框 placeholder 通常含「标题」
                title_input = self.page.query_selector('input[placeholder*="标题"]')
                if not title_input:
                    title_input = self.page.query_selector('input[type="text"]')
                if not title_input:
                    time.sleep(2)
                    continue
                title_input.fill(self.title)
                self.page.evaluate("""() => {
                    const el = document.querySelector('input[placeholder*="标题"]') || document.querySelector('input[type="text"]');
                    if (el) {
                        el.dispatchEvent(new Event('input', { bubbles: true }));
                        el.dispatchEvent(new Event('change', { bubbles: true }));
                    }
                }""")
                print(f"  ✅ 标题已填写: {self.title[:40]}")
                self._take_screenshot("04_after_fill_title", full_page=True)
                return
            except Exception as e:
                if attempt < 4:
                    time.sleep(2)
                    continue
                raise

    # ---- 填写正文（富文本编辑器） ----
    def _fill_content(self):
        """填写正文（Quill 富文本编辑器优先，兜底 textarea）

        专栏投稿页正文是富文本编辑器。优先用 JS 直接设置 innerHTML + 派发 input
        事件（Quill 监听 input 同步内容），对长文本高效；验证未通过则 keyboard.type。
        """
        print(f"  📝 填写正文（{len(self.content_html)} 字符）...")
        self._take_screenshot("05_before_fill_content", full_page=True)

        for attempt in range(3):
            try:
                # 优先 Quill 编辑器
                editor_info = self.page.evaluate("""() => {
                    var sel = '.ql-editor[contenteditable="true"]';
                    var el = document.querySelector(sel);
                    if (!el) {
                        sel = '.ql-editor';
                        el = document.querySelector(sel);
                    }
                    if (!el) return JSON.stringify({found: false});
                    el.scrollIntoView({block: 'center'});
                    el.focus();
                    el.innerHTML = '';
                    el.dispatchEvent(new Event('input', { bubbles: true }));
                    return JSON.stringify({found: true, sel: sel});
                }""")
                import json as _json
                editor_found = _json.loads(editor_info)

                if editor_found.get("found"):
                    # JS 直接赋值 HTML + input 事件
                    res = self.page.evaluate("""(html) => {
                        var el = document.querySelector('.ql-editor[contenteditable="true"]');
                        if (!el) el = document.querySelector('.ql-editor');
                        if (!el) return 'NO_EDITOR';
                        el.focus();
                        el.innerHTML = html;
                        el.dispatchEvent(new Event('input', { bubbles: true }));
                        el.dispatchEvent(new Event('change', { bubbles: true }));
                        return 'OK:' + (el.innerText || '').length;
                    }""", self.content_html)
                    print(f"  📋 正文 JS 赋值结果: {res}")

                    # 验证是否成功写入
                    verify = self.page.evaluate("""() => {
                        var el = document.querySelector('.ql-editor[contenteditable="true"]');
                        if (!el) el = document.querySelector('.ql-editor');
                        if (!el) return '';
                        return (el.innerText || '').slice(0, 20);
                    }""")
                    if verify and self.content_html.strip()[:10].replace("<", "").replace(">", "").replace("/", "").strip() in verify.replace("\n", "").replace(" ", ""):
                        print(f"  ✅ 正文已填写（{len(self.content_html)} 字符）")
                        self._take_screenshot("05_after_fill_content", full_page=True)
                        return
                    # JS 赋值验证未通过，尝试 keyboard.type 兜底（截取前若干字符避免过慢）
                    print("  ⚠️ JS 赋值验证未通过，尝试 keyboard.type 兜底...")
                    editor = self.page.query_selector('.ql-editor[contenteditable="true"]') or self.page.query_selector('.ql-editor')
                    if editor:
                        editor.click()
                        # 清空后逐段输入
                        plain = re.sub(r"<[^>]+>", "", self.content_html)
                        plain = re.sub(r"\n{2,}", "\n", plain)
                        self.page.keyboard.type(plain, delay=5)
                        time.sleep(1)
                        print(f"  ✅ 正文已填写（keyboard.type，{len(plain)} 字）")
                        self._take_screenshot("05_after_fill_content_kb", full_page=True)
                        return
                else:
                    # 兜底：找 textarea
                    textarea = self.page.query_selector('textarea')
                    if textarea:
                        textarea.fill(re.sub(r"<[^>]+>", "", self.content_html))
                        print(f"  ✅ 正文已填写（textarea）")
                        self._take_screenshot("05_after_fill_content_textarea", full_page=True)
                        return

                if attempt < 2:
                    time.sleep(2)
                    continue
                print("  ⚠️ 正文填写失败，继续")
            except Exception as e:
                print(f"  ⚠️ 正文填写异常: {e}")
                if attempt < 2:
                    time.sleep(2)
                    continue
                print("  ⚠️ 正文填写失败，继续")

    # ---- 选择分类 ----
    def _select_category(self):
        """选择文章分类（分区）

        专栏分类选择器通常是下拉框，通过文本匹配或分区 ID 选择。
        这里尝试点击分类下拉，按分类名/ID 匹配。
        """
        print(f"  📂 选择分类: {self.category_id}")
        self._take_screenshot("06_before_category", full_page=True)

        # 滚动到分类区域
        self.page.evaluate("""() => {
            var els = document.evaluate('//*[contains(text(),"分类")]', document, null, XPathResult.FIRST_ORDERED_NODE_TYPE, null);
            var el = els.singleNodeValue;
            if (el && el.scrollIntoView) el.scrollIntoView({ block: 'center' });
        }""")
        time.sleep(1)

        # 尝试点击分类下拉框
        res = self.page.evaluate("""() => {
            var input = document.querySelector('input[placeholder*="分类"]')
                     || document.querySelector('input.bcc-select-input-inner');
            if (!input) return 'NO_INPUT';
            input.click();
            input.focus();
            return 'CLICKED';
        }""")
        print(f"  📋 分类下拉框: {res}")
        time.sleep(1)

        # 选择分类：先尝试按 ID 匹配，再按常见分类名匹配
        category_names = ["资讯", "财经", "科技"]
        res2 = self.page.evaluate("""(catId, catNames) => {
            var spans = document.querySelectorAll('span, div, p, li, a');
            // 优先按 ID
            for (var i = 0; i < spans.length; i++) {
                var t = (spans[i].textContent || '').trim();
                if (t === catId || t === catId + '.') {
                    spans[i].click();
                    return 'SELECTED_ID:' + t;
                }
            }
            // 按名称
            for (var n of catNames) {
                for (var i = 0; i < spans.length; i++) {
                    var t = (spans[i].textContent || '').trim();
                    if (t === n || t === n + '·' || t.indexOf(n) !== -1 && t.length < 10) {
                        spans[i].click();
                        return 'SELECTED:' + t;
                    }
                }
            }
            return 'NOT_FOUND';
        }""", self.category_id, category_names)
        print(f"  ✅ 分类选择: {res2}")
        time.sleep(1)
        self._take_screenshot("06_after_category", full_page=True)
        if res2 == "NOT_FOUND":
            print("  ⚠️ 未找到分类选项，跳过（使用默认分类）")

    # ---- 填写标签 ----
    def _fill_tags(self):
        """填写标签（逐个输入后按 Enter）"""
        print(f"  🏷️ 填写标签（{len(self.tags)} 个）: {', '.join(self.tags)}")
        self._take_screenshot("07_before_fill_tags", full_page=True)
        for attempt in range(3):
            try:
                for tag in self.tags:
                    tag_input = None
                    for sel in [
                        'input[placeholder*="标签"]',
                        'input[placeholder*="回车键"]',
                        'input[placeholder*="Enter"]',
                    ]:
                        tag_input = self.page.query_selector(sel)
                        if tag_input:
                            break
                    if not tag_input:
                        time.sleep(2)
                        tag_input = self.page.query_selector('input[placeholder*="标签"]')
                        if not tag_input:
                            print("  ⚠️ 未找到标签输入框，跳过标签")
                            return
                    tag_input.fill(tag)
                    tag_input.press("Enter")
                    time.sleep(0.5)
                print(f"  ✅ 标签已填写: {', '.join(self.tags)}")
                self._take_screenshot("07_after_fill_tags", full_page=True)
                return
            except Exception:
                if attempt < 2:
                    time.sleep(2)
                    continue
                print("  ⚠️ 标签填写失败，跳过")

    # ---- AI 创作声明 ----
    def _select_ai_declaration(self):
        """选择创作声明：点击下拉框→选「含AI生成内容」"""
        print("  🤖 选择 AI 创作声明...")
        self._take_screenshot("08_before_ai_declaration", full_page=True)
        self.page.evaluate("""() => {
            var els = document.evaluate('//*[contains(text(),"创作声明")]', document, null, XPathResult.FIRST_ORDERED_NODE_TYPE, null);
            var el = els.singleNodeValue;
            if (el && el.scrollIntoView) el.scrollIntoView({ block: 'center' });
        }""")
        time.sleep(1)

        res = self.page.evaluate("""() => {
            var input = document.querySelector('input.bcc-select-input-inner[placeholder*="创作声明"]')
                     || document.querySelector('input[placeholder*="创作声明"]');
            if (!input) return 'NO_INPUT';
            input.click();
            input.focus();
            return 'CLICKED';
        }""")
        print(f"  📋 AI声明下拉框: {res}")
        time.sleep(1)

        res2 = self.page.evaluate("""() => {
            var spans = document.querySelectorAll('span');
            for (var i = 0; i < spans.length; i++) {
                if (spans[i].textContent && spans[i].textContent.indexOf('含AI生成内容') !== -1) {
                    spans[i].click();
                    return 'SELECTED';
                }
            }
            return 'NOT_FOUND';
        }""")
        print(f"  ✅ AI声明选择: {res2}")
        time.sleep(1)
        self._take_screenshot("08_after_ai_declaration", full_page=True)
        if res2 != "SELECTED":
            print("  ⚠️ 未找到 AI 声明选项，跳过")

    # ---- 提交发布 ----
    def _submit(self):
        """点击发布按钮提交

        专栏发布按钮文本可能是「发布」「投稿」「提交」。
        点击后处理确认弹窗，等待文章创建。
        """
        print("  📤 提交发布...")
        self._take_screenshot("09_before_submit", full_page=True)
        # 先关闭可能存在的弹窗
        self._handle_confirm_dialog()
        time.sleep(1)

        # 找发布按钮：支持「发布」「投稿」「提交」
        btn_info_raw = self.page.evaluate("""() => {
            var keywords = ['发布', '投稿', '提交'];
            var candidates = document.querySelectorAll('button, .bcc-button, [class*="btn"], [class*="submit"], span, div, a');
            var best = null;
            for (var kw of keywords) {
                for (var el of candidates) {
                    var t = (el.textContent || '').trim();
                    if (t === kw && el.offsetParent !== null && el.offsetWidth > 0 && el.offsetHeight > 0) {
                        best = el; break;
                    }
                }
                if (best) break;
            }
            if (!best) {
                for (var el of candidates) {
                    var t = (el.textContent || '').trim();
                    for (var kw of keywords) {
                        if (t.indexOf(kw) !== -1 && t.length < 10 && el.offsetParent !== null && el.offsetWidth > 0) {
                            best = el; break;
                        }
                    }
                    if (best) break;
                }
            }
            if (!best) return JSON.stringify({status: 'NOT_FOUND'});
            best.scrollIntoView({block: 'center', inline: 'center'});
            var rect = best.getBoundingClientRect();
            var disabled = best.disabled || best.classList.contains('disabled') || best.getAttribute('disabled') !== null;
            return JSON.stringify({
                status: 'FOUND',
                text: best.textContent.trim().substring(0, 20),
                disabled: disabled,
                x: rect.x + rect.width / 2,
                y: rect.y + rect.height / 2,
                vh: window.innerHeight
            });
        }""")
        import json as _json
        submit_info = _json.loads(btn_info_raw) if btn_info_raw else {"status": "NOT_FOUND"}
        print(f"  📍 发布按钮信息: {submit_info}")

        if submit_info.get("status") != "FOUND":
            raise RuntimeError("未找到发布按钮")
        if submit_info.get("disabled"):
            form_errors = self._check_form_errors()
            raise RuntimeError(f"发布按钮禁用: {form_errors or '表单可能未填完整'}")

        time.sleep(1)

        # 优先 element.click()
        clicked = False
        for kw in ["发布", "投稿", "提交"]:
            try:
                btn = self.page.query_selector(f'button:has-text("{kw}")')
                if btn:
                    btn.click(timeout=10000)
                    clicked = True
                    print(f"  🖱️ 发布按钮已点击（element.click）: {kw}")
                    break
            except Exception as e:
                print(f"  ⚠️ element.click 失败（{kw}）: {e}，改用坐标点击")

        if not clicked:
            pos_raw = self.page.evaluate("""() => {
                var keywords = ['发布', '投稿', '提交'];
                var candidates = document.querySelectorAll('button, [class*="btn"], span, div, a');
                for (var el of candidates) {
                    var t = (el.textContent || '').trim();
                    for (var kw of keywords) {
                        if (t === kw && el.offsetParent !== null && el.offsetWidth > 0) {
                            el.scrollIntoView({block: 'center', inline: 'center'});
                            var r = el.getBoundingClientRect();
                            return JSON.stringify({x: r.x + r.width/2, y: r.y + r.height/2, vh: window.innerHeight});
                        }
                    }
                }
                return JSON.stringify({status: 'NOT_FOUND'});
            }""")
            pos = _json.loads(pos_raw)
            if pos.get("status") == "NOT_FOUND":
                raise RuntimeError("滚动后仍未找到发布按钮")
            print(f"  📍 点击坐标: ({pos['x']:.0f}, {pos['y']:.0f})，视口高 {pos['vh']}")
            if pos["y"] > pos["vh"] or pos["y"] < 0:
                raise RuntimeError(f"发布按钮仍在视口外（y={pos['y']:.0f}, vh={pos['vh']}）")
            self.page.mouse.move(pos["x"], pos["y"])
            time.sleep(0.3)
            self.page.mouse.click(pos["x"], pos["y"])
            print("  🖱️ 发布按钮已点击（坐标点击）")

        # 等弹窗出现
        time.sleep(5)
        self._take_screenshot("09_after_submit_click", full_page=True)

        # 处理确认弹窗
        print("  🔍 处理确认弹窗...")
        self._retry_handle_dialog(3)
        time.sleep(5)
        self._take_screenshot("09_after_confirm", full_page=True)

    # ---- 弹窗处理 ----
    def _handle_confirm_dialog(self):
        """处理提示弹窗（JS 检测 .bcc-dialog，优先关闭类按钮，用原生鼠标点击）"""
        try:
            info = self.page.evaluate("""() => {
                var dialogs = document.querySelectorAll('.bcc-dialog, [class*="dialog-body"], [class*="modal-body"]');
                var dialog = null;
                for (var d of dialogs) {
                    if (d.offsetParent !== null) { dialog = d; break; }
                }
                if (!dialog) {
                    var wraps = document.querySelectorAll('.bcc-dialog__wrap, [class*="dialog-wrap"]');
                    for (var w of wraps) {
                        if (w.offsetParent !== null || getComputedStyle(w).display !== 'none') { dialog = w; break; }
                    }
                }
                if (!dialog) return JSON.stringify({status: 'NO_DIALOG'});
                var btns = dialog.querySelectorAll('button, .bcc-button, [class*="btn"], span[class*="submit"], a');
                var visibleBtns = [];
                for (var b of btns) {
                    if (b.offsetParent !== null && b.offsetWidth > 0 && b.offsetHeight > 0) {
                        visibleBtns.push(b);
                    }
                }
                var closeKeywords = ['暂不设置', '稍后再说', '以后再说', '我知道了', '知道了', '关闭', '取消', '跳过', '暂不', '不用了'];
                var targetBtn = null;
                for (var b of visibleBtns) {
                    var t = (b.textContent || '').trim();
                    for (var kw of closeKeywords) {
                        if (t.indexOf(kw) !== -1) { targetBtn = b; break; }
                    }
                    if (targetBtn) break;
                }
                if (!targetBtn) {
                    var confirmKeywords = ['确认', '确定', '是', '投稿', '同意', '继续', '好的', '完成', '发布', '去试试', '立即体验'];
                    for (var b of visibleBtns) {
                        var t = (b.textContent || '').trim();
                        for (var kw of confirmKeywords) {
                            if (t.indexOf(kw) !== -1) { targetBtn = b; break; }
                        }
                        if (targetBtn) break;
                    }
                }
                if (!targetBtn && visibleBtns.length === 1) { targetBtn = visibleBtns[0]; }
                if (!targetBtn && visibleBtns.length > 0) { targetBtn = visibleBtns[visibleBtns.length - 1]; }
                if (!targetBtn) return JSON.stringify({status: 'NO_DIALOG', reason: 'no_visible_btns'});
                targetBtn.scrollIntoView({block: 'center'});
                var rect = targetBtn.getBoundingClientRect();
                return JSON.stringify({
                    status: 'FOUND',
                    text: targetBtn.textContent.trim().substring(0, 30),
                    x: rect.x + rect.width / 2,
                    y: rect.y + rect.height / 2,
                    dialogText: dialog.textContent.trim().substring(0, 200)
                });
            }""")
            if not info or "NO_DIALOG" in info:
                return

            import json as _json
            btn = _json.loads(info)
            print(f"  💬 检测到弹窗: {btn.get('dialogText', '')[:60]} | 按钮: {btn.get('text', '')}")
            self.page.mouse.move(btn["x"], btn["y"])
            time.sleep(0.2)
            self.page.mouse.click(btn["x"], btn["y"])
            print("  ✅ 弹窗按钮已点击")
            time.sleep(1)
        except Exception:
            pass

    def _retry_handle_dialog(self, max_retries):
        """重试处理确认弹窗（弹窗可能延迟出现）"""
        for attempt in range(max_retries):
            info = self.page.evaluate("""() => {
                var dialogs = document.querySelectorAll('.bcc-dialog, [class*="dialog-body"], [class*="modal-body"]');
                var dialog = null;
                for (var d of dialogs) {
                    if (d.offsetParent !== null) { dialog = d; break; }
                }
                if (!dialog) {
                    var wraps = document.querySelectorAll('.bcc-dialog__wrap, [class*="dialog-wrap"]');
                    for (var w of wraps) {
                        if (w.offsetParent !== null || getComputedStyle(w).display !== 'none') { dialog = w; break; }
                    }
                }
                if (!dialog) return JSON.stringify({status: 'NO_DIALOG'});
                var btns = dialog.querySelectorAll('button, .bcc-button, [class*="btn"], span[class*="submit"], a');
                var visibleBtns = [];
                for (var b of btns) {
                    if (b.offsetParent !== null && b.offsetWidth > 0 && b.offsetHeight > 0) {
                        visibleBtns.push(b);
                    }
                }
                var closeKeywords = ['暂不设置', '稍后再说', '以后再说', '我知道了', '知道了', '关闭', '取消', '跳过', '暂不', '不用了'];
                var confirmKeywords = ['确认', '确定', '是', '投稿', '同意', '继续', '好的', '完成', '发布', '去试试', '立即体验'];
                var targetBtn = null;
                for (var b of visibleBtns) {
                    var t = (b.textContent || '').trim();
                    for (var kw of closeKeywords) {
                        if (t.indexOf(kw) !== -1) { targetBtn = b; break; }
                    }
                    if (targetBtn) break;
                }
                if (!targetBtn) {
                    for (var b of visibleBtns) {
                        var t = (b.textContent || '').trim();
                        for (var kw of confirmKeywords) {
                            if (t.indexOf(kw) !== -1) { targetBtn = b; break; }
                        }
                        if (targetBtn) break;
                    }
                }
                if (!targetBtn && visibleBtns.length === 1) { targetBtn = visibleBtns[0]; }
                if (!targetBtn && visibleBtns.length > 0) { targetBtn = visibleBtns[visibleBtns.length - 1]; }
                if (!targetBtn) return JSON.stringify({status: 'NO_DIALOG', reason: 'no_visible_btns'});
                targetBtn.scrollIntoView({block: 'center'});
                var rect = targetBtn.getBoundingClientRect();
                return JSON.stringify({
                    status: 'FOUND',
                    text: targetBtn.textContent.trim().substring(0, 30),
                    x: rect.x + rect.width / 2,
                    y: rect.y + rect.height / 2,
                    dialogText: dialog.textContent.trim().substring(0, 200)
                });
            }""")
            import json as _json
            btn = _json.loads(info)
            if btn.get("status") != "FOUND":
                if attempt < max_retries - 1:
                    time.sleep(2)
                continue
            print(f"  💬 检测到弹窗: {btn.get('dialogText', '')[:60]} | 按钮: {btn.get('text', '')}")
            self.page.mouse.move(btn["x"], btn["y"])
            time.sleep(0.2)
            self.page.mouse.click(btn["x"], btn["y"])
            print("  ✅ 弹窗按钮已点击")
            time.sleep(2)
            return

    def _check_form_errors(self):
        """检查表单是否有未填项或验证错误"""
        try:
            errors = self.page.evaluate("""() => {
                var errors = [];
                var requiredSelectors = [
                    'input.bcc-input-inner--error',
                    '.bcc-tips--error',
                    '[class*="error-input"]',
                    '[class*="error-tips"]',
                ];
                for (var sel of requiredSelectors) {
                    var els = document.querySelectorAll(sel);
                    for (var el of els) {
                        if (el.offsetParent !== null) {
                            errors.push(sel + ' 字段有验证错误');
                        }
                    }
                }
                var titleInput = document.querySelector('input[placeholder*="标题"]');
                if (titleInput && (!titleInput.value || titleInput.value.trim() === '')) {
                    errors.push('标题未填写');
                }
                return errors;
            }""")
            return errors or []
        except Exception:
            return []

    def _check_submit_errors(self):
        """检测提交后的页面错误提示"""
        try:
            info = self.page.evaluate("""() => {
                var errors = [];
                var errorSelectors = [
                    '[class*="toast-error"]',
                    '[class*="bcc-toast-error"]',
                    '.bcc-message-error',
                    '[class*="message-error"]',
                    '[class*="error-text"]',
                    '[class*="form-error"]',
                    '[class*="tips-error"]',
                    '[class*="tips--error"]',
                    '[class*="error-tips"]',
                    '.bcc-tips--error',
                ];
                for (var sel of errorSelectors) {
                    var els = document.querySelectorAll(sel);
                    for (var el of els) {
                        if (el.offsetParent !== null && el.offsetWidth > 0) {
                            var t = (el.textContent || '').trim();
                            if (t) errors.push(sel + ': ' + t.substring(0, 100));
                        }
                    }
                }
                var errorKeywords = ['发布失败', '投稿失败', '提交失败', '操作失败', '请求失败',
                    '错误', '请填写', '不能为空', '请选择', '不符合', '违规', '不合法',
                    '未通过', '已存在', '格式错误', '校验失败'];
                var messageContainers = document.querySelectorAll(
                    '[class*="toast"], [class*="message"], [class*="dialog"], [class*="alert"]'
                );
                for (var c of messageContainers) {
                    if (c.offsetParent === null || c.offsetWidth === 0) continue;
                    var t = (c.textContent || '').trim();
                    if (!t || t.length > 200) continue;
                    for (var kw of errorKeywords) {
                        if (t.indexOf(kw) !== -1) {
                            errors.push('msg: ' + t.substring(0, 100));
                            break;
                        }
                    }
                }
                return errors;
            }""")
            if info and len(info) > 0:
                return "; ".join(info[:3])
        except Exception:
            pass
        return ""

    # ---- 获取文章 cvid ----
    def _wait_for_cvid(self):
        """获取文章 cvid（投稿接口 → 页面 URL → 创作中心接口，逐级兜底）"""
        print("  🔍 获取文章 cvid...")

        # 1) 从投稿接口响应提取
        for attempt in range(6):
            cvid = self._extract_cvid_from_submit_responses()
            if cvid:
                print(f"  ✅ 从投稿接口获取 cvid: {cvid}")
                return cvid
            # 检查页面 URL（发布成功后可能跳转到 read/cvXXXX 或 manage 页）
            try:
                url = self.page.url
                cvid = self._extract_cvid_from_url(url)
                if cvid:
                    print(f"  ✅ 从页面 URL 获取 cvid: {cvid}")
                    return cvid
            except Exception:
                pass
            time.sleep(3)

        # 检查错误
        error_msg = self._check_submit_errors()
        if error_msg:
            self._take_screenshot("submit_error")
            raise RuntimeError(f"发布提交失败: {error_msg}")

        # 2) 创作中心接口兜底：按标题匹配最新文章
        deadline = time.time() + config.PUBLISH_WAIT_TIMEOUT
        title_prefix = self.title[:8] if len(self.title) >= 8 else self.title
        attempt = 0
        while time.time() < deadline:
            attempt += 1
            cvid = self._find_recent_article_via_member_api(title_prefix)
            if cvid:
                print(f"  ✅ 已获取 cvid: {cvid}（创作中心匹配）")
                return cvid
            time.sleep(10)

        print(f"  ⚠️ 超时未获取到 cvid（文章可能仍在审核中）")
        self._take_screenshot("final_check", full_page=True)
        return None

    def _extract_cvid_from_submit_responses(self):
        """从拦截到的投稿接口响应中提取文章 cvid"""
        for resp in list(self._submit_api_responses):
            try:
                data = resp.json()
                cvid = self._find_cvid_in_obj(data)
                if cvid:
                    return cvid
            except Exception:
                pass
            try:
                text = resp.text()
                match = re.search(r"cv(\d+)", text or "")
                if match:
                    return match.group(1)
            except Exception:
                pass
        return None

    def _find_cvid_in_obj(self, obj):
        """递归查找 JSON 中的 cvid / id 字段（专栏文章 ID）"""
        if isinstance(obj, dict):
            # 优先匹配明确的 cvid / article id 字段
            for key in ("cvid", "article_id", "articleId"):
                val = obj.get(key)
                if val is not None:
                    return str(val)
            # id 字段（排除常见非文章 id）
            if "id" in obj and isinstance(obj["id"], (int, str)):
                val = str(obj["id"])
                if val.isdigit() and len(val) > 3:
                    return val
            for value in obj.values():
                found = self._find_cvid_in_obj(value)
                if found:
                    return found
        elif isinstance(obj, list):
            for value in obj:
                found = self._find_cvid_in_obj(value)
                if found:
                    return found
        return None

    def _extract_cvid_from_url(self, url):
        """从 URL 中提取 cvid"""
        match = re.search(r"cv(\d+)", url or "")
        if match:
            return match.group(1)
        return None

    def _find_recent_article_via_member_api(self, title_prefix):
        """在已登录的浏览器里调用创作中心接口，按标题匹配最新文章"""
        try:
            raw = self.page.evaluate("""async (titlePrefix) => {
                const urls = [
                    'https://member.bilibili.com/x/article/creative/article/archive/list?pn=1&ps=20',
                    'https://member.bilibili.com/x/web/article/archives?pn=1&ps=20'
                ];
                for (const u of urls) {
                    try {
                        const r = await fetch(u, { credentials: 'include' });
                        const j = await r.json();
                        if (j && j.code === 0 && j.data) {
                            var items = j.data.archives || j.data.list || j.data.arc_audits || [];
                            items = items.map(x => x.Archive || x.archive || x);
                            for (const a of items) {
                                if (a.id && a.title && a.title.indexOf(titlePrefix) !== -1) {
                                    return JSON.stringify({ ok: true, id: a.id, title: a.title });
                                }
                            }
                            return JSON.stringify({ ok: true, id: null, count: items.length });
                        }
                    } catch (e) {}
                }
                return JSON.stringify({ ok: false });
            }""", title_prefix)
            import json as _json
            result = _json.loads(raw) if raw else {"ok": False}
            if result.get("id"):
                return str(result["id"])
            if result.get("ok"):
                print(f"  ⏳ 创作中心有 {result.get('count', 0)} 篇文章，暂无标题匹配「{title_prefix}」")
        except Exception as e:
            print(f"  ⚠️ 创作中心接口查询失败: {e}")
        return None

    def _close(self):
        """关闭浏览器"""
        try:
            if self.context:
                self.context.close()
            if self.browser:
                self.browser.close()
            if self.playwright:
                self.playwright.stop()
            print("  🔚 浏览器已关闭")
        except Exception:
            pass


# ── 主入口 ──────────────────────────────────────────────────────────────

def main(argv=None):
    parser = argparse.ArgumentParser(description="B站专栏文章无头投稿脚本")
    parser.add_argument("--work-dir", default="./bili_work", help="工作目录")
    parser.add_argument("--panq-file", required=True, help="盘前纪要 txt 文件路径")
    parser.add_argument("--cookies-path", required=True, help="B 站 Cookie JSON 文件路径")
    parser.add_argument("--category-id", default=config.ARTICLE_CATEGORY_ID, help="文章分类 ID")
    parser.add_argument("--tags", default=config.ARTICLE_TAGS, help="标签，逗号分隔")
    parser.add_argument("--ai-declaration", default=str(config.ARTICLE_AI_DECLARATION).lower(), help="是否声明含AI生成内容")
    parser.add_argument("--headed", action="store_true", help="使用有头浏览器（调试用）")
    args = parser.parse_args(argv)

    work_dir = Path(args.work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)

    try:
        # 1. 解析盘前纪要 txt
        print("📂 解析盘前纪要文件...")
        title, content_html = parse_panq_file(args.panq_file)
        print(f"  📝 标题: {title}")
        print(f"  📄 正文: {len(content_html)} 字符")

        tags = [t.strip() for t in args.tags.split(",") if t.strip()]

        # 2. 浏览器自动化投稿
        print("\n🚀 开始 B站专栏投稿...")
        uploader = BilibiliArticleUploader(
            title=title,
            content_html=content_html,
            tags=tags,
            cookies_path=args.cookies_path,
            category_id=args.category_id,
            ai_declaration=args.ai_declaration.lower() in ("1", "true", "yes"),
            work_dir=str(work_dir),
            headless=not args.headed,
        )
        cvid, url = uploader.run()

        if cvid:
            print(f"\n✅ B站专栏发布成功！cvid: {cvid}, 链接: {url}")
            sys.exit(0)
        else:
            print("\n⚠️ 文章已提交但未获取到 cvid（可能在审核中）")
            sys.exit(0)

    except Exception as e:
        error_msg = str(e)
        print(f"\n❌ B站专栏发布失败: {error_msg}")
        sys.exit(1)


if __name__ == "__main__":
    main()
