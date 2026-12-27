#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""抖音无水印视频/图集下载器。

只使用 Python 标准库：
- 自动识别短链接、网页链接和整段分享文案
- 视频：优先获取平台下发的最高清无水印播放流
- 图集：逐张下载无水印版本
- 自带一个简单的 Tkinter 界面，也可以在命令行中批量使用
"""

from __future__ import annotations

import argparse
import ctypes
import http.client
import json
import os
import queue
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Optional

APP_NAME = "抖音无水印下载器"
APP_VERSION = "1.0"

MOBILE_UA = (
    "Mozilla/5.0 (Linux; Android 10; Mobile) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Mobile Safari/537.36"
)
HTML_HEADERS = {
    "User-Agent": MOBILE_UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.6",
}
JSON_HEADERS = {
    "User-Agent": MOBILE_UA,
    "Accept": "application/json,text/plain,*/*",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.6",
    "Referer": "https://www.douyin.com/",
}
MEDIA_HEADERS = {
    "User-Agent": MOBILE_UA,
    "Accept": "*/*",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.6",
    "Referer": "https://www.douyin.com/",
}

URL_RE = re.compile(r"https?://[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]+", re.I)
ID_PATTERNS = (
    re.compile(r"/(?:video|note|slides|share/video|share/note|share/slides)/(\d{10,25})", re.I),
    re.compile(r"(?:modal_id|aweme_id|item_id|vid)=(\d{10,25})", re.I),
)
FILTER_REASON_LABELS = {
    "SYSTEM_ITEM_NOT_EXIST": "作品不存在或已被删除",
    "status_deleted": "作品已被删除",
    "status_self_see": "作品仅作者自己可见（可能正在审核、设为私密或处于日常可见状态）",
    "status_part_see": "作品仅部分用户可见或地区受限",
    "gov_takedown": "作品已被平台下架",
}
IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".avif")
VIDEO_EXTS = (".mp4", ".mov", ".webm", ".m4v")

ProgressCallback = Callable[[str, Optional[float]], None]


class DouyinDownloadError(RuntimeError):
    """可以直接展示给用户的错误。"""


@dataclass
class PostInfo:
    aweme_id: str
    title: str
    author: str
    images: list[list[str]] = field(default_factory=list)
    video_urls: list[str] = field(default_factory=list)

    @property
    def kind(self) -> str:
        return "images" if self.images else "video"


@dataclass
class DownloadResult:
    aweme_id: str
    title: str
    kind: str
    folder: Path
    files: list[Path] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# 通用网络与文本工具
# ---------------------------------------------------------------------------


def default_output_dir() -> Path:
    downloads = Path.home() / "Downloads"
    base = downloads if downloads.exists() else Path.cwd()
    return base / "抖音无水印下载"


def _read_url(
    url: str,
    *,
    headers: Optional[dict[str, str]] = None,
    timeout: int = 25,
    retries: int = 2,
) -> tuple[str, dict, bytes]:
    """读取一个较小的页面/API 响应，并对临时网络错误做少量重试。"""
    last_error: Optional[BaseException] = None
    for attempt in range(max(1, retries)):
        try:
            request = urllib.request.Request(url, headers=dict(headers or HTML_HEADERS))
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.geturl(), dict(response.headers.items()), response.read()
        except urllib.error.HTTPError as exc:
            last_error = exc
            # 4xx 通常是链接失效/风控，重试没有意义
            if exc.code < 500 and exc.code != 429:
                break
        except (
            urllib.error.URLError,
            TimeoutError,
            socket.timeout,
            OSError,
            http.client.HTTPException,
        ) as exc:
            last_error = exc
        if attempt + 1 < retries:
            time.sleep(0.8 * (attempt + 1))

    if isinstance(last_error, urllib.error.HTTPError):
        raise DouyinDownloadError(
            f"访问抖音失败（HTTP {last_error.code}）。请检查网络，或稍后重试。"
        )
    raise DouyinDownloadError("访问抖音失败，请检查网络连接后重试。")


def _is_douyin_host(host: str) -> bool:
    host = (host or "").lower().rstrip(".")
    return any(host == domain or host.endswith("." + domain) for domain in ("douyin.com", "iesdouyin.com"))


def extract_share_link(text: str) -> str:
    """从分享文案中取出抖音链接；也允许用户只输入作品 ID。"""
    text = (text or "").strip()
    if not text:
        raise DouyinDownloadError("请先粘贴抖音分享链接。")

    for raw in URL_RE.findall(text):
        url = raw.rstrip(".,;!?)>]}" + "，。；：！？、）】》」")
        try:
            parsed = urllib.parse.urlsplit(url)
        except ValueError:
            continue
        if parsed.scheme.lower() not in ("http", "https") or not _is_douyin_host(parsed.hostname or ""):
            continue
        if parsed.scheme.lower() == "http":
            url = urllib.parse.urlunsplit(("https", parsed.netloc, parsed.path, parsed.query, parsed.fragment))
        return url

    # 允许直接输入 aweme_id，方便调试
    if re.fullmatch(r"\d{10,25}", text):
        return f"https://www.iesdouyin.com/share/video/{text}/"

    raise DouyinDownloadError(
        "没有在输入内容里找到抖音链接。请粘贴类似 https://v.douyin.com/xxxx/ 的分享链接。"
    )


def extract_aweme_id(text: str) -> Optional[str]:
    decoded = urllib.parse.unquote(text or "")
    for pattern in ID_PATTERNS:
        match = pattern.search(decoded)
        if match:
            return match.group(1)
    match = re.search(r"(?<!\d)(\d{15,25})(?!\d)", decoded)
    return match.group(1) if match else None


def resolve_input(text: str) -> tuple[str, str]:
    """返回 (aweme_id, 最终链接)。短链接会先跟随 302 跳转。"""
    link = extract_share_link(text)
    aweme_id = extract_aweme_id(link)
    final_url = link

    if not aweme_id:
        try:
            final_url, _headers, body = _read_url(link, headers=HTML_HEADERS, timeout=25)
        except DouyinDownloadError:
            # 有些情况下短链接已经 302 到含 ID 的地址，只是响应本身被风控
            raise DouyinDownloadError("短链接解析失败，可能是链接已失效或被抖音风控拦截。")

        aweme_id = extract_aweme_id(final_url)
        if not aweme_id:
            html = body.decode("utf-8", errors="replace")
            aweme_id = extract_aweme_id(html)

    if not aweme_id:
        raise DouyinDownloadError("没有从链接中识别出作品 ID，请确认这是抖音作品分享链接。")

    return aweme_id, final_url


def _extract_assigned_json(html: str, marker: str):
    pattern = re.compile(re.escape(marker) + r"\s*=\s*", re.S)
    match = pattern.search(html)
    if not match:
        return None
    try:
        value, _end = json.JSONDecoder().raw_decode(html, match.end())
        return value
    except (json.JSONDecodeError, ValueError):
        return None


def _find_video_info(obj):
    """在 SSR JSON 中寻找 videoInfoRes / item_list。"""
    queue = [obj]
    while queue:
        current = queue.pop(0)
        if isinstance(current, dict):
            info = current.get("videoInfoRes")
            if isinstance(info, dict) and ("item_list" in info or "filter_list" in info):
                return info
            items = current.get("item_list")
            if isinstance(items, list) and any(isinstance(item, dict) and item.get("aweme_id") for item in items):
                return current
            aweme_detail = current.get("aweme_detail")
            if isinstance(aweme_detail, dict) and aweme_detail.get("aweme_id"):
                return {"item_list": [aweme_detail]}
            queue.extend(value for value in current.values() if isinstance(value, (dict, list)))
        elif isinstance(current, list):
            queue.extend(value for value in current if isinstance(value, (dict, list)))
    return None


def extract_video_info_from_html(html: str):
    """兼容常见的抖音 SSR 数据结构。"""
    data = _extract_assigned_json(html, "window._ROUTER_DATA")
    if isinstance(data, dict):
        info = _find_video_info(data)
        if info:
            return info

    # 兼容 PC 端常见结构
    match = re.search(
        r'<script[^>]*id=["\']__UNIVERSAL_DATA_FOR_REHYDRATION__["\'][^>]*>(.*?)</script>',
        html,
        re.S | re.I,
    )
    if match:
        try:
            info = _find_video_info(json.loads(match.group(1)))
            if info:
                return info
        except json.JSONDecodeError:
            pass

    # 旧版 RENDER_DATA 结构
    match = re.search(
        r'<script[^>]*id=["\']RENDER_DATA["\'][^>]*>(.*?)</script>',
        html,
        re.S | re.I,
    )
    if match:
        try:
            raw = urllib.parse.unquote(match.group(1))
            info = _find_video_info(json.loads(raw))
            if info:
                return info
        except (json.JSONDecodeError, ValueError):
            pass

    # 最后做一次宽松兜底：有些页面把 JSON 放在自定义变量里
    match = re.search(r"videoInfoRes", html)
    if match:
        start = html.rfind("{", 0, match.start())
        if start >= 0:
            try:
                value, _end = json.JSONDecoder().raw_decode(html, start)
                info = _find_video_info(value)
                if info:
                    return info
            except (json.JSONDecodeError, ValueError):
                pass

    return None


def _describe_filter(info: Optional[dict]) -> str:
    if not isinstance(info, dict):
        return ""
    messages: list[str] = []
    for item in info.get("filter_list") or []:
        if not isinstance(item, dict):
            continue
        reason = str(item.get("filter_reason") or "")
        detail = str(item.get("detail_msg") or item.get("notice") or "").strip()
        messages.append(detail or FILTER_REASON_LABELS.get(reason, reason or "作品不可访问"))
    if info.get("filter_detail"):
        value = info["filter_detail"]
        if isinstance(value, dict):
            messages.append(str(value.get("detail_msg") or value.get("filter_reason") or value))
        else:
            messages.append(str(value))
    return "；".join(message for message in messages if message)


def _fetch_feed_item(aweme_id: str) -> Optional[dict]:
    """移动端 Feed 接口：普通视频在 SSR 收紧时的兜底方案。"""
    endpoints = (
        f"https://api5-normal-c-hl.amemv.com/aweme/v1/feed/?aweme_id={aweme_id}&aid=1128",
        f"https://aweme.snssdk.com/aweme/v1/feed/?aweme_id={aweme_id}&aid=1128",
    )
    for url in endpoints:
        try:
            _final, _headers, body = _read_url(
                url, headers=JSON_HEADERS, timeout=25, retries=1
            )
            payload = json.loads(body.decode("utf-8", errors="replace"))
        except (DouyinDownloadError, json.JSONDecodeError, UnicodeDecodeError):
            continue

        for item in payload.get("aweme_list") or []:
            if isinstance(item, dict) and str(item.get("aweme_id") or "") == str(aweme_id):
                return item
    return None


def fetch_post_item(aweme_id: str) -> dict:
    """通过移动端分享页的 SSR 数据获取作品信息。"""
    errors: list[str] = []
    page_urls = (
        f"https://www.iesdouyin.com/share/video/{aweme_id}/",
        f"https://www.iesdouyin.com/share/note/{aweme_id}/",
    )

    for page_url in page_urls:
        try:
            _final, _headers, body = _read_url(
                page_url, headers=HTML_HEADERS, timeout=25, retries=2
            )
        except DouyinDownloadError as exc:
            errors.append(str(exc))
            continue

        html = body.decode("utf-8", errors="replace")
        info = extract_video_info_from_html(html)
        if not info:
            errors.append("分享页没有返回作品数据")
            continue

        items = info.get("item_list") or []
        if not items:
            reason = _describe_filter(info)
            errors.append(reason or "作品不存在、已删除或当前不可访问")
            continue

        item = items[0]
        if not isinstance(item, dict):
            errors.append("作品数据格式异常")
            continue
        if str(item.get("aweme_id") or "") != str(aweme_id):
            errors.append("分享页返回了其他作品的数据")
            continue
        return item

    # 视频内容的移动端 Feed 兜底（图文作品通常不在其中）
    try:
        feed_item = _fetch_feed_item(aweme_id)
    except DouyinDownloadError:
        feed_item = None
    if feed_item:
        return feed_item

    detail = "；".join(dict.fromkeys(message for message in errors if message))
    if not detail:
        detail = "作品不存在、已删除或当前不可访问"
    raise DouyinDownloadError(f"解析作品失败：{detail}。")


# ---------------------------------------------------------------------------
# 作品结构与下载地址
# ---------------------------------------------------------------------------


def _safe_name(text: str, max_length: int = 42) -> str:
    value = re.sub(r"[<>:\"/\\|?*\x00-\x1f]", " ", text or "")
    value = re.sub(r"\s+", " ", value).strip().strip(".")
    if not value:
        value = "抖音作品"
    if len(value) > max_length:
        value = value[:max_length].rstrip()
    return value or "抖音作品"


def _title_and_author(item: dict) -> tuple[str, str]:
    title = str(item.get("desc") or item.get("aweme_desc") or "").strip()
    author = ""
    author_info = item.get("author")
    if isinstance(author_info, dict):
        author = str(author_info.get("nickname") or author_info.get("name") or "").strip()
    if not title:
        title = author or f"抖音作品_{item.get('aweme_id') or ''}"
    return title, author


def _strip_media_url(url: str) -> str:
    return str(url or "").strip().replace("&amp;", "&")


def _looks_watermarked(url: str) -> bool:
    lower = url.lower()
    return any(
        marker in lower
        for marker in ("new-water", "owner_watermark", "watermark=1", "/playwm/")
    )


def _image_urls_from_object(value) -> list[str]:
    """从一个图片对象中取出所有可用的无水印 URL（保持原顺序）。"""
    if isinstance(value, str):
        return [value]
    if not isinstance(value, dict):
        return []

    urls: list[str] = []
    for key in ("url_list", "urlList"):
        raw = value.get(key)
        if isinstance(raw, list):
            urls.extend(_strip_media_url(item) for item in raw if isinstance(item, str))

    if not urls:
        # 兼容 display_image / origin_image 等嵌套结构
        for key in ("origin_image", "display_image", "image", "image_info", "display"):
            nested = value.get(key)
            if nested:
                urls.extend(_image_urls_from_object(nested))
                if urls:
                    break

    clean: list[str] = []
    for url in urls:
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            continue
        if _looks_watermarked(url):
            continue
        if url not in clean:
            clean.append(url)
    return clean


def _raw_image_objects(item: dict) -> list:
    raw: list = []

    def add(value):
        if isinstance(value, list):
            raw.extend(value)
        elif isinstance(value, dict):
            raw.append(value)

    add(item.get("images"))

    image_post_info = item.get("image_post_info")
    if isinstance(image_post_info, dict):
        for key in ("images", "image_list", "images_list"):
            add(image_post_info.get(key))

    for key in ("image_list", "images_list", "original_images", "image_infos"):
        add(item.get(key))

    deduped: list = []
    seen: set[str] = set()
    for obj in raw:
        if isinstance(obj, dict):
            key = str(obj.get("uri") or "")
            if not key:
                urls = _image_urls_from_object(obj)
                key = urllib.parse.urlsplit(urls[-1]).path if urls else repr(obj)
        elif isinstance(obj, str):
            key = urllib.parse.urlsplit(obj).path
        else:
            continue
        if key and key not in seen:
            seen.add(key)
            deduped.append(obj)
    return deduped


def _video_ids_from_obj(obj) -> list[str]:
    ids: list[str] = []
    if not isinstance(obj, dict):
        return ids

    uri = obj.get("uri")
    if isinstance(uri, str):
        candidate = uri.strip()
        if re.fullmatch(r"[A-Za-z0-9_-]{8,}", candidate):
            ids.append(candidate)
        else:
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(candidate).query)
            for value in query.get("video_id", []):
                if re.fullmatch(r"[A-Za-z0-9_-]{8,}", value):
                    ids.append(value)

    for url in obj.get("url_list") or []:
        if not isinstance(url, str):
            continue
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        for value in query.get("video_id", []):
            if re.fullmatch(r"[A-Za-z0-9_-]{8,}", value):
                ids.append(value)
    return ids


def _make_no_watermark_url(url: str) -> str:
    """把 /playwm/ 播放地址改成无水印 /play/ 地址。"""
    url = _strip_media_url(url)
    if not url:
        return url
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return url

    host = (parts.hostname or "").lower()
    path = parts.path
    is_play_endpoint = (
        "/aweme/v1/play" in path
        or "/play/" in path
        or "/playwm/" in path
        or host.endswith("amemv.com")
        or host.endswith("snssdk.com")
    )
    if not is_play_endpoint:
        return url

    path = path.replace("/playwm/", "/play/")
    if "/playwm" in path:
        path = path.replace("/playwm", "/play")

    query = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    new_query: list[tuple[str, str]] = []
    for key, value in query:
        if key == "ratio":
            value = "1080p"
        elif key == "watermark":
            value = "0"
        elif key == "logo_name":
            continue
        new_query.append((key, value))

    return urllib.parse.urlunsplit(
        (parts.scheme, parts.netloc, path, urllib.parse.urlencode(new_query), parts.fragment)
    )


def _video_urls(item: dict) -> list[str]:
    video = item.get("video")
    if not isinstance(video, dict):
        return []

    video_ids: list[str] = []
    raw_urls: list[str] = []
    bitrate_data: list[dict] = []

    def collect_play_obj(obj):
        if not isinstance(obj, dict):
            return
        video_ids.extend(_video_ids_from_obj(obj))
        for url in obj.get("url_list") or []:
            if isinstance(url, str):
                raw_urls.append(url)

    for key in ("play_addr", "play_addr_h264", "play_addr_265", "play_addr_lowbr", "download_addr"):
        collect_play_obj(video.get(key))

    for entry in video.get("bit_rate") or []:
        if isinstance(entry, dict):
            bitrate_data.append(entry)
            collect_play_obj(entry.get("play_addr"))

    # 同一视频可能出现在多个字段中，按 ID 去重
    unique_ids: list[str] = []
    for video_id in video_ids:
        if video_id not in unique_ids:
            unique_ids.append(video_id)

    candidates: list[str] = []

    # 标准无水印播放端点：通常可直接拿到 1080P 原画（H.264）
    for video_id in unique_ids:
        encoded = urllib.parse.urlencode({"video_id": video_id})
        candidates.append(
            f"https://www.iesdouyin.com/aweme/v1/play/?{encoded}&ratio=1080p&line=0"
        )
        candidates.append(
            f"https://api-play-hl.amemv.com/aweme/v1/play/?{encoded}&line=0&ratio=1080p"
        )
        candidates.append(
            f"https://www.iesdouyin.com/aweme/v1/play/?{encoded}&ratio=720p&line=0"
        )

    # 直接 CDN 流（已带签名，不能随意改动 query）
    def resolution(entry: dict) -> int:
        play_addr = entry.get("play_addr") if isinstance(entry, dict) else None
        if not isinstance(play_addr, dict):
            return 0
        try:
            return int(play_addr.get("width") or 0) * int(play_addr.get("height") or 0)
        except (TypeError, ValueError):
            return 0

    # 优先高分辨率、高码率的流
    bitrate_data.sort(
        key=lambda entry: (resolution(entry), entry.get("bit_rate") or 0),
        reverse=True,
    )
    direct_urls: list[str] = []
    for entry in bitrate_data:
        play_addr = entry.get("play_addr") or {}
        for url in play_addr.get("url_list") or []:
            if isinstance(url, str):
                direct_urls.append(_make_no_watermark_url(url))
    direct_urls.extend(_make_no_watermark_url(url) for url in raw_urls)

    ordered: list[str] = []
    # 构造的 1080P 地址放前面，其次是 SSR 里的原始播放地址和其他直链
    for url in candidates + direct_urls:
        if url and url not in ordered:
            ordered.append(url)
    return ordered


def parse_post(item: dict, aweme_id: str) -> PostInfo:
    title, author = _title_and_author(item)
    images: list[list[str]] = []
    for obj in _raw_image_objects(item):
        urls = _image_urls_from_object(obj)
        if urls:
            # SSR 的 url_list 通常由低清到高清排列，最后一个一般是无水印高质量版本
            images.append(list(reversed(urls)))

    # 图文作品里经常还带一个用于配乐的占位 video 字段，不能把它当成正文视频。
    video_urls = [] if images else _video_urls(item)
    if not images and not video_urls:
        raise DouyinDownloadError(
            "作品里没有找到可下载的视频或图片。它可能是直播、纯音乐、合集或受限制的作品。"
        )

    return PostInfo(
        aweme_id=str(item.get("aweme_id") or aweme_id),
        title=title,
        author=author,
        images=images,
        video_urls=video_urls,
    )


# ---------------------------------------------------------------------------
# 下载
# ---------------------------------------------------------------------------


def _format_size(size: float) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024
    return f"{value:.1f} GB"


def _detect_extension(first: bytes, content_type: str, kind: str) -> Optional[str]:
    content_type = (content_type or "").lower()

    if kind == "image":
        if first.startswith(b"\xff\xd8\xff"):
            return ".jpg"
        if first.startswith(b"\x89PNG\r\n\x1a\n"):
            return ".png"
        if first[:6] in (b"GIF87a", b"GIF89a"):
            return ".gif"
        if first[:4] == b"RIFF" and first[8:12] == b"WEBP":
            return ".webp"
        if first[:2] == b"BM":
            return ".bmp"
        if first[4:12] in (b"ftypavif", b"ftypavis"):
            return ".avif"
        if content_type.startswith("image/jpeg"):
            return ".jpg"
        if content_type.startswith("image/png"):
            return ".png"
        if content_type.startswith("image/webp"):
            return ".webp"
        if content_type.startswith("image/gif"):
            return ".gif"
        return None

    if first[4:8] == b"ftyp":
        if content_type.startswith("video/quicktime"):
            return ".mov"
        return ".mp4"
    if first[:4] == b"\x1a\x45\xdf\xa3":
        return ".webm"
    if content_type.startswith("video/"):
        if "quicktime" in content_type:
            return ".mov"
        if "webm" in content_type:
            return ".webm"
        return ".mp4"
    return None


def _download_media(
    candidates: Iterable[str],
    folder: Path,
    stem: str,
    kind: str,
    progress: Optional[ProgressCallback],
    label: str,
    fraction_base: float,
    fraction_span: float,
) -> Path:
    candidates = [url for url in candidates if url]
    if not candidates:
        raise DouyinDownloadError(f"{label}没有可用的下载地址。")

    temp_path = folder / f".{stem}.part"
    last_error: Optional[BaseException] = None

    for url in candidates:
        try:
            request = urllib.request.Request(url, headers=MEDIA_HEADERS)
            with urllib.request.urlopen(request, timeout=60) as response:
                content_type = response.headers.get("Content-Type", "")
                if content_type.lower().startswith(("text/", "application/json")):
                    raise ValueError("服务器返回的不是媒体文件")
                total = 0
                try:
                    total = int(response.headers.get("Content-Length") or 0)
                except (TypeError, ValueError):
                    total = 0

                first = response.read(64 * 1024)
                extension = _detect_extension(first, content_type, kind)
                if not extension:
                    raise ValueError("无法识别返回的文件类型")

                written = 0
                last_emit = 0.0
                with temp_path.open("wb") as output:
                    if first:
                        output.write(first)
                        written += len(first)
                    while True:
                        chunk = response.read(256 * 1024)
                        if not chunk:
                            break
                        output.write(chunk)
                        written += len(chunk)
                        now = time.monotonic()
                        if progress and total and (now - last_emit >= 0.25 or written >= total):
                            ratio = min(written / total, 1.0)
                            progress(
                                f"{label} {_format_size(written)} / {_format_size(total)} ({ratio * 100:.0f}%)",
                                fraction_base + fraction_span * ratio,
                            )
                            last_emit = now

            if written <= 0:
                raise ValueError("下载到的文件为空")

            final_path = folder / f"{stem}{extension}"
            os.replace(temp_path, final_path)

            # 重复下载时清掉同一序号下其他格式的旧文件
            old_exts = IMAGE_EXTS if kind == "image" else VIDEO_EXTS
            for old_ext in old_exts:
                if old_ext == extension:
                    continue
                old_path = folder / f"{stem}{old_ext}"
                if old_path.exists():
                    try:
                        old_path.unlink()
                    except OSError:
                        pass

            if progress:
                progress(label + " 完成", fraction_base + fraction_span)
            return final_path

        except Exception as exc:
            last_error = exc
            if temp_path.exists():
                try:
                    temp_path.unlink()
                except OSError:
                    pass
            continue

    if temp_path.exists():
        try:
            temp_path.unlink()
        except OSError:
            pass
    raise DouyinDownloadError(f"{label}下载失败：{last_error or '所有备用地址均不可用'}")


def download_post(
    text: str,
    output_dir: str | os.PathLike[str] | None = None,
    progress: Optional[ProgressCallback] = None,
) -> DownloadResult:
    """解析并下载一条抖音分享链接。"""
    if progress:
        progress("正在解析分享链接…", None)
    aweme_id, _final_url = resolve_input(text)

    if progress:
        progress(f"已识别作品 ID：{aweme_id}", None)
        progress("正在获取作品信息…", None)
    item = fetch_post_item(aweme_id)
    post = parse_post(item, aweme_id)

    base_output = Path(output_dir).expanduser().resolve() if output_dir else default_output_dir()
    try:
        base_output.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise DouyinDownloadError(f"无法创建保存目录：{base_output}（{exc}）") from exc

    folder = base_output / f"{_safe_name(post.title)}_{post.aweme_id}"
    try:
        folder.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise DouyinDownloadError(f"无法创建作品目录：{folder}（{exc}）") from exc

    if progress:
        progress(f"作品：{post.title[:80]}", None)
        if post.author:
            progress(f"作者：{post.author}", None)
        progress(f"保存到：{folder}", None)

    files: list[Path] = []
    warnings: list[str] = []

    if post.images:
        total_images = len(post.images)
        if progress:
            progress(f"找到 {total_images} 张图片，开始下载…", 0.0)
        width = max(2, len(str(total_images)))
        for index, candidates in enumerate(post.images, start=1):
            label = f"正在下载图片 {index}/{total_images}"
            try:
                file_path = _download_media(
                    candidates,
                    folder,
                    f"{index:0{width}d}",
                    "image",
                    progress,
                    label,
                    (index - 1) / total_images,
                    1 / total_images,
                )
                files.append(file_path)
                if progress:
                    progress(f"已保存图片：{file_path.name}", None)
            except DouyinDownloadError as exc:
                warnings.append(str(exc))
                if progress:
                    progress(f"第 {index} 张图片失败：{exc}", None)
        if not files:
            detail = warnings[-1] if warnings else "没有可用的图片地址"
            raise DouyinDownloadError(f"所有图片都下载失败了：{detail}")
        if progress:
            # 存在失败图片时进度条仍走到结尾，最终状态由 warnings 体现
            progress(f"图片下载结束，成功 {len(files)}/{total_images} 张", 1.0)
    else:
        total_videos = len(post.video_urls)
        if progress:
            progress(f"找到无水印视频流（{total_videos} 个候选地址），开始下载…", 0.0)
        file_path = _download_media(
            post.video_urls,
            folder,
            "video",
            "video",
            progress,
            "正在下载视频",
            0.0,
            1.0,
        )
        files.append(file_path)
        if progress:
            progress(f"已保存视频：{file_path.name}", 1.0)

    return DownloadResult(
        aweme_id=post.aweme_id,
        title=post.title,
        kind=post.kind,
        folder=folder,
        files=files,
        warnings=warnings,
    )


# ---------------------------------------------------------------------------
# 命令行
# ---------------------------------------------------------------------------


def _cli_progress_factory():
    state = {"last_bucket": -1, "last_message": ""}

    def report(message: str, fraction: Optional[float]) -> None:
        if fraction is None:
            if message != state["last_message"]:
                print(message)
                state["last_message"] = message
            return
        bucket = int(max(0.0, min(fraction, 1.0)) * 10)
        if bucket != state["last_bucket"] or message.endswith("完成"):
            print(f"[{int(max(0.0, min(fraction, 1.0)) * 100):3d}%] {message}")
            state["last_bucket"] = bucket
            state["last_message"] = message

    return report


def _run_cli(links: list[str], output: str) -> int:
    exit_code = 0
    for index, link in enumerate(links, start=1):
        if len(links) > 1:
            print(f"\n===== 第 {index}/{len(links)} 条 =====")
        try:
            result = download_post(link, output, _cli_progress_factory())
        except DouyinDownloadError as exc:
            print(f"错误：{exc}", file=sys.stderr)
            exit_code = 1
            continue

        print(f"\n完成：{result.title[:80]}")
        print(f"目录：{result.folder}")
        for file_path in result.files:
            print(f"  - {file_path.name}")
        for warning in result.warnings:
            print(f"  警告：{warning}")
    return exit_code


# ---------------------------------------------------------------------------
# 简单图形界面（Tkinter，Python 自带的 GUI 库）
# ---------------------------------------------------------------------------


def _enable_windows_dpi_awareness() -> None:
    """让 Tk 自己处理高 DPI，避免系统目录选择框切换缩放后主窗口突然变小。"""
    if os.name != "nt":
        return

    # Windows 10 1703+：Per-Monitor V2。必须在创建任何 Tk 窗口之前调用。
    try:
        user32 = ctypes.windll.user32
        if hasattr(user32, "SetProcessDpiAwarenessContext"):
            if user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
                return
    except Exception:
        pass

    # 旧版 Windows 的兜底方案。
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
        return
    except Exception:
        pass

    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


def _open_folder(path: Path) -> None:
    try:
        if os.name == "nt":
            os.startfile(str(path))  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(path)])
        else:
            subprocess.Popen(["xdg-open", str(path)])
    except Exception as exc:
        raise DouyinDownloadError(f"无法打开文件夹：{exc}") from exc


def launch_gui(initial_output: Optional[str] = None) -> None:
    # 必须在第一次创建 Tk 窗口前完成设置。
    _enable_windows_dpi_awareness()

    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk
    from tkinter.scrolledtext import ScrolledText

    class App:
        def __init__(self, root: tk.Tk):
            self.root = root
            self.root.title(f"{APP_NAME} v{APP_VERSION}")

            # Tk 转为 DPI 感知后，geometry 使用的是物理像素。
            # 按系统缩放比例放大初始尺寸，保持和普通窗口相近的观感。
            try:
                ui_scale = max(1.0, root.winfo_fpixels("1i") / 96.0)
            except tk.TclError:
                ui_scale = 1.0
            self.root.geometry(
                f"{round(760 * ui_scale)}x{round(540 * ui_scale)}"
            )
            self.root.minsize(round(620 * ui_scale), round(430 * ui_scale))
            self.queue: queue.Queue = queue.Queue()
            self.running = False
            self.last_folder = Path(initial_output or default_output_dir())

            try:
                self.root.option_add("*Font", ("Microsoft YaHei UI", 10))
            except tk.TclError:
                pass

            container = ttk.Frame(root, padding=12)
            container.pack(fill="both", expand=True)
            container.columnconfigure(0, weight=1)

            ttk.Label(
                container,
                text="1. 粘贴抖音分享链接或整段分享文案（Ctrl+V 或右键粘贴）：",
            ).grid(row=0, column=0, columnspan=3, sticky="w")
            self.link_text = tk.Text(container, height=4, wrap="word")
            self.link_text.grid(row=1, column=0, columnspan=3, sticky="nsew", pady=(4, 10))

            ttk.Label(container, text="2. 保存位置：").grid(row=2, column=0, sticky="w")
            self.output_var = tk.StringVar(value=str(self.last_folder))
            self.output_entry = ttk.Entry(container, textvariable=self.output_var)
            self.output_entry.grid(row=2, column=1, sticky="ew", padx=(6, 6))
            ttk.Button(container, text="选择目录", command=self.choose_output).grid(
                row=2, column=2, sticky="ew"
            )

            button_row = ttk.Frame(container)
            button_row.grid(row=3, column=0, columnspan=3, sticky="ew", pady=(10, 4))
            self.start_button = ttk.Button(button_row, text="开始下载", command=self.start)
            self.start_button.pack(side="left")
            self.paste_button = ttk.Button(button_row, text="粘贴链接", command=self.paste)
            self.paste_button.pack(side="left", padx=(8, 0))
            self.open_button = ttk.Button(
                button_row, text="打开保存文件夹", command=self.open_last_folder
            )
            self.open_button.pack(side="left", padx=(8, 0))

            self.progress = ttk.Progressbar(container, mode="determinate", maximum=100)
            self.progress.grid(row=4, column=0, columnspan=3, sticky="ew", pady=(6, 4))

            self.status_var = tk.StringVar(value="把分享链接粘贴到上面，然后点“开始下载”。")
            ttk.Label(container, textvariable=self.status_var, wraplength=700).grid(
                row=5, column=0, columnspan=3, sticky="w", pady=(0, 4)
            )

            self.log = ScrolledText(container, height=14, state="disabled", wrap="word")
            self.log.grid(row=6, column=0, columnspan=3, sticky="nsew", pady=(4, 0))
            container.rowconfigure(6, weight=1)
            container.columnconfigure(1, weight=1)

            self._install_edit_actions()
            self.root.protocol("WM_DELETE_WINDOW", self.on_close)
            self.root.after_idle(self.link_text.focus_set)

        def _install_edit_actions(self) -> None:
            """给链接输入框和保存位置输入框补上明确的粘贴/右键菜单。"""
            self.link_menu = tk.Menu(self.root, tearoff=0)
            self.link_menu.add_command(label="粘贴到光标处", command=self.paste_at_cursor)
            self.link_menu.add_command(label="粘贴并替换全部内容", command=self.paste)
            self.link_menu.add_separator()
            self.link_menu.add_command(label="全选", command=self.select_all_link)
            self.link_menu.add_command(label="复制选中内容", command=self.copy_link_selection)
            self.link_menu.add_command(label="清空", command=self.clear_link)

            self.output_menu = tk.Menu(self.root, tearoff=0)
            self.output_menu.add_command(label="粘贴到光标处", command=self.paste_output)
            self.output_menu.add_command(label="粘贴并替换保存位置", command=self.replace_output)
            self.output_menu.add_separator()
            self.output_menu.add_command(label="全选", command=self.select_all_output)

            self.link_text.bind("<Control-v>", self.paste_at_cursor)
            self.link_text.bind("<Control-V>", self.paste_at_cursor)
            self.link_text.bind("<Shift-Insert>", self.paste_at_cursor)
            self.link_text.bind("<Control-a>", self.select_all_link)
            self.link_text.bind("<Control-A>", self.select_all_link)
            self.link_text.bind("<Button-3>", self.show_link_menu)

            self.output_entry.bind("<Control-v>", self.paste_output)
            self.output_entry.bind("<Control-V>", self.paste_output)
            self.output_entry.bind("<Control-a>", self.select_all_output)
            self.output_entry.bind("<Control-A>", self.select_all_output)
            self.output_entry.bind("<Button-3>", self.show_output_menu)

        def _clipboard_text(self) -> Optional[str]:
            try:
                value = self.root.clipboard_get()
            except tk.TclError:
                value = ""
            if not value:
                messagebox.showinfo("提示", "剪贴板里没有可用文本。", parent=self.root)
                return None
            return value

        def paste_at_cursor(self, event=None):
            value = self._clipboard_text()
            if value is None:
                return "break" if event is not None else None
            try:
                if self.link_text.tag_ranges("sel"):
                    self.link_text.delete("sel.first", "sel.last")
            except tk.TclError:
                pass
            self.link_text.insert("insert", value)
            self.link_text.see("insert")
            self.link_text.focus_set()
            self.status_var.set("已粘贴，可以开始下载。")
            return "break" if event is not None else None

        def select_all_link(self, event=None):
            self.link_text.tag_add("sel", "1.0", "end-1c")
            self.link_text.mark_set("insert", "end-1c")
            self.link_text.focus_set()
            return "break" if event is not None else None

        def copy_link_selection(self, event=None):
            try:
                value = self.link_text.get("sel.first", "sel.last")
            except tk.TclError:
                return "break" if event is not None else None
            if value:
                self.root.clipboard_clear()
                self.root.clipboard_append(value)
            return "break" if event is not None else None

        def clear_link(self, event=None):
            self.link_text.delete("1.0", "end")
            self.link_text.focus_set()
            self.status_var.set("把分享链接粘贴到上面，然后点“开始下载”。")
            return "break" if event is not None else None

        def show_link_menu(self, event):
            self.link_text.mark_set("insert", self.link_text.index(f"@{event.x},{event.y}"))
            self.link_text.focus_set()
            try:
                self.link_menu.tk_popup(event.x_root, event.y_root)
            finally:
                self.link_menu.grab_release()
            return "break"

        def paste_output(self, event=None):
            value = self._clipboard_text()
            if value is None:
                return "break" if event is not None else None
            try:
                if self.output_entry.selection_present():
                    self.output_entry.delete("sel.first", "sel.last")
            except tk.TclError:
                pass
            self.output_entry.insert("insert", value)
            self.output_entry.focus_set()
            return "break" if event is not None else None

        def replace_output(self, event=None):
            value = self._clipboard_text()
            if value is None:
                return "break" if event is not None else None
            self.output_entry.delete(0, "end")
            self.output_entry.insert(0, value)
            self.output_entry.focus_set()
            return "break" if event is not None else None

        def select_all_output(self, event=None):
            self.output_entry.selection_range(0, "end")
            self.output_entry.icursor("end")
            self.output_entry.focus_set()
            return "break" if event is not None else None

        def show_output_menu(self, event):
            self.output_entry.focus_set()
            try:
                self.output_menu.tk_popup(event.x_root, event.y_root)
            finally:
                self.output_menu.grab_release()
            return "break"

        def choose_output(self) -> None:
            initial = self.output_var.get().strip() or str(default_output_dir())
            directory = filedialog.askdirectory(initialdir=initial, title="选择保存目录")
            if directory:
                self.output_var.set(directory)

        def paste(self, event=None):
            value = self._clipboard_text()
            if value is None:
                return "break" if event is not None else None
            self.link_text.delete("1.0", "end")
            self.link_text.insert("1.0", value)
            self.link_text.mark_set("insert", "end-1c")
            self.link_text.see("insert")
            self.link_text.focus_set()
            self.status_var.set("链接已粘贴，可以开始下载。")
            return "break" if event is not None else None

        def open_last_folder(self) -> None:
            folder = self.last_folder
            try:
                folder.mkdir(parents=True, exist_ok=True)
                _open_folder(folder)
            except (OSError, DouyinDownloadError) as exc:
                messagebox.showerror("无法打开", str(exc))

        def append_log(self, message: str) -> None:
            timestamp = time.strftime("%H:%M:%S")
            self.log.configure(state="normal")
            self.log.insert("end", f"[{timestamp}] {message}\n")
            self.log.see("end")
            self.log.configure(state="disabled")

        def start(self) -> None:
            if self.running:
                return
            link_text = self.link_text.get("1.0", "end").strip()
            if not link_text:
                messagebox.showwarning("缺少链接", "请先粘贴抖音分享链接。")
                return
            output = self.output_var.get().strip()
            if not output:
                messagebox.showwarning("缺少保存位置", "请选择保存目录。")
                return

            self.running = True
            self.last_folder = Path(output).expanduser()
            self.start_button.configure(state="disabled")
            self.paste_button.configure(state="disabled")
            self.progress["value"] = 0
            self.status_var.set("正在处理，请稍候…")
            self.log.configure(state="normal")
            self.log.delete("1.0", "end")
            self.log.configure(state="disabled")
            self.append_log("开始下载…")

            thread = threading.Thread(
                target=self.worker,
                args=(link_text, output),
                daemon=True,
            )
            thread.start()
            self.root.after(80, self.poll_queue)

        def worker(self, link_text: str, output: str) -> None:
            try:
                result = download_post(
                    link_text,
                    output,
                    lambda message, fraction: self.queue.put(("progress", (message, fraction))),
                )
            except DouyinDownloadError as exc:
                self.queue.put(("error", exc))
            except Exception as exc:  # 未预期错误也要展示出来，不能静默失败
                self.queue.put(("error", DouyinDownloadError(f"发生未预期错误：{exc}")))
            else:
                self.queue.put(("done", result))

        def poll_queue(self) -> None:
            finished = False
            try:
                while True:
                    kind, payload = self.queue.get_nowait()
                    if kind == "progress":
                        message, fraction = payload
                        self.status_var.set(message)
                        if fraction is not None:
                            self.progress["value"] = max(0.0, min(1.0, fraction)) * 100
                    elif kind == "error":
                        finished = True
                        self.running = False
                        self.start_button.configure(state="normal")
                        self.paste_button.configure(state="normal")
                        self.progress["value"] = 0
                        self.status_var.set("下载失败，请检查链接或网络后重试。")
                        self.append_log(f"失败：{payload}")
                        self.root.update_idletasks()
                        messagebox.showerror("下载失败", str(payload), parent=self.root)
                        self.link_text.focus_set()
                    elif kind == "done":
                        finished = True
                        self.running = False
                        self.last_folder = payload.folder
                        self.start_button.configure(state="normal")
                        self.paste_button.configure(state="normal")

                        # 完成一个任务后，清空链接并重置进度，方便直接处理下一条。
                        self.progress["value"] = 0
                        self.link_text.delete("1.0", "end")
                        self.link_text.mark_set("insert", "1.0")
                        self.status_var.set("把分享链接粘贴到上面，然后点“开始下载”。")

                        self.append_log(f"完成：{payload.title[:80]}")
                        self.append_log(f"保存目录：{payload.folder}")
                        for file_path in payload.files:
                            self.append_log(f"已保存：{file_path}")
                        for warning in payload.warnings:
                            self.append_log(f"警告：{warning}")

                        file_names = [file_path.name for file_path in payload.files]
                        if len(file_names) > 6:
                            files_text = "、".join(file_names[:6]) + f" 等 {len(file_names)} 个文件"
                        else:
                            files_text = "、".join(file_names)
                        title = " ".join(payload.title.split())[:100]
                        message = (
                            f"作品：{title}\n"
                            f"已保存 {len(payload.files)} 个文件：{files_text}\n\n"
                            f"保存位置：\n{payload.folder}"
                        )
                        if payload.warnings:
                            message += f"\n\n有 {len(payload.warnings)} 个文件下载失败，详情见程序日志。"
                        self.root.update_idletasks()
                        if payload.warnings:
                            messagebox.showwarning(
                                "下载完成（部分文件失败）",
                                message,
                                parent=self.root,
                            )
                        else:
                            messagebox.showinfo("下载完成", message, parent=self.root)
                        self.link_text.focus_set()
            except queue.Empty:
                pass

            if not finished:
                self.root.after(80, self.poll_queue)

        def on_close(self) -> None:
            if self.running:
                if not messagebox.askyesno("退出", "正在下载，确定要退出吗？"):
                    return
            self.root.destroy()

    root = tk.Tk()
    App(root)
    root.mainloop()


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="抖音无水印视频/图集下载器。不带参数运行会打开图形界面。",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例：\n"
            "  python open.py \"https://v.douyin.com/xxxx/\"\n"
            "  python open.py \"https://www.douyin.com/note/xxxx\" -o D:\\\\下载\n"
            "  python open.py --gui\n"
        ),
    )
    parser.add_argument("links", nargs="*", help="一条或多条抖音分享链接/分享文案")
    parser.add_argument(
        "-o",
        "--output",
        default=str(default_output_dir()),
        help=f"保存目录（默认：{default_output_dir()}）",
    )
    parser.add_argument("--gui", action="store_true", help="强制打开图形界面")
    parser.add_argument("--version", action="version", version=f"%(prog)s {APP_VERSION}")
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.gui or not args.links:
        try:
            launch_gui(args.output)
        except Exception as exc:
            # 在 pythonw 下没有控制台，尽量用弹窗告知
            try:
                import tkinter as tk
                from tkinter import messagebox

                root = tk.Tk()
                root.withdraw()
                messagebox.showerror("启动失败", f"无法打开图形界面：{exc}")
                root.destroy()
            except Exception:
                print(f"无法打开图形界面：{exc}", file=sys.stderr)
            return 1
        return 0

    return _run_cli(args.links, args.output)


if __name__ == "__main__":
    raise SystemExit(main())
