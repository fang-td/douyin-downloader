import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional


def get_app_base_dir() -> Path:
    """获取程序运行主目录（兼容源码运行与 PyInstaller 打包后的 exe 目录）"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def _bootstrap_runtime_packages():
    """自动兼容便携版 Python 运行环境（无需硬编码私人目录路径）"""
    if getattr(sys, "frozen", False):
        return

    env_sp = os.environ.get("DY_SITE_PACKAGES")
    if env_sp and os.path.isdir(env_sp) and env_sp not in sys.path:
        sys.path.insert(0, env_sp)
        return

    # 若当前解释器已安装 PySide6 则直接使用
    try:
        import PySide6  # noqa: F401
        return
    except ImportError:
        pass

    # 自动探测同级便携运行时目录（如 */_runtime/py3*/Lib/site-packages）
    here = get_app_base_dir()
    for base in (here, here.parent, here.parent.parent):
        for candidate in base.glob("*/_runtime/py*/Lib/site-packages"):
            c_str = str(candidate)
            if candidate.is_dir() and c_str not in sys.path:
                sys.path.insert(0, c_str)
                return


def detect_default_ffmpeg() -> Path:
    """按优先级探测 FFmpeg：环境变量 -> exe/项目目录及 _internal/bin -> 系统 PATH -> 同级 vendor 目录"""
    env_ff = os.environ.get("FFMPEG_PATH") or os.environ.get("DY_FFMPEG")
    if env_ff and Path(env_ff).is_file():
        return Path(env_ff)

    exe_name = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"
    here = get_app_base_dir()
    meipass = Path(getattr(sys, "_MEIPASS", here))
    search_paths = [
        here / exe_name,
        here / "bin" / exe_name,
        here / "ffmpeg" / exe_name,
        meipass / exe_name,
        meipass / "bin" / exe_name,
    ]
    for local_rel in search_paths:
        if local_rel.is_file():
            return local_rel

    sys_ff = shutil.which("ffmpeg")
    if sys_ff:
        return Path(sys_ff)

    for base in (here.parent, here.parent.parent):
        for vendor_ff in base.glob(f"*/vendor/bin/**/{exe_name}"):
            if vendor_ff.is_file():
                return vendor_ff

    return Path(exe_name)


_bootstrap_runtime_packages()

import requests
from PySide6.QtCore import QObject, QTimer, QUrl, Signal
from PySide6.QtWebEngineCore import (
    QWebEnginePage,
    QWebEngineProfile,
    QWebEngineScript,
)

DEFAULT_FFMPEG_EXE = detect_default_ffmpeg()

MOBILE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_2 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 "
    "Mobile/15E148 Safari/604.1"
)

DESKTOP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36"
)


@dataclass
class VideoQualityOption:
    label: str
    url: str
    backup_urls: list[str] = field(default_factory=list)
    width: int = 0
    height: int = 0
    bit_rate: int = 0
    data_size: int = 0
    is_h265: bool = False
    is_dash_video_only: bool = False


@dataclass
class DouyinMediaInfo:
    aweme_id: str
    title: str
    author: str
    duration_ms: int = 0
    cover_url: str = ""
    source_url: str = ""
    qualities: list[VideoQualityOption] = field(default_factory=list)
    dash_audio_urls: list[str] = field(default_factory=list)
    music_urls: list[str] = field(default_factory=list)
    music_title: str = ""
    is_image_post: bool = False
    image_urls: list[str] = field(default_factory=list)

    @property
    def duration_str(self) -> str:
        total_sec = max(0, int(round(self.duration_ms / 1000)))
        mins, secs = divmod(total_sec, 60)
        hrs, mins = divmod(mins, 60)
        if hrs > 0:
            return f"{hrs:02d}:{mins:02d}:{secs:02d}"
        return f"{mins:02d}:{secs:02d}"

    @property
    def safe_stem(self) -> str:
        raw = (self.title or "").strip()
        if not raw:
            raw = f"douyin_{self.aweme_id}"
        # 清理换行与非法文件名字符
        cleaned = re.sub(r"[\r\n\t]+", " ", raw)
        cleaned = re.sub(r'[\\/:*?"<>|]', "_", cleaned).strip(" .")
        if len(cleaned) > 65:
            cleaned = cleaned[:65].rstrip(" ._")
        return cleaned or f"douyin_{self.aweme_id}"


def extract_urls_from_text(text: str) -> list[str]:
    """从粘贴文本（支持多条分享口令、短链或直链）中提取所有抖音链接或 19 位作品 ID"""
    if not text:
        return []

    results: list[str] = []
    seen: set[str] = set()

    # 匹配 http/https URL
    url_pattern = re.compile(r"https?://[A-Za-z0-9._~:/?#\[\]@!$&'()*+,;=%-]+")
    for m in url_pattern.finditer(text):
        u = m.group(0).rstrip(".,;!?，。；！？)）】>\"'")
        if any(domain in u.lower() for domain in ("douyin.com", "iesdouyin.com")):
            if u not in seen:
                seen.add(u)
                results.append(u)

    # 如果没匹配到 URL，尝试匹配纯 19 位数字作品 ID
    if not results:
        for m in re.finditer(r"\b(\d{18,20})\b", text):
            vid = m.group(1)
            full_url = f"https://www.douyin.com/video/{vid}"
            if full_url not in seen:
                seen.add(full_url)
                results.append(full_url)

    return results


def resolve_aweme_id(url_or_id: str, timeout: int = 12) -> tuple[str, str]:
    """将短链或长链解析为 (aweme_id, 规范化桌面页链接)"""
    raw = url_or_id.strip()
    if re.fullmatch(r"\d{18,20}", raw):
        return raw, f"https://www.douyin.com/video/{raw}"

    def _find_id(target: str) -> Optional[str]:
        patterns = [
            r"/(?:video|note|slides)/(\d{15,22})",
            r"[?&]modal_id=(\d{15,22})",
            r"[?&]aweme_id=(\d{15,22})",
            r"[?&]item_ids=(\d{15,22})",
        ]
        for pat in patterns:
            m = re.search(pat, target)
            if m:
                return m.group(1)
        return None

    direct_id = _find_id(raw)
    if direct_id:
        return direct_id, f"https://www.douyin.com/video/{direct_id}"

    # 短链跟随 302 跳转提取真实链接
    headers = {"User-Agent": MOBILE_UA}
    resp = requests.get(raw, headers=headers, allow_redirects=True, timeout=timeout)
    final_url = resp.url
    resolved_id = _find_id(final_url)
    if not resolved_id:
        # 尝试从响应文本里兜底匹配
        resolved_id = _find_id(resp.text)
    if not resolved_id:
        raise ValueError(f"无法从链接中识别抖音作品 ID：{final_url}")

    return resolved_id, f"https://www.douyin.com/video/{resolved_id}"


def parse_aweme_detail_dict(detail: dict, source_url: str = "") -> DouyinMediaInfo:
    """将抖音官方 aweme_detail JSON 解析为结构化的 DouyinMediaInfo"""
    aweme_id = str(detail.get("aweme_id") or "")
    desc = str(detail.get("desc") or "").strip()
    author_info = detail.get("author") or {}
    author = str(author_info.get("nickname") or "未知作者").strip()

    video = detail.get("video") or {}
    duration_ms = int(video.get("duration") or 0)

    cover_urls = (
        (video.get("origin_cover") or {}).get("url_list")
        or (video.get("cover") or {}).get("url_list")
        or []
    )
    cover_url = cover_urls[0] if cover_urls else ""

    # 提取原声/背景音乐链接
    music = detail.get("music") or {}
    music_title = str(music.get("title") or "").strip()
    music_urls = [
        u for u in ((music.get("play_url") or {}).get("url_list") or []) if u
    ]

    # 提取独立音轨 (DASH audio)
    dash_audio_urls: list[str] = []
    for audio_item in video.get("bit_rate_audio") or []:
        meta = audio_item.get("audio_meta") or {}
        ulist = meta.get("url_list") or {}
        if isinstance(ulist, dict):
            for k in ("main_url", "backup_url", "fallback_url"):
                u = ulist.get(k)
                if u and u not in dash_audio_urls:
                    dash_audio_urls.append(u)

    # 检查是否为图文作品
    images = detail.get("images") or []
    image_urls: list[str] = []
    for img in images:
        if isinstance(img, dict):
            ulist = img.get("url_list") or []
            if ulist:
                image_urls.append(ulist[0])
    is_image_post = bool(image_urls) and not bool(video.get("bit_rate"))

    # 整理视频清晰度档位
    qualities: list[VideoQualityOption] = []
    seen_sigs: set[tuple] = set()

    for br in video.get("bit_rate") or []:
        play_addr = br.get("play_addr") or {}
        urls = [u for u in (play_addr.get("url_list") or []) if u]
        if not urls:
            continue

        primary_url = urls[0]
        is_dash = ("/media-video-" in primary_url)
        is_h265 = bool(br.get("is_h265") or br.get("is_bytevc1"))
        w = int(play_addr.get("width") or video.get("width") or 0)
        h = int(play_addr.get("height") or video.get("height") or 0)
        bitrate = int(br.get("bit_rate") or 0)
        size = int(play_addr.get("data_size") or 0)
        gear = str(br.get("gear_name") or "")

        short_side = min(w, h) if (w and h) else max(w, h)
        if short_side >= 2100:
            res_tag = "4K"
        elif short_side >= 1400:
            res_tag = "2K"
        elif short_side >= 1000:
            res_tag = "1080P"
        elif short_side >= 700:
            res_tag = "720P"
        else:
            res_tag = f"{short_side}P" if short_side else (gear or "默认")

        codec_tag = "H.265" if is_h265 else "H.264"
        size_tag = f"{size / 1048576:.1f} MB" if size > 0 else ""
        mode_tag = "音画分离流" if is_dash else "完整直链"

        sig = (res_tag, codec_tag, is_dash, round(size / (1024 * 512)))
        if sig in seen_sigs:
            continue
        seen_sigs.add(sig)

        parts = [res_tag, codec_tag]
        if w and h:
            parts.append(f"{w}x{h}")
        if size_tag:
            parts.append(size_tag)
        if is_dash:
            parts.append(mode_tag)
        label = " | ".join(parts)

        qualities.append(
            VideoQualityOption(
                label=label,
                url=primary_url,
                backup_urls=urls[1:],
                width=w,
                height=h,
                bit_rate=bitrate,
                data_size=size,
                is_h265=is_h265,
                is_dash_video_only=is_dash,
            )
        )

    # 排序优先级：优先完整直链（非 DASH），再优先 H.264 兼容性，再按清晰度与码率从高到低排序
    def _sort_key(q: VideoQualityOption):
        short_dim = min(q.width, q.height) if (q.width and q.height) else 0
        # 让非 DASH 的高分辨率 H.264 排在最前（默认最佳兼容 1080P）
        is_muxed = 1 if not q.is_dash_video_only else 0
        is_h264 = 1 if not q.is_h265 else 0
        return (is_muxed, short_dim >= 1000 and is_h264, short_dim, is_h264, q.bit_rate)

    qualities.sort(key=_sort_key, reverse=True)

    # 兜底：若 bit_rate 为空，使用 play_addr_h264 或 play_addr
    if not qualities:
        fallback_urls = (
            (video.get("play_addr_h264") or {}).get("url_list")
            or (video.get("play_addr") or {}).get("url_list")
            or []
        )
        fallback_urls = [u.replace("/playwm/", "/play/") for u in fallback_urls if u]
        if fallback_urls:
            w = int(video.get("width") or 0)
            h = int(video.get("height") or 0)
            qualities.append(
                VideoQualityOption(
                    label=f"默认无水印 | {w}x{h}" if (w and h) else "默认无水印",
                    url=fallback_urls[0],
                    backup_urls=fallback_urls[1:],
                    width=w,
                    height=h,
                )
            )

    return DouyinMediaInfo(
        aweme_id=aweme_id,
        title=desc,
        author=author,
        duration_ms=duration_ms,
        cover_url=cover_url,
        source_url=source_url,
        qualities=qualities,
        dash_audio_urls=dash_audio_urls,
        music_urls=music_urls,
        music_title=music_title,
        is_image_post=is_image_post,
        image_urls=image_urls,
    )


_HOOK_JS = """
(function() {
    if (window.__dy_hook_installed__) return;
    window.__dy_hook_installed__ = true;

    function emitDetail(rawText) {
        try {
            const data = JSON.parse(rawText);
            if (data && data.aweme_detail && data.aweme_detail.aweme_id) {
                console.log('__DY_AWEME_DETAIL__:' + JSON.stringify(data.aweme_detail));
            }
        } catch (err) {}
    }

    const origOpen = XMLHttpRequest.prototype.open;
    XMLHttpRequest.prototype.open = function(method, url, ...rest) {
        this.__dy_url = typeof url === 'string' ? url : String(url || '');
        return origOpen.call(this, method, url, ...rest);
    };

    const origSend = XMLHttpRequest.prototype.send;
    XMLHttpRequest.prototype.send = function(...args) {
        this.addEventListener('load', function() {
            const u = this.__dy_url || '';
            if (u.includes('aweme/v1/web/aweme/detail') || u.includes('aweme/iteminfo')) {
                emitDetail(this.responseText || '');
            }
        });
        return origSend.apply(this, args);
    };

    const origFetch = window.fetch;
    window.fetch = async function(...args) {
        const res = await origFetch.apply(this, args);
        const u = typeof args[0] === 'string' ? args[0] : ((args[0] && args[0].url) || '');
        if (u.includes('aweme/v1/web/aweme/detail') || u.includes('aweme/iteminfo')) {
            res.clone().text().then(emitDetail).catch(() => {});
        }
        return res;
    };
})();
"""


class _CaptureWebPage(QWebEnginePage):
    detail_captured = Signal(str)

    def javaScriptConsoleMessage(self, level, message, lineNumber, sourceID):
        prefix = "__DY_AWEME_DETAIL__:"
        if isinstance(message, str) and message.startswith(prefix):
            self.detail_captured.emit(message[len(prefix):])


class DouyinWebParser(QObject):
    """基于 QtWebEngine 内核的免 Cookie 无水印解析器（必须在主 UI 线程实例化）"""

    parsed_ok = Signal(str, object)   # (request_url, DouyinMediaInfo)
    parsed_err = Signal(str, str)     # (request_url, error_msg)
    log_msg = Signal(str)

    def __init__(self, parent: Optional[QObject] = None, timeout_ms: int = 22000):
        super().__init__(parent)
        self.timeout_ms = timeout_ms
        self._profile = QWebEngineProfile("dy_parser_profile", self)
        # 静音后台页面播放声音
        script = QWebEngineScript()
        script.setName("dy_xhr_hook")
        script.setInjectionPoint(QWebEngineScript.DocumentCreation)
        script.setWorldId(QWebEngineScript.MainWorld)
        script.setSourceCode(_HOOK_JS)
        self._profile.scripts().insert(script)

        self._page = _CaptureWebPage(self._profile, self)
        self._page.setAudioMuted(True)
        self._page.detail_captured.connect(self._on_detail_json)
        self._page.loadFinished.connect(self._on_load_finished)

        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._on_timeout)

        self._queue: list[tuple[str, str, str]] = []  # (orig_url, aweme_id, desktop_url)
        self._current: Optional[tuple[str, str, str]] = None

    @property
    def user_agent(self) -> str:
        return self._profile.httpUserAgent() or DESKTOP_UA

    def enqueue(self, orig_url: str, aweme_id: str, desktop_url: str):
        self._queue.append((orig_url, aweme_id, desktop_url))
        if self._current is None:
            self._process_next()

    def clear_queue(self):
        self._queue.clear()
        if self._current is not None:
            self._timer.stop()
            self._page.triggerAction(QWebEnginePage.Stop)
            self._current = None

    def _process_next(self):
        if not self._queue:
            self._current = None
            return
        self._current = self._queue.pop(0)
        orig_url, aweme_id, desktop_url = self._current
        self.log_msg.emit(f"[解析中] 正在加载作品 {aweme_id} 详情数据...")
        self._timer.start(self.timeout_ms)
        self._page.load(QUrl(desktop_url))

    def _on_detail_json(self, payload: str):
        if self._current is None:
            return
        orig_url, expected_id, desktop_url = self._current
        try:
            detail = json.loads(payload)
            got_id = str(detail.get("aweme_id") or "")
            if expected_id and got_id and got_id != expected_id:
                return
            info = parse_aweme_detail_dict(detail, source_url=orig_url or desktop_url)
            self._timer.stop()
            self._current = None
            self._page.load(QUrl("about:blank"))
            self.parsed_ok.emit(orig_url, info)
        except Exception as exc:
            self._timer.stop()
            self._current = None
            self._page.load(QUrl("about:blank"))
            self.parsed_err.emit(orig_url, f"解析作品 JSON 失败: {exc}")
        finally:
            QTimer.singleShot(150, self._process_next)

    def _on_load_finished(self, ok: bool):
        if self._current is None:
            return
        # 页面加载完后作为兜底，检查 DOM 中是否有 RENDER_DATA 或直接暴露的 <video> 标签
        QTimer.singleShot(2500, self._try_dom_fallback)

    def _try_dom_fallback(self):
        if self._current is None:
            return
        js = """
        (() => {
            const rd = document.getElementById('RENDER_DATA');
            let renderText = rd ? rd.textContent : '';
            const v = document.querySelector('video');
            const srcs = Array.from(document.querySelectorAll('video, video source'))
                .map(e => e.src || e.currentSrc)
                .filter(u => u && u.startsWith('http'));
            return JSON.stringify({
                title: document.title || '',
                srcs: srcs,
                hasVerify: document.body ? document.body.innerText.includes('验证码') : false,
                renderLen: renderText.length
            });
        })()
        """
        self._page.runJavaScript(js, self._handle_dom_fallback_result)

    def _handle_dom_fallback_result(self, res_str):
        if self._current is None or not res_str:
            return
        try:
            data = json.loads(res_str)
        except Exception:
            return
        srcs = data.get("srcs") or []
        # 如果已经超过一半等待时间且 XHR 仍未捕获但 <video> 已经有流地址，则用直链兜底
        if srcs and self._timer.remainingTime() < (self.timeout_ms // 2):
            orig_url, aweme_id, desktop_url = self._current
            clean_title = re.sub(r"\s*-\s*抖音\s*$", "", data.get("title") or "").strip()
            cdn_urls = [u for u in srcs if "douyinvod.com" in u] or srcs
            info = DouyinMediaInfo(
                aweme_id=aweme_id,
                title=clean_title or f"douyin_{aweme_id}",
                author="抖音创作者",
                source_url=orig_url or desktop_url,
                qualities=[
                    VideoQualityOption(
                        label="页面直链无水印 (MP4)",
                        url=cdn_urls[0],
                        backup_urls=cdn_urls[1:],
                    )
                ],
            )
            self._timer.stop()
            self._current = None
            self._page.load(QUrl("about:blank"))
            self.parsed_ok.emit(orig_url, info)
            QTimer.singleShot(150, self._process_next)

    def _on_timeout(self):
        if self._current is None:
            return
        orig_url, aweme_id, _ = self._current
        self._current = None
        self._page.load(QUrl("about:blank"))
        self.parsed_err.emit(orig_url, f"解析作品 {aweme_id} 超时，请检查网络或链接是否有效")
        QTimer.singleShot(150, self._process_next)


def download_stream_with_fallback(
    urls: list[str],
    dest_path: Path,
    user_agent: str = DESKTOP_UA,
    progress_cb: Optional[Callable[[int, int], None]] = None,
    is_cancelled: Optional[Callable[[], bool]] = None,
) -> Path:
    """支持多备用 CDN 节点自动切换的流式下载器"""
    valid_urls = [u for u in urls if u]
    if not valid_urls:
        raise ValueError("没有可用的下载直链")

    dest_path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = dest_path.with_suffix(dest_path.suffix + ".part")

    headers = {
        "User-Agent": user_agent,
        "Referer": "https://www.douyin.com/",
        "Accept": "*/*",
    }

    last_err: Optional[Exception] = None
    for idx, url in enumerate(valid_urls):
        try:
            with requests.get(url, headers=headers, stream=True, timeout=(12, 45)) as resp:
                resp.raise_for_status()
                total = int(resp.headers.get("Content-Length") or 0)
                downloaded = 0
                with open(temp_path, "wb") as f:
                    for chunk in resp.iter_content(chunk_size=131072):
                        if is_cancelled and is_cancelled():
                            raise InterruptedError("用户已取消下载")
                        if not chunk:
                            continue
                        f.write(chunk)
                        downloaded += len(chunk)
                        if progress_cb:
                            progress_cb(downloaded, total)
            if dest_path.exists():
                dest_path.unlink()
            temp_path.replace(dest_path)
            return dest_path
        except InterruptedError:
            if temp_path.exists():
                temp_path.unlink(missing_ok=True)
            raise
        except Exception as exc:
            last_err = exc
            if temp_path.exists():
                temp_path.unlink(missing_ok=True)
            continue

    raise RuntimeError(f"所有下载节点均失败，最后错误: {last_err}")


def mux_video_and_audio(
    ffmpeg_exe: Path,
    video_path: Path,
    audio_path: Path,
    out_mp4_path: Path,
) -> Path:
    """将 DASH 纯视频流与独立音频流无损合并为标准 MP4"""
    if not ffmpeg_exe.is_file():
        raise FileNotFoundError(f"未找到 FFmpeg 可执行文件: {ffmpeg_exe}")

    out_mp4_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        str(ffmpeg_exe),
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(video_path),
        "-i",
        str(audio_path),
        "-c:v",
        "copy",
        "-c:a",
        "aac",
        "-movflags",
        "+faststart",
        str(out_mp4_path),
    ]
    proc = subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"FFmpeg 音画合并失败:\n{proc.stdout.strip()}")
    return out_mp4_path


def convert_to_audio_file(
    ffmpeg_exe: Path,
    input_media_path: Path,
    output_audio_path: Path,
    audio_format: str = "mp3",
) -> Path:
    """使用 FFmpeg 从视频或音频流提取/转码为指定音频格式 (mp3 / m4a / wav / flac)"""
    if not ffmpeg_exe.is_file():
        raise FileNotFoundError(f"未找到 FFmpeg 可执行文件: {ffmpeg_exe}")

    fmt = audio_format.lower().lstrip(".")
    output_audio_path = output_audio_path.with_suffix(f".{fmt}")
    output_audio_path.parent.mkdir(parents=True, exist_ok=True)

    codec_args: list[str]
    if fmt == "mp3":
        codec_args = ["-vn", "-c:a", "libmp3lame", "-b:a", "320k"]
    elif fmt == "m4a":
        codec_args = ["-vn", "-c:a", "aac", "-b:a", "256k"]
    elif fmt == "wav":
        codec_args = ["-vn", "-c:a", "pcm_s16le", "-ar", "44100", "-ac", "2"]
    elif fmt == "flac":
        codec_args = ["-vn", "-c:a", "flac"]
    else:
        codec_args = ["-vn", "-c:a", "libmp3lame", "-q:a", "0"]

    cmd = [
        str(ffmpeg_exe),
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(input_media_path),
        *codec_args,
        str(output_audio_path),
    ]
    proc = subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"FFmpeg 音频转换失败:\n{proc.stdout.strip()}")
    return output_audio_path


def unique_output_path(directory: Path, stem: str, ext: str, overwrite: bool = False) -> Path:
    """生成不冲突的输出路径（除非开启覆盖）"""
    ext = ext if ext.startswith(".") else f".{ext}"
    candidate = directory / f"{stem}{ext}"
    if overwrite or not candidate.exists():
        return candidate
    idx = 1
    while True:
        candidate = directory / f"{stem}_{idx}{ext}"
        if not candidate.exists():
            return candidate
        idx += 1
