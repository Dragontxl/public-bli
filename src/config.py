"""配置与常量：全部凭据经环境变量（GitHub Secrets）注入，禁止硬编码。"""
import os


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


# ---------- Cloudflare R2（复用 analyze_panq 的产物与 Cookie 存储） ----------
R2_ACCOUNT_ID = _env("R2_ACCOUNT_ID")
R2_ACCESS_KEY_ID = _env("R2_ACCESS_KEY_ID")
R2_SECRET_ACCESS_KEY = _env("R2_SECRET_ACCESS_KEY")
R2_BUCKET_NAME = _env("R2_BUCKET_NAME", "ashare")
R2_ENDPOINT_URL = f"https://{R2_ACCOUNT_ID}.r2.cloudflarestorage.com"

# R2 上 analyze_panq 生成的盘前纪要 txt 路径前缀
PQIAN_PREFIX = "pqian/"
# 文件名匹配模式：{YYYYMMDD}_analyz_panq.txt
PANQ_FILENAME_PATTERN = "_analyz_panq.txt"
# 等待当天盘前纪要上传 R2 的最长时间（秒）；默认 30 分钟，之后终止
PANQ_WAIT_TIMEOUT = int(_env("PANQ_WAIT_TIMEOUT", "1800"))
# 轮询检测间隔（秒）；默认 1 分钟
PANQ_POLL_INTERVAL = int(_env("PANQ_POLL_INTERVAL", "60"))

# B 站 Cookie 在 R2 上的 key（与 pexel-remotion 项目一致，可复用）
BILI_COOKIES_KEY = _env("BILI_COOKIES_KEY", "bili_cookies/cookies.json")

# ---------- B 站专栏投稿页 ----------
BILI_ARTICLE_UPLOAD_URL = _env(
    "BILI_ARTICLE_UPLOAD_URL",
    "https://member.bilibili.com/platform/upload/text/new-edit",
)
BILI_HOME_URL = "https://www.bilibili.com/"
BILI_NAV_API = "https://api.bilibili.com/x/web-interface/nav"

# ---------- 投稿参数（可通过 Secrets 覆盖） ----------
# 文章分类 ID（B 站专栏分类，如「资讯」等，可按需修改）
ARTICLE_CATEGORY_ID = _env("ARTICLE_CATEGORY_ID", "23")
# 默认标签，多个用逗号分隔；留空则由脚本从标题生成
ARTICLE_TAGS = _env("ARTICLE_TAGS", "盘前纪要,A股,财经")
# 是否声明含 AI 生成内容
ARTICLE_AI_DECLARATION = _env("ARTICLE_AI_DECLARATION", "true").lower() in ("1", "true", "yes")

# ---------- 浏览器自动化 ----------
BROWSER_TIMEOUT_MS = int(_env("BROWSER_TIMEOUT_MS", "60000"))
# 投稿后等待文章发布完成的超时（秒）
PUBLISH_WAIT_TIMEOUT = int(_env("PUBLISH_WAIT_TIMEOUT", "300"))

# ---------- 项目根 ----------
WORKSPACE_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
