#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
快手视频下载工具 (kuaishou_dl)
==============================
支持：
  * 分享短链  https://v.kuaishou.com/xxxx
  * PC 网页长链 https://www.kuaishou.com/short-video/<photoId>
  * 手机 H5  https://v.m.chenzhongtech.com/fw/photo/<photoId>
  * 用户主页 https://www.kuaishou.com/profile/<userId>  (批量下载)

解析通道（依次尝试，失败自动降级）：
  1. 移动端 H5 页面的 window.INIT_STATE（快手当前主力可用通道）
  2. 桌面端页面内嵌 window.__APOLLO_STATE__
  3. GraphQL visionVideoDetail 接口（需要登录态 Cookie 才可用）

用法：
  python kuaishou_dl.py <链接或分享文本> [-o 输出目录]
  python kuaishou_dl.py <链接> --list-formats
  python kuaishou_dl.py <链接> -f f2
  python kuaishou_dl.py <主页链接> -o ./out --max 20
  echo 链接 | python kuaishou_dl.py -          # 从 stdin 读取，每行一个

依赖：requests（已安装）
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse

import requests

# Windows 控制台默认 GBK，强制 stdout 用 UTF-8 避免中文乱码
if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36"
)
MOBILE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
)

GRAPHQL_URLS = [
    "https://www.kuaishou.com/graphql",
    "https://video.kuaishou.com/graphql",
]

DETAIL_QUERY = """query visionVideoDetail($photoId: String, $type: String, $page: String, $webPageArea: String) {
  visionVideoDetail(photoId: $photoId, type: $type, page: $page, webPageArea: $webPageArea) {
    status
    type
    author { id name headerUrl __typename }
    photo {
      id duration caption likeCount realLikeCount coverUrl photoUrl
      liked timestamp viewCount videoRatio stereoType
      photoH265Url croppedPhotoUrl
      mainMvUrls { url __typename }
      manifest {
        mediaType businessType version
        adaptationSet {
          id duration
          representation {
            id defaultSelect backupUrl codecs url height width
            avgBitrate maxBitrate qualityType qualityLabel frameRate hidden
            __typename
          }
          __typename
        }
        __typename
      }
      __typename
    }
    tags { type name __typename }
    __typename
  }
}"""

PROFILE_QUERY = """query visionProfilePhotoList($pcursor: String, $userId: String, $page: String, $webPageArea: String) {
  visionProfilePhotoList(pcursor: $pcursor, userId: $userId, page: $page, webPageArea: $webPageArea) {
    result
    pcursor
    feeds {
      type
      author { id name headerUrl __typename }
      photo {
        id duration caption likeCount coverUrl photoUrl timestamp viewCount
        __typename
      }
      __typename
    }
    __typename
  }
}"""


# ---------------------------------------------------------------------------
# 数据模型
# ---------------------------------------------------------------------------

@dataclass
class Format:
    format_id: str
    url: str
    height: int = 0
    width: int = 0
    codec: str = ""
    bitrate: int = 0
    label: str = ""
    size: int = 0

    def describe(self) -> str:
        res = f"{self.width}x{self.height}" if self.width and self.height else "?"
        br = f"{self.bitrate} kbps" if self.bitrate else ""
        sz = f"{self.size / 1024 / 1024:.1f}MB" if self.size else ""
        return f"{self.format_id:<6} {res:<12} {self.codec:<8} {br:<12} {sz:<9} {self.label}"


@dataclass
class VideoInfo:
    photo_id: str = ""
    title: str = ""
    author: str = ""
    author_id: str = ""
    cover_url: str = ""
    duration: float = 0.0
    page_url: str = ""
    formats: list[Format] = field(default_factory=list)
    raw: dict = field(default_factory=dict)

    def best_format(self) -> Format | None:
        if not self.formats:
            return None
        return max(self.formats, key=lambda f: (f.height, f.bitrate, f.size))


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------

def extract_urls(text: str) -> list[str]:
    """从分享文本里抠出 http(s) 链接。"""
    return re.findall(r"https?://[^\s\u4e00-\u9fff，。！？、；：\"'<>()\[\]]+", text or "")


def extract_bare_urls(text: str) -> list[str]:
    """没有 http:// 前缀的裸域名链接，如 v.kuaishou.com/xxxx、kuaishou.com/short-video/xxx。"""
    return re.findall(
        r"(?<![/\w])(?:[\w-]+\.)*(?:kuaishou\.com|chenzhongtech\.com|gifshow\.com|kwai\.com)"
        r"/[^\s\u4e00-\u9fff，。！？、；：\"'<>()\[\]]+",
        text or "",
    )


def looks_like_photo_id(text: str) -> bool:
    """判断一段文本是不是快手作品 id（3x 开头的字母数字串）。"""
    return bool(re.fullmatch(r"[0-9a-z]{10,20}", (text or "").strip().lower()))


def extract_photo_id(url: str) -> str:
    """从各种形态的链接里提取作品 id。"""
    path = urlparse(url).path.rstrip("/")
    for marker in ("/short-video/", "/fw/photo/", "/photo/", "/video/"):
        if marker in path:
            return path.split(marker, 1)[1].split("/")[0].split("?")[0]
    seg = path.strip("/").split("/")
    return seg[-1] if seg else ""


def extract_user_id(url: str) -> str:
    path = urlparse(url).path.rstrip("/")
    if "/profile/" in path:
        return path.split("/profile/", 1)[1].split("/")[0].split("?")[0]
    return ""


def sanitize_filename(name: str, fallback: str = "kuaishou", max_len: int = 80) -> str:
    name = (name or "").strip().replace("\n", " ").replace("\r", " ")
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", name)
    name = re.sub(r"\s+", " ", name).strip(" .")
    return (name or fallback)[:max_len]


def human_size(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.1f}{unit}" if unit != "B" else f"{int(n)}B"
        n /= 1024
    return f"{n:.1f}GB"


def log(msg: str) -> None:
    print(msg, flush=True)


def _ascii_header(value: str) -> str:
    """把请求头的值转成 latin-1 可编码的 ASCII 串（非 ASCII 做 percent-encode）。

    requests 用 latin-1 编码请求头，URL 里带未转义的中文（如 ?trendingId=邓萃雯）
    直接塞进 Referer 会抛 UnicodeEncodeError。
    """
    if not value:
        return ""
    try:
        value.encode("latin-1")
        return value
    except UnicodeEncodeError:
        from urllib.parse import quote
        return quote(value, safe=":/?#[]@!$&'()*+,;=%~")


# ---------------------------------------------------------------------------
# 解析器
# ---------------------------------------------------------------------------

class KuaishouParser:
    def __init__(self, cookie: str = "", proxy: str = "", timeout: int = 20):
        self.timeout = timeout
        self.cookie = cookie
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": MOBILE_UA,
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        })
        if cookie:
            self.session.headers["Cookie"] = cookie
        if proxy:
            self.session.proxies.update({"http": proxy, "https": proxy})

    # -- 短链展开 ----------------------------------------------------------
    def resolve(self, url: str) -> str:
        if "v.kuaishou.com" not in url and "chenzhongtech.com" not in url:
            return url
        try:
            r = self.session.get(url, allow_redirects=True, timeout=self.timeout)
            return r.url or url
        except requests.RequestException as e:
            log(f"[warn] 短链展开失败: {e}")
            return url

    # -- 通道 1: 移动端 H5 的 window.INIT_STATE -----------------------------
    def _from_h5(self, photo_id: str) -> dict | None:
        url = f"https://v.m.chenzhongtech.com/fw/photo/{photo_id}"
        try:
            r = self.session.get(url, timeout=self.timeout)
            r.encoding = "utf-8"
        except requests.RequestException as e:
            log(f"[warn] H5 页面请求失败: {e}")
            return None
        html = r.text
        m = re.search(r"window\.INIT_STATE\s*=\s*(\{.*?\})\s*</script>", html, re.S)
        if not m:
            m = re.search(r"window\.INIT_STATE\s*=\s*(\{.*\})", html, re.S)
        if not m:
            return None
        try:
            data = json.loads(m.group(1))
        except json.JSONDecodeError:
            return None

        # key 被逐字符 -1 混淆，按结构递归查找，不认 key 名
        node = self._find_photo_node(data)
        if not node:
            return None
        author = {
            "id": node.get("userId") or node.get("userEid") or "",
            "name": node.get("userName") or "",
        }
        return {"photo": node, "author": author}

    @staticmethod
    def _find_photo_node(data: Any) -> dict | None:
        """递归找到同时含 photoId 与 mainMvUrls/manifest/atlas 的节点。"""
        stack = [data]
        best = None
        while stack:
            cur = stack.pop()
            if isinstance(cur, dict):
                if "photoId" in cur and (
                    "mainMvUrls" in cur or "manifest" in cur or "atlas" in cur
                ):
                    # 优先选有视频数据的节点
                    if cur.get("mainMvUrls") or cur.get("manifest"):
                        return cur
                    if best is None:
                        best = cur
                stack.extend(cur.values())
            elif isinstance(cur, list):
                stack.extend(cur)
        return best

    # -- 通道 2: 桌面端 __APOLLO_STATE__ -----------------------------------
    def _from_apollo(self, url: str) -> dict | None:
        try:
            r = self.session.get(url, timeout=self.timeout)
            r.encoding = "utf-8"
        except requests.RequestException as e:
            log(f"[warn] 桌面页请求失败: {e}")
            return None
        html = r.text
        m = re.search(r"window\.__APOLLO_STATE__\s*=\s*(\{.*?\})\s*;", html, re.S)
        if not m:
            return None
        try:
            data = json.loads(m.group(1))
        except json.JSONDecodeError:
            return None
        client = data.get("defaultClient") or {}
        photo = None
        for val in client.values():
            if isinstance(val, dict) and val.get("__typename") == "VisionVideoDetailPhoto":
                photo = val
                break
        if not photo or not (photo.get("photoUrl") or photo.get("manifest")):
            return None
        author = {}
        for val in client.values():
            if isinstance(val, dict) and val.get("__typename") == "VisionVideoDetailAuthor":
                author = val
                break
        return {"photo": photo, "author": author}

    # -- 通道 3: GraphQL ---------------------------------------------------
    def _graphql(self, photo_id: str, referer: str = "") -> dict | None:
        payload = {
            "operationName": "visionVideoDetail",
            "variables": {"photoId": photo_id, "page": "detail", "webPageArea": "profilexxnull"},
            "query": DETAIL_QUERY,
        }
        headers = {
            "Content-Type": "application/json",
            "User-Agent": DEFAULT_UA,
            "Origin": "https://www.kuaishou.com",
            "Referer": _ascii_header(referer) or f"https://www.kuaishou.com/short-video/{photo_id}",
        }
        for endpoint in GRAPHQL_URLS:
            try:
                r = self.session.post(endpoint, json=payload, headers=headers, timeout=self.timeout)
                data = r.json()
            except (requests.RequestException, json.JSONDecodeError, ValueError) as e:
                log(f"[warn] GraphQL {endpoint} 失败: {e}")
                continue
            detail = (data.get("data") or {}).get("visionVideoDetail") or {}
            photo = detail.get("photo") or {}
            if photo.get("photoUrl") or photo.get("manifest") or photo.get("mainMvUrls"):
                return {"photo": photo, "author": detail.get("author") or {}}
        return None

    # -- 统一解析 ----------------------------------------------------------
    def parse_video(self, url: str) -> VideoInfo:
        url = self.resolve(url)
        photo_id = extract_photo_id(url)
        if not photo_id:
            raise ValueError(f"无法从链接中提取作品 id: {url}")

        data = self._from_h5(photo_id)
        if not data:
            data = self._from_apollo(url)
        if not data:
            data = self._graphql(photo_id, referer=url)
        if not data:
            raise RuntimeError(
                "解析失败：H5 页面、桌面页、GraphQL 均未返回视频信息。"
                "可能是链接失效、作品被删，或快手限制了匿名访问（可尝试 --cookie 传入浏览器 Cookie）。"
            )

        photo = data.get("photo") or {}
        author = data.get("author") or {}
        duration = photo.get("duration") or 0
        if isinstance(duration, (int, float)) and duration > 1000:
            duration = duration / 1000.0
        info = VideoInfo(
            photo_id=str(photo.get("photoId") or photo.get("id") or photo_id),
            title=str(photo.get("caption") or "").strip(),
            author=str(author.get("name") or photo.get("userName") or ""),
            author_id=str(author.get("id") or photo.get("userId") or ""),
            cover_url=self._cover_url(photo),
            duration=float(duration or 0),
            page_url=url,
            raw=photo,
        )
        info.formats = self._collect_formats(photo)
        if not info.formats:
            if photo.get("singlePicture") or photo.get("atlas"):
                raise RuntimeError("这是图文/图集作品，没有视频可下载。")
            raise RuntimeError("解析到作品信息，但没有可下载的视频地址（可能需要登录）。")
        return info

    @staticmethod
    def _cover_url(photo: dict) -> str:
        for key in ("coverUrl", "coverUrls", "webpCoverUrls"):
            val = photo.get(key)
            if isinstance(val, str) and val:
                return val
            if isinstance(val, list) and val:
                first = val[0]
                if isinstance(first, str):
                    return first
                if isinstance(first, dict) and first.get("url"):
                    return first["url"]
        return ""

    @staticmethod
    def _collect_formats(photo: dict) -> list[Format]:
        out: list[Format] = []
        seen: set[str] = set()

        def add(url: str, *, height=0, width=0, codec="", bitrate=0, label="", size=0):
            if not url or not str(url).startswith("http") or url in seen:
                return
            seen.add(url)
            out.append(Format(
                format_id=f"f{len(out) + 1}", url=url,
                height=int(height or 0), width=int(width or 0),
                codec=str(codec or ""), bitrate=int(bitrate or 0),
                label=str(label or ""), size=int(size or 0),
            ))

        # manifest 各档位（H5 与 GraphQL 通用结构）
        manifest = photo.get("manifest") or {}
        for aset in manifest.get("adaptationSet") or []:
            for rep in aset.get("representation") or []:
                if not isinstance(rep, dict):
                    continue
                add(
                    rep.get("url") or (rep.get("backupUrl") or [""])[0] if isinstance(rep.get("backupUrl"), list) else rep.get("backupUrl", ""),
                    height=rep.get("height") or 0,
                    width=rep.get("width") or 0,
                    codec=str(rep.get("videoCodec") or rep.get("codecs") or ""),
                    bitrate=rep.get("maxBitrate") or rep.get("avgBitrate") or 0,
                    label=str(rep.get("qualityLabel") or rep.get("qualityType") or ""),
                    size=rep.get("fileSize") or 0,
                )

        # videoResource.json.h264 / hevc（GraphQL 结构）
        vr = photo.get("videoResource")
        if isinstance(vr, dict):
            j = vr.get("json") or {}
            for codec_key in ("h264", "hevc"):
                block = j.get(codec_key) or {}
                if not isinstance(block, dict):
                    continue
                for aset in block.get("adaptationSet") or []:
                    for rep in aset.get("representation") or []:
                        if not isinstance(rep, dict):
                            continue
                        add(
                            rep.get("url", ""),
                            height=rep.get("height") or 0,
                            width=rep.get("width") or 0,
                            codec=str(rep.get("codecs") or codec_key),
                            bitrate=rep.get("maxBitrate") or 0,
                            label=str(rep.get("qualityLabel") or codec_key),
                        )

        # 单文件直链
        add(photo.get("photoH265Url", ""), codec="hevc", label="single_hevc")
        add(photo.get("photoUrl", ""), codec="h264", label="single_h264")
        for mv in photo.get("mainMvUrls") or []:
            if isinstance(mv, dict):
                add(mv.get("url", ""), codec="main", label="mainMvUrls")
            elif isinstance(mv, str):
                add(mv, codec="main", label="mainMvUrls")

        # 去重：manifest 已覆盖的同一视频（按路径主干比对），不再重复列 mainMvUrls
        def stem(url: str) -> str:
            u = url.split("?", 1)[0]
            return u.rsplit("/", 1)[-1]
        covered = {stem(f.url) for f in out if f.height and f.width}
        out = [f for f in out if not (f.label == "mainMvUrls" and stem(f.url) in covered)]

        # 排序：分辨率高 → 码率高 → 编码优先级 h264 优先
        codec_rank = {"avc": 2, "h264": 2, "hevc": 1, "h265": 1}
        def sort_key(f: Format):
            c = next((r for k, r in codec_rank.items() if k in f.codec.lower()), 0)
            return (f.height, f.bitrate, c)
        out.sort(key=sort_key, reverse=True)
        for i, f in enumerate(out, 1):
            f.format_id = f"f{i}"
        return out

    # -- 用户主页批量 ------------------------------------------------------
    def parse_profile(self, url: str, max_count: int = 50) -> list[dict]:
        url = self.resolve(url)
        user_id = extract_user_id(url)
        if not user_id:
            raise ValueError(f"无法从链接中提取用户 id: {url}")
        results: list[dict] = []
        pcursor = ""
        while len(results) < max_count:
            payload = {
                "operationName": "visionProfilePhotoList",
                "variables": {"userId": user_id, "pcursor": pcursor, "page": "profile"},
                "query": PROFILE_QUERY,
            }
            headers = {
                "Content-Type": "application/json",
                "User-Agent": DEFAULT_UA,
                "Origin": "https://www.kuaishou.com",
                "Referer": _ascii_header(f"https://www.kuaishou.com/profile/{user_id}"),
            }
            data = None
            for endpoint in GRAPHQL_URLS:
                try:
                    r = self.session.post(endpoint, json=payload, headers=headers, timeout=self.timeout)
                    data = r.json()
                    break
                except (requests.RequestException, json.JSONDecodeError, ValueError):
                    continue
            if not data:
                break
            block = (data.get("data") or {}).get("visionProfilePhotoList") or {}
            feeds = block.get("feeds") or []
            if not feeds:
                break
            for feed in feeds:
                photo = feed.get("photo") or {}
                if not photo.get("id"):
                    continue
                results.append({
                    "photo_id": str(photo.get("id") or ""),
                    "title": str(photo.get("caption") or ""),
                    "author": str((feed.get("author") or {}).get("name") or ""),
                    "cover_url": str(photo.get("coverUrl") or ""),
                    "page_url": f"https://www.kuaishou.com/short-video/{photo.get('id')}",
                })
            pcursor = str(block.get("pcursor") or "")
            if not pcursor or pcursor == "no_more":
                break
        return results[:max_count]


# ---------------------------------------------------------------------------
# 下载
# ---------------------------------------------------------------------------

class Downloader:
    def __init__(self, parser: KuaishouParser, out_dir: str = ".", retries: int = 3):
        self.parser = parser
        self.out_dir = out_dir
        self.retries = retries

    def download(self, info: VideoInfo, fmt: Format | None = None, quiet: bool = False) -> str | None:
        fmt = fmt or info.best_format()
        if not fmt:
            log("[error] 没有可用格式")
            return None
        os.makedirs(self.out_dir, exist_ok=True)
        base = sanitize_filename(f"{info.author}_{info.title}" if info.author else info.title,
                                 fallback=info.photo_id or "kuaishou")
        path = os.path.join(self.out_dir, base + ".mp4")
        if os.path.exists(path) and os.path.getsize(path) > 0:
            log(f"[skip] 已存在: {path}")
            return path
        tmp = path + ".part"
        headers = {
            "User-Agent": MOBILE_UA,
            "Referer": "https://v.m.chenzhongtech.com/",
            "Accept": "*/*",
        }
        for attempt in range(1, self.retries + 1):
            try:
                with self.parser.session.get(fmt.url, headers=headers, stream=True,
                                              timeout=(15, 60)) as r:
                    r.raise_for_status()
                    total = int(r.headers.get("Content-Length") or 0) or fmt.size
                    done = 0
                    with open(tmp, "wb") as fh:
                        for chunk in r.iter_content(chunk_size=256 * 1024):
                            if not chunk:
                                continue
                            fh.write(chunk)
                            done += len(chunk)
                            if not quiet and total:
                                pct = done / total * 100
                                sys.stdout.write(f"\r  下载中 {pct:5.1f}% {human_size(done)}/{human_size(total)}")
                                sys.stdout.flush()
                    if not quiet and total:
                        sys.stdout.write("\n")
                if total and os.path.getsize(tmp) < total * 0.99:
                    raise IOError(f"文件不完整 {os.path.getsize(tmp)}/{total}")
                os.replace(tmp, path)
                log(f"[done] {path}  ({human_size(os.path.getsize(path))})")
                return path
            except Exception as e:
                log(f"[warn] 第 {attempt} 次下载失败: {e}")
                try:
                    if os.path.exists(tmp):
                        os.remove(tmp)
                except OSError:
                    pass
                if attempt < self.retries:
                    time.sleep(1.5 * attempt)
        log(f"[error] 下载失败: {base}")
        return None


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def cmd_download(args) -> int:
    parser = KuaishouParser(cookie=args.cookie, proxy=args.proxy, timeout=args.timeout)
    downloader = Downloader(parser, out_dir=args.out, retries=args.retries)

    inputs: list[str] = []
    if args.url:
        inputs.extend(args.url)
    if args.stdin or (not args.url and not sys.stdin.isatty()):
        for line in sys.stdin:
            line = line.strip()
            if line:
                inputs.append(line)
    if not inputs:
        log("请提供链接，或使用 -h 查看帮助。")
        return 2

    ok = fail = 0
    for raw in inputs:
        raw = raw.strip()
        if not raw:
            continue
        urls = extract_urls(raw)
        if not urls:
            # 没有 http:// 前缀：可能是不带协议的裸链接
            urls = ["https://" + u for u in extract_bare_urls(raw)]
        if not urls and looks_like_photo_id(raw):
            # 直接给了作品 id
            urls = [f"https://www.kuaishou.com/short-video/{raw}"]
        if not urls:
            log(f"\n[error] 这段文本里没有找到链接：{raw[:60]}")
            log("       请复制完整的快手分享链接（通常以 https://v.kuaishou.com/ 开头），")
            log("       或直接提供作品 id（如 3xbr5pi8hxi4e6s）。")
            fail += 1
            continue
        for url in urls:
            log(f"\n== 处理: {url}")
            try:
                if "/profile/" in url:
                    items = parser.parse_profile(url, max_count=args.max)
                    log(f"主页共解析到 {len(items)} 个作品")
                    for i, it in enumerate(items, 1):
                        log(f"\n[{i}/{len(items)}] {it['title'][:40]}")
                        try:
                            info = parser.parse_video(it["page_url"])
                            if downloader.download(info, quiet=args.quiet):
                                ok += 1
                            else:
                                fail += 1
                        except Exception as e:
                            log(f"[error] {e}")
                            fail += 1
                    continue

                info = parser.parse_video(url)
                log(f"作者: {info.author}  时长: {info.duration:.1f}s")
                log(f"标题: {info.title[:60]}")
                log(f"格式: {len(info.formats)} 个")
                for f in info.formats:
                    log("  " + f.describe())

                if args.list_formats:
                    ok += 1
                    continue

                fmt = None
                if args.format:
                    fmt = next((f for f in info.formats if f.format_id == args.format), None)
                    if not fmt:
                        log(f"[warn] 未找到格式 {args.format}，使用最佳")
                if args.cover and info.cover_url:
                    self_cover = os.path.join(args.out, sanitize_filename(info.photo_id, "cover") + ".jpg")
                    os.makedirs(args.out, exist_ok=True)
                    try:
                        rc = parser.session.get(info.cover_url, timeout=args.timeout)
                        rc.raise_for_status()
                        with open(self_cover, "wb") as fh:
                            fh.write(rc.content)
                        log(f"[cover] {self_cover}")
                    except Exception as e:
                        log(f"[warn] 封面下载失败: {e}")

                if downloader.download(info, fmt=fmt, quiet=args.quiet):
                    ok += 1
                else:
                    fail += 1
            except Exception as e:
                log(f"[error] {e}")
                fail += 1

    log(f"\n完成：成功 {ok}，失败 {fail}")
    return 0 if fail == 0 else 1


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="kuaishou_dl",
        description="快手视频下载工具（支持短链、作品页、用户主页批量）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""示例:
  python kuaishou_dl.py https://v.kuaishou.com/xxxx
  python kuaishou_dl.py "7.43 复制打开快手 https://v.kuaishou.com/xxxx"
  python kuaishou_dl.py https://www.kuaishou.com/short-video/3xbr5pi8hxi4e6s -o ./videos
  python kuaishou_dl.py <链接> --list-formats
  python kuaishou_dl.py <链接> -f f2
  python kuaishou_dl.py https://www.kuaishou.com/profile/<userId> --max 20
  echo 链接 | python kuaishou_dl.py -
""",
    )
    p.add_argument("url", nargs="*", help="快手链接或包含链接的分享文本；可多个")
    p.add_argument("-o", "--out", default=".", help="输出目录（默认当前目录）")
    p.add_argument("-f", "--format", default="", help="指定格式 id（先用 --list-formats 查看）")
    p.add_argument("--list-formats", action="store_true", help="只列出可用格式，不下载")
    p.add_argument("--cover", action="store_true", help="同时下载封面图")
    p.add_argument("--max", type=int, default=50, help="主页批量下载的最大条数（默认 50）")
    p.add_argument("--cookie", default="", help="自定义 Cookie（匿名被限流时使用）")
    p.add_argument("--proxy", default="", help="代理，如 http://127.0.0.1:7890")
    p.add_argument("--timeout", type=int, default=20, help="请求超时秒数（默认 20）")
    p.add_argument("--retries", type=int, default=3, help="下载重试次数（默认 3）")
    p.add_argument("--quiet", action="store_true", help="不显示下载进度")
    p.add_argument("--stdin", action="store_true", help="从标准输入读取链接（每行一个）")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    if args.url == ["-"]:
        args.url = []
        args.stdin = True
    return cmd_download(args)


if __name__ == "__main__":
    sys.exit(main())
