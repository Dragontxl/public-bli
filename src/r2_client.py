"""Cloudflare R2 客户端（boto3 / S3 兼容，path-style）。

从 analyze_panq 上传的产物桶中下载盘前纪要 txt 与 B 站 Cookie。
"""
import os

import boto3
from botocore.config import Config

import config


def get_client():
    return boto3.client(
        "s3",
        endpoint_url=config.R2_ENDPOINT_URL,
        aws_access_key_id=config.R2_ACCESS_KEY_ID,
        aws_secret_access_key=config.R2_SECRET_ACCESS_KEY,
        region_name="auto",
        config=Config(signature_version="s3v4", retries={"max_attempts": 3}),
    )


def download_file(key: str, local_path: str) -> None:
    """从 R2 下载 key 到本地。"""
    os.makedirs(os.path.dirname(local_path) or ".", exist_ok=True)
    client = get_client()
    client.download_file(config.R2_BUCKET_NAME, key, local_path)
    print(f"[R2] 下载成功: {key} -> {local_path}")


def list_panq_files() -> list:
    """列举 R2 上所有盘前纪要 txt 文件的 key（按日期升序）。

    匹配 `pqian/<YYYYMMDD>_analyz_panq.txt`，返回排序后的 key 列表。
    """
    client = get_client()
    keys = []
    paginator = client.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=config.R2_BUCKET_NAME, Prefix=config.PQIAN_PREFIX):
        for obj in page.get("Contents", []):
            key = obj["Key"]
            if key.endswith(config.PANQ_FILENAME_PATTERN):
                keys.append(key)
    # 按文件名中的日期排序（YYYYMMDD 在文件名开头，字典序即日期序）
    keys.sort()
    return keys


def download_latest_panq(local_path: str) -> str:
    """下载最新的盘前纪要 txt，返回其 R2 key。无文件时抛异常。"""
    keys = list_panq_files()
    if not keys:
        raise RuntimeError("R2 上未找到任何盘前纪要 txt（pqian/*_analyz_panq.txt）")
    latest = keys[-1]
    download_file(latest, local_path)
    return latest
