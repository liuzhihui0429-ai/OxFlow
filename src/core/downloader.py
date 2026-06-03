"""
OxFlow - Download Engine (Merged & Optimized)
Universal media & direct-file downloading with triple-insurance discovery.
"""

import logging
import mimetypes
import os
import re
import shutil
import threading
import time
from urllib.parse import parse_qs, unquote, urlparse

import requests
import yt_dlp

logger = logging.getLogger(__name__)

RESOLUTION_FORMAT_MAP = {
    "2160p": "bestvideo[height<=2160][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height<=2160]+bestaudio/best[height<=2160]",
    "1440p": "bestvideo[height<=1440][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height<=1440]+bestaudio/best[height<=1440]",
    "1080p": "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height<=1080]+bestaudio/best[height<=1080]",
    "720p": "bestvideo[height<=720][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height<=720]+bestaudio/best[height<=720]",
    "480p": "bestvideo[height<=480][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height<=480]+bestaudio/best[height<=480]",
    "360p": "bestvideo[height<=360][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height<=360]+bestaudio/best[height<=360]",
}

VIDEO_PLATFORMS = {
    "youtube.com",
    "youtu.be",
    "vimeo.com",
    "bilibili.com",
    "b23.tv",
    "tiktok.com",
    "facebook.com",
    "instagram.com",
    "twitter.com",
    "x.com",
}

BROWSER_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
DIRECT_PROBE_METHODS = ("HEAD", "GET")
RETRYABLE_ERROR_MARKERS = (
    "bytes read",
    "connection",
    "timeout",
    "HTTP 408",
    "HTTP 429",
    "HTTP 500",
    "HTTP 502",
    "HTTP 503",
    "HTTP 504",
    "Connection reset",
    "Connection aborted",
    "Broken pipe",
    "Network unreachable",
)


class DownloadEngine:
    def __init__(
        self,
        progress_callback=None,
        log_callback=None,
        ffmpeg_path=None,
        max_retries=10,
        concurrent_fragments=4,
        proxy=None,
        cookies_browser=None,
    ):
        self.progress_callback = progress_callback
        self.log_callback = log_callback
        self.max_retries = max_retries
        self.concurrent_fragments = concurrent_fragments
        self.proxy = proxy
        self.cookies_browser = cookies_browser
        self._is_cancelled = False
        self._lock = threading.Lock()
        self.ffmpeg_path = ffmpeg_path if ffmpeg_path else self._find_ffmpeg()

    def _find_ffmpeg(self):
        found = shutil.which("ffmpeg")
        if found:
            return os.path.dirname(found)
        for p in ("/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg", "/usr/bin/ffmpeg"):
            if os.path.exists(p):
                return os.path.dirname(p)
        return None

    def has_ffmpeg(self):
        return bool(self.ffmpeg_path)

    def _get_proxies(self):
        return {"http": self.proxy, "https": self.proxy} if self.proxy else None

    def get_info(self, url: str) -> dict:
        """Triple-insurance info discovery for direct files vs yt-dlp platforms."""
        parsed_url = urlparse(url)
        if parsed_url.scheme not in ("http", "https"):
            raise ValueError("Only http and https URLs are supported.")

        try:
            headers = {"User-Agent": BROWSER_UA, "Accept": "*/*"}
            filename = None

            params = parse_qs(parsed_url.query)
            if "filename" in params:
                filename = unquote(params["filename"][0])

            if any(platform in parsed_url.netloc for platform in VIDEO_PLATFORMS):
                pass
            else:
                for method in DIRECT_PROBE_METHODS:
                    request = requests.head if method == "HEAD" else requests.get
                    try:
                        resp = request(
                            url,
                            headers=headers,
                            allow_redirects=True,
                            timeout=10,
                            proxies=self._get_proxies(),
                            stream=(method == "GET"),
                        )
                    except requests.RequestException as e:
                        if method == "HEAD":
                            self._log(f"[DEBUG] HEAD probe failed, trying GET: {e}")
                            continue
                        raise
                    try:
                        if resp.status_code in (405, 403) and method == "HEAD":
                            continue
                        resp.raise_for_status()
                        final_url = resp.url or url
                        final_parsed = urlparse(final_url)
                        content_type = resp.headers.get("content-type", "").lower()
                        content_length = self._safe_int(resp.headers.get("content-length", 0))

                        filename = (
                            filename
                            or self._filename_from_content_disposition(
                                resp.headers.get("content-disposition", "")
                            )
                            or self._filename_from_url(final_parsed)
                            or self._filename_from_url(parsed_url)
                        )

                        is_asset = any(
                            d in final_parsed.netloc
                            for d in [
                                "githubusercontent.com",
                                "amazonaws.com",
                                "storage.googleapis.com",
                            ]
                        )
                        looks_like_file = bool(filename and os.path.splitext(filename)[1])
                        if (
                            is_asset
                            or looks_like_file
                            or (content_type and "text/html" not in content_type)
                        ):
                            ext = os.path.splitext(filename or "")[1].lstrip(".")
                            if not ext and content_type:
                                ext = (
                                    mimetypes.guess_extension(content_type.split(";")[0]) or ""
                                ).lstrip(".")
                            return {
                                "title": filename or "downloaded_file",
                                "is_direct": True,
                                "filesize": content_length,
                                "ext": ext,
                                "url": final_url,
                            }
                    finally:
                        resp.close()
        except Exception as e:
            self._log(f"[DEBUG] Probe failed: {e}")

        return self._extract_ydl_info(url)

    @staticmethod
    def _safe_int(value, default=0):
        try:
            return int(value or default)
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _filename_from_content_disposition(value):
        if not value:
            return None
        match = re.search(r"filename\*\s*=\s*(?:[A-Za-z0-9_-]+)?''([^;]+)", value)
        if match:
            return os.path.basename(unquote(match.group(1).strip().strip('"')))
        match = re.search(r'filename\s*=\s*"([^"]+)"', value) or re.search(
            r"filename\s*=\s*([^;]+)", value
        )
        if match:
            return os.path.basename(unquote(match.group(1).strip().strip('"')))
        return None

    @staticmethod
    def _filename_from_url(parsed_url):
        base = os.path.basename(unquote(parsed_url.path))
        return base if base and "." in base else None

    @staticmethod
    def _safe_filename(name):
        name = os.path.basename(name or "downloaded_file")
        name = re.sub(r'[\\/:*?"<>|]+', "_", name).strip()
        return name or "downloaded_file"

    def _extract_ydl_info(self, url):
        opts = {
            "quiet": True,
            "no_warnings": True,
            "nocheckcertificate": True,
            "noplaylist": True,
            "headers": {"User-Agent": BROWSER_UA},
            "socket_timeout": 60,
            "extractor_args": {
                "youtube": {
                    "player_client": ["ios", "web"], # 伪装成 iOS 客户端更稳定
                }
            },
            "remote_components": ["ejs:github"], # 启用远程 JS 解密组件
        }
        if self.proxy:
            opts["proxy"] = self.proxy

        # 1. 尝试使用用户选择的浏览器
        browsers_to_try = []
        if self.cookies_browser and self.cookies_browser.lower() != "none":
            browsers_to_try.append(self.cookies_browser.lower())
        
        # 加上备选方案
        if os.uname().sysname == "Darwin":
            for b in ["safari", "chrome", "edge", "firefox"]:
                if b not in browsers_to_try:
                    browsers_to_try.append(b)

        for browser in browsers_to_try:
            try:
                copts = opts.copy()
                copts["cookiesfrombrowser"] = (browser, None, None, None)
                with yt_dlp.YoutubeDL(copts) as ydl:
                    info = ydl.extract_info(url, download=False)
                    info["is_direct"] = False
                    # 成功后记住这个浏览器
                    self.cookies_browser = browser
                    return info
            except Exception as e:
                err_msg = str(e)
                if "could not find" in err_msg or "Permission denied" in err_msg or "Operation not permitted" in err_msg:
                    continue # 尝试下一个
                if "Sign in to confirm you're not a bot" not in err_msg:
                    # 如果不是机器人检测错误，而是其他错误（如URL无效），直接抛出
                    raise e

        # 2. 如果所有带 Cookie 的尝试都失败了，最后尝试不带 Cookie（万一现在又能用了呢）
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
                info["is_direct"] = False
                return info
        except Exception as e:
            if "Sign in to confirm you're not a bot" in str(e):
                self._log("[ERROR] YouTube 机器人检测拦截。建议：1. 在设置中更换浏览器 2. 在浏览器中登录 YouTube 后重试 3. 使用代理。")
            raise e

    def download(self, url, options):
        with self._lock:
            self._is_cancelled = False
        if self.proxy:
            options["proxy"] = self.proxy
        if self.cookies_browser:
            options["cookies_browser"] = self.cookies_browser
        if options.get("is_direct"):
            threading.Thread(target=self._download_direct, args=(url, options), daemon=True).start()
        else:
            threading.Thread(target=self._download_media, args=(url, options), daemon=True).start()

    def _download_media(self, url, options):
        res = options.get("resolution", "1080p")
        out_tmpl = options.get("outtmpl", "%(title)s.%(ext)s")
        proxy = options.get("proxy", self.proxy)
        cookies_browser = options.get("cookies_browser", self.cookies_browser)

        ydl_opts = {
            "format": RESOLUTION_FORMAT_MAP.get(res, RESOLUTION_FORMAT_MAP["1080p"]),
            "outtmpl": out_tmpl,
            "progress_hooks": [self._ydl_hook],
            "nocheckcertificate": True,
            "continuedl": True,
            "retries": self.max_retries,
            "fragment_retries": self.max_retries,
            "skip_unavailable_fragments": True,
            "socket_timeout": 60,
            "http_chunk_size": 1024 * 1024,
            "concurrent_fragment_downloads": min(
                options.get("concurrent_fragments", self.concurrent_fragments), 4
            ),
            "ffmpeg_location": self.ffmpeg_path,
            "headers": {"User-Agent": BROWSER_UA},
            "quiet": True,
            "no_warnings": True,
            "extractor_args": {
                "youtube": {
                    "player_client": ["ios", "web"],
                }
            },
            "remote_components": ["ejs:github"],
        }
        if self.ffmpeg_path:
            ydl_opts["ffmpeg_location"] = self.ffmpeg_path
            ydl_opts["merge_output_format"] = "mp4"
        if proxy:
            ydl_opts["proxy"] = proxy
        if options.get("audio_only"):
            ydl_opts["format"] = "bestaudio/best"
            if self.has_ffmpeg():
                ydl_opts["postprocessors"] = [
                    {
                        "key": "FFmpegExtractAudio",
                        "preferredcodec": "mp3",
                        "preferredquality": "320",
                    }
                ]

        # 构建浏览器尝试列表
        browsers_to_try = []
        if cookies_browser and cookies_browser.lower() != "none":
            browsers_to_try.append(cookies_browser.lower())
        if os.uname().sysname == "Darwin":
            for b in ["safari", "chrome", "edge", "firefox"]:
                if b not in browsers_to_try: browsers_to_try.append(b)
        browsers_to_try.append("none") # 最后尝试不带 Cookie

        success = False
        last_err = ""

        for browser in browsers_to_try:
            if self._is_cancelled: break
            try:
                current_opts = ydl_opts.copy()
                if browser != "none":
                    current_opts["cookiesfrombrowser"] = (browser, None, None, None)
                    self._log(f"[START] 下载尝试 (浏览器: {browser})...")
                else:
                    self._log(f"[START] 下载尝试 (无 Cookie 模式)...")
                
                with yt_dlp.YoutubeDL(current_opts) as ydl:
                    ydl.download([url])
                success = True
                break
            except Exception as e:
                last_err = str(e)
                if "could not find" in last_err or "Permission denied" in last_err:
                    continue
                if "Sign in to confirm you're not a bot" in last_err:
                    continue
                # 其他不可恢复错误
                self._log(f"[ERROR] {last_err}")
                break

        if success:
            self._log("[SUCCESS] 下载完成。")
        elif not self._is_cancelled:
            self._log(f"[ERROR] 下载失败。原因: {last_err}")
            if "Sign in to confirm you're not a bot" in last_err:
                 self._log("[TIP] 请确保您在浏览器中已登录 YouTube，或在系统设置中授予 OxFlow '磁盘全访问权限'。")

    def _download_direct(self, url, options):
        title = self._safe_filename(options.get("title", "file"))
        raw_tmpl = options.get("outtmpl", "%(title)s.%(ext)s")
        proxy = options.get("proxy", self.proxy)

        d_dir = os.path.dirname(raw_tmpl) or "."
        if "%" in d_dir:
            d_dir = os.path.expanduser("~/Downloads")
        os.makedirs(d_dir, exist_ok=True)
        dest = os.path.join(d_dir, title)

        proxies = {"http": proxy, "https": proxy} if proxy else None

        retry_count = 0
        max_retries = 3

        while retry_count < max_retries and not self._is_cancelled:
            try:
                self._log(
                    f"[START] Direct download: {title} (attempt {retry_count + 1}/{max_retries})"
                )

                # 如果文件已部分下载，支持断点续传
                resume_header = {}
                downloaded_size = 0
                if os.path.exists(dest):
                    downloaded_size = os.path.getsize(dest)
                    if downloaded_size > 0:
                        resume_header = {"Range": f"bytes={downloaded_size}-"}
                        self._log(f"[INFO] Resuming from {self.format_size(downloaded_size)}")

                with requests.get(
                    url,
                    stream=True,
                    timeout=60,
                    headers={**{"User-Agent": BROWSER_UA}, **resume_header},
                    allow_redirects=True,
                    proxies=proxies,
                ) as r:
                    if resume_header and r.status_code == 416:
                        self._log("[SUCCESS] Direct download already complete.")
                        break
                    r.raise_for_status()
                    resumed = bool(resume_header and r.status_code == 206)
                    if resume_header and not resumed:
                        self._log("[WARN] Server does not support resume; restarting file.")
                        downloaded_size = 0
                    total = self._direct_total_size(r, downloaded_size if resumed else 0)
                    downloaded = 0
                    start = time.monotonic()

                    # 如果是续传，添加已下载的大小
                    if resumed:
                        downloaded = downloaded_size

                    open_mode = "ab" if resumed else "wb"
                    with open(dest, open_mode) as f:
                        for chunk in r.iter_content(chunk_size=1024 * 256):  # 增加到 256KB
                            if self._is_cancelled:
                                break
                            if chunk:
                                f.write(chunk)
                                downloaded += len(chunk)
                                spd = max(downloaded - (downloaded_size if resumed else 0), 0) / (
                                    time.monotonic() - start + 0.1
                                )
                                if total > 0:
                                    p = (downloaded / total) * 100
                                    self._on_progress(
                                        {
                                            "_percent_str": f"{p:.1f}%",
                                            "_speed_str": self.format_size(spd) + "/s",
                                        }
                                    )
                                else:
                                    self._on_progress(
                                        {
                                            "_percent_str": "0%",
                                            "_speed_str": self.format_size(spd) + "/s",
                                        }
                                    )

                if not self._is_cancelled:
                    self._log("[SUCCESS] Direct download finished.")
                    break

            except requests.exceptions.ConnectionError as e:
                retry_count += 1
                if retry_count < max_retries:
                    wait_time = min(2**retry_count, 60)
                    self._log(f"[WARN] Connection error: {e}. Retrying in {wait_time}s...")
                    time.sleep(wait_time)
                else:
                    self._log(f"[ERROR] Connection failed after {max_retries} retries.")

            except requests.exceptions.Timeout as e:
                retry_count += 1
                if retry_count < max_retries:
                    wait_time = min(2**retry_count, 60)
                    self._log(f"[WARN] Download timeout. Retrying in {wait_time}s...")
                    time.sleep(wait_time)
                else:
                    self._log(f"[ERROR] Timeout after {max_retries} retries.")

            except Exception as e:
                self._log(
                    f"[ERROR] {e}"
                    if not self._is_cancelled
                    else "[CANCELLED] Direct download cancelled."
                )
                break

    @staticmethod
    def _direct_total_size(response, already_downloaded=0):
        content_range = response.headers.get("content-range", "")
        match = re.search(r"/(\d+)$", content_range)
        if match:
            return int(match.group(1))
        content_length = DownloadEngine._safe_int(response.headers.get("content-length", 0))
        return content_length + already_downloaded if already_downloaded else content_length

    @staticmethod
    def _is_retryable_error(error_msg):
        return any(marker.lower() in error_msg.lower() for marker in RETRYABLE_ERROR_MARKERS)

    def _ydl_hook(self, d):
        if self._is_cancelled:
            raise Exception("User cancelled")
        if d.get("status") == "downloading":
            self._on_progress(d)

    def cancel(self):
        with self._lock:
            self._is_cancelled = True

    def _on_progress(self, d):
        if self.progress_callback:
            self.progress_callback(d)

    def _log(self, msg):
        logger.info(msg)
        if self.log_callback:
            self.log_callback(msg)

    @staticmethod
    def format_size(bytes):
        for unit in ["B", "KB", "MB", "GB"]:
            if bytes < 1024:
                return f"{bytes:.1f}{unit}"
            bytes /= 1024
        return f"{bytes:.1f}TB"

    @staticmethod
    def format_eta(seconds):
        if not seconds:
            return "00:00"
        m, s = divmod(int(seconds), 60)
        h, m = divmod(m, 60)
        return f"{h:02d}:{m:02d}:{s:02d}" if h > 0 else f"{m:02d}:{s:02d}"
