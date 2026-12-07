"""抖音/TikTok 链接解析模块

兼容三代解析服务（自动检测）：
- cf（Cloudflare Workers 版，推荐）：GET {api_url}?url=<encoded>，返回 {code, msg, data}
  data 含 type(video/image/live)、title、author{name,id,avatar}、cover、url、images、live_photo 等。
- v5（Evil0ctal/Douyin_TikTok_Download_API）：POST {api_url}/api/v1/parse，
  Header X-API-Key，Body {"url": ...}，返回 {success, data, error, meta}
- v4（旧）：GET {api_url}?url=<encoded>&minimal=true

检测规则：api_url 含 workers.dev / /api/v1/ 或有 api_key → 对应版本；否则 v4。
"""

import json
import logging
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, Optional, Tuple

logger = logging.getLogger("WxPowerBot.douyin")

# 默认解析 API（Cloudflare Workers 版）
DEFAULT_API_URL = "https://wxbot-douyin.wangqiyong715.workers.dev/"

# 抖音/TikTok 链接正则（v.短链必须排在 douyin.com 泛匹配之前）
DOUYIN_PATTERNS = [
    r"https?://v\.douyin\.com/[A-Za-z0-9_\-]+/?",
    r"https?://vm\.tiktok\.com/[A-Za-z0-9_\-]+/?",
    r"https?://(?:www\.)?douyin\.com/video/\d+/?",
    r"https?://(?:www\.)?douyin\.com/\S+",
    r"https?://(?:www\.)?iesdouyin\.com/\S+",
    r"https?://(?:www\.)?tiktok\.com/@\w+/video/\d+/?",
    r"https?://(?:www\.)?tiktok\.com/\S+",
    # 无协议头的兜底
    r"v\.douyin\.com/[A-Za-z0-9_\-]+/?",
    r"(?:www\.)?douyin\.com/video/\d+/?",
    r"vm\.tiktok\.com/[A-Za-z0-9_\-]+/?",
]


def extract_douyin_url(text: str) -> Optional[str]:
    """从文本（含分享文案）中提取抖音/TikTok 链接。

    关键点：抖音分享文案里的短链形如 https://v.douyin.com/xxxx/，
    必须用完整 URL 匹配，避免被 douyin.com 泛匹配截断成 douyin.com/xxx。
    """
    if not text:
        return None
    # 优先从文本中抓取完整的 http(s) URL，再判断是否为抖音域名
    for raw in re.findall(r"https?://[^\s，。；、\"'<>《》]+", text, re.IGNORECASE):
        low = raw.lower()
        if any(h in low for h in ("douyin.com", "iesdouyin.com", "tiktok.com")):
            return raw.rstrip(".,;)】]}")
    # 兜底：无协议头的裸域名
    for pattern in DOUYIN_PATTERNS:
        m = re.search(pattern, text, re.IGNORECASE)
        if m:
            url = m.group(0)
            if not url.startswith("http"):
                url = "https://" + url
            return url.rstrip(".,;)】]}")
    return None


def _service_type(api_url: str, api_key: str = "") -> str:
    u = (api_url or "").lower()
    if "/api/v1/" in u or bool(api_key):
        return "v5"
    if "workers.dev" in u or "uco.cc.cd" in u:
        return "cf"
    # v4 服务已下线，其余自定义域名/未知地址一律按 CF Workers 接口处理
    return "cf"


def _v5_base(api_url: str) -> str:
    """从任意 v5 地址推导服务根地址"""
    u = (api_url or "").rstrip("/")
    if "/api/v1/" in u:
        return u.split("/api/v1/")[0]
    if u.endswith("/api/v1"):
        return u[:-len("/api/v1")]
    return u


def parse_video(share_url: str, api_url: str = DEFAULT_API_URL, cookie: str = "",
                api_key: str = "", wait: int = 25) -> Optional[Dict[str, Any]]:
    """调用抖音解析 API 解析视频，返回内部统一结构。

    失败时返回 {"_error": "原因"}，由 format_video_info 转成可读提示。
    """
    if not api_url:
        api_url = DEFAULT_API_URL
    stype = _service_type(api_url, api_key)
    if stype == "v5":
        return _parse_v5(share_url, api_url, api_key, wait)
    if stype == "cf":
        return _parse_cf(share_url, api_url)
    return _parse_v4(share_url, api_url, cookie)


# ---------------------------------------------------------------- CF Workers
def _parse_cf(share_url: str, api_url: str) -> Optional[Dict[str, Any]]:
    """Cloudflare Workers 版：GET ?url=<encoded>，返回 {code,msg,data}"""
    base = (api_url or "").rstrip("/")
    url = f"{base}/?url={urllib.parse.quote(share_url, safe='')}"
    headers = {"User-Agent": "WxPowerBot/1.0"}
    try:
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=35) as resp:
            body = json.loads(resp.read().decode("utf-8", errors="replace"))
        return _norm_cf(body)
    except urllib.error.HTTPError as e:
        raw = ""
        try:
            raw = e.read().decode("utf-8", errors="replace")
        except Exception:
            pass
        msg = raw[:160]
        try:
            j = json.loads(raw)
            if isinstance(j, dict) and j.get("msg"):
                msg = j["msg"]
        except Exception:
            pass
        logger.warning("抖音解析 HTTP(cf) %s: %s", e.code, msg)
        return {"_error": "解析服务 HTTP %s：%s" % (e.code, msg)}
    except Exception as e:
        logger.warning("抖音解析失败(cf): %s", e)
        return {"_error": "请求失败：%s" % e}


def _norm_cf(body: Any) -> Dict[str, Any]:
    """把 CF Workers 响应归一化为内部统一结构"""
    if not isinstance(body, dict):
        return {"_error": "解析服务返回格式异常"}
    code = body.get("code")
    if code != 200:
        return {"_error": "%s（code=%s）" % (body.get("msg") or "解析失败", code)}
    data = body.get("data")
    if not isinstance(data, dict) or not data:
        return {"_error": "解析服务未返回数据"}
    ctype = data.get("type") or "video"
    author = data.get("author") or {}
    if isinstance(author, dict):
        author_name = author.get("name") or author.get("nickname") or ""
    else:
        author_name = str(author)
    duration = data.get("duration") or ""
    if isinstance(duration, (int, float)) and duration > 0:
        duration = "%ss" % round(duration, 2)
    music = data.get("music") or {}
    music_title = music.get("title") if isinstance(music, dict) else ""
    return {
        "type": ctype,
        "title": data.get("title") or data.get("desc") or "",
        "desc": data.get("desc") or "",
        "author": author_name,
        "author_id": author.get("id", "") if isinstance(author, dict) else "",
        "duration": duration,
        "play_url": data.get("url") or "",
        "video_backup": data.get("video_backup") or [],
        "size": data.get("size") or 0,
        "video_id": data.get("video_id") or "",
        "images": data.get("images") or [],
        "live_photo": data.get("live_photo") or [],
        "cover": data.get("cover") or "",
        "quality": data.get("quality") or "",
        "size_label": data.get("size_label") or "",
        "music": music_title,
        "publish_time": data.get("publish_time") or "",
    }


# ---------------------------------------------------------------- v4 / v5
def _parse_v4(share_url: str, api_url: str, cookie: str) -> Optional[Dict[str, Any]]:
    """旧版 v4 GET 接口"""
    try:
        encoded_url = urllib.parse.quote(share_url, safe="")
        url = f"{api_url}?url={encoded_url}&minimal=true"
        headers = {"User-Agent": "WxPowerBot/1.0"}
        if cookie:
            headers["Cookie"] = cookie
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        if isinstance(data, dict) and "detail" in data:
            d = data["detail"]
            msg = d.get("message") if isinstance(d, dict) else str(d)
            logger.warning("抖音解析API错误(v4): %s", msg)
            return {"_error": "解析服务返回错误：%s" % (msg or "未知错误")}
        return data
    except urllib.error.HTTPError as e:
        body = ""
        try:
            body = e.read().decode("utf-8", errors="replace")
        except Exception:
            pass
        msg = body[:120]
        try:
            j = json.loads(body)
            d = j.get("detail") if isinstance(j, dict) else None
            if isinstance(d, dict) and d.get("message"):
                msg = d["message"]
        except Exception:
            pass
        logger.warning("抖音解析 HTTP(v4) %s: %s", e.code, msg)
        return {"_error": "解析服务 HTTP %s %s" % (e.code, msg)}
    except Exception as e:
        logger.warning("抖音解析失败(v4): %s", e)
        return {"_error": "请求失败：%s" % e}


def _parse_v5(share_url: str, api_url: str, api_key: str, wait: int) -> Optional[Dict[str, Any]]:
    """新版 v5 POST /api/v1/parse 接口（X-API-Key 认证）"""
    base = _v5_base(api_url)
    url = f"{base}/api/v1/parse?wait={wait}&lang=zh"
    headers = {"Content-Type": "application/json", "User-Agent": "WxPowerBot/1.0"}
    if api_key:
        headers["X-API-Key"] = api_key
    payload = json.dumps({"url": share_url}).encode("utf-8")
    try:
        req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=max(wait + 15, 40)) as resp:
            body = json.loads(resp.read().decode("utf-8", errors="replace"))
        return _norm_v5(body)
    except urllib.error.HTTPError as e:
        raw = ""
        try:
            raw = e.read().decode("utf-8", errors="replace")
        except Exception:
            pass
        try:
            body = json.loads(raw)
        except Exception:
            body = None
        err = (body or {}).get("error") if isinstance(body, dict) else None
        code = err.get("code") if isinstance(err, dict) else None
        msg = err.get("message") if isinstance(err, dict) else raw[:150]
        if code == "IDENTITY_POOL_EXHAUSTED":
            msg = "解析服务没有可用登录态，请先在服务后台导入抖音 Cookie"
        elif code == "FORBIDDEN_SCOPE":
            msg = "API Key 缺少 douyin:read 权限"
        elif code in ("UNAUTHORIZED", "INVALID_API_KEY"):
            msg = "API Key 无效"
        logger.warning("抖音解析 HTTP(v5) %s code=%s: %s", e.code, code, msg)
        return {"_error": "解析服务 HTTP %s：%s" % (e.code, msg)}
    except Exception as e:
        logger.warning("抖音解析失败(v5): %s", e)
        return {"_error": "请求失败：%s" % e}


def _norm_v5(body: Dict[str, Any]) -> Dict[str, Any]:
    """把 v5 响应归一化为内部统一结构"""
    if not isinstance(body, dict):
        return {"_error": "解析服务返回格式异常"}
    if body.get("success") is False or body.get("error"):
        err = body.get("error") or {}
        code = err.get("code") if isinstance(err, dict) else None
        msg = err.get("message") if isinstance(err, dict) else str(err)
        if code == "IDENTITY_POOL_EXHAUSTED":
            msg = "解析服务没有可用登录态，请先在服务后台导入抖音 Cookie"
        return {"_error": msg or "解析失败"}
    data = body.get("data") or {}
    if not isinstance(data, dict):
        return {"_error": "解析服务未返回数据"}
    media = data.get("media") if isinstance(data.get("media"), dict) else {}
    video = media.get("video") if isinstance(media.get("video"), dict) else {}
    covers = media.get("covers") if isinstance(media.get("covers"), list) else []
    author = data.get("author") if isinstance(data.get("author"), dict) else {}
    return {
        "type": "video",
        "title": data.get("title") or data.get("desc") or "",
        "author": author.get("nickname", "") or author.get("name", ""),
        "duration": data.get("duration") or data.get("duration_text") or "",
        "play_url": video.get("url", ""),
        "cover": covers[0] if covers else "",
        "web_url": data.get("web_url") or "",
    }


def test_service(api_url: str, api_key: str = "") -> Tuple[bool, str]:
    """连通性测试"""
    stype = _service_type(api_url, api_key)
    if stype == "v5":
        base = _v5_base(api_url)
        try:
            with urllib.request.urlopen(f"{base}/readyz", timeout=10) as resp:
                if resp.status == 200:
                    return True, "v5 服务正常（/readyz 通过）；解析需至少 1 个登录态 Cookie"
        except Exception as e:
            return False, "v5 服务不可达：%s" % e
    elif stype == "cf":
        base = (api_url or "").rstrip("/")
        probe = f"{base}/?url=https%3A%2F%2Fv.douyin.com%2F"
        headers = {"User-Agent": "WxPowerBot/1.0"}
        try:
            req = urllib.request.Request(probe, headers=headers)
            with urllib.request.urlopen(req, timeout=20) as resp:
                body = json.loads(resp.read().decode("utf-8", errors="replace"))
            if isinstance(body, dict) and "code" in body:
                return True, "Cloudflare Workers 解析服务正常（免 Cookie，域名 %s）" % base
            return True, "服务可达，但返回格式异常"
        except urllib.error.HTTPError as e:
            return True, "服务可达（HTTP %s）" % e.code
        except Exception as e:
            return False, "解析服务不可达：%s" % e
    else:
        try:
            with urllib.request.urlopen(api_url + "?url=https%3A%2F%2Fv.douyin.com%2F&minimal=true", timeout=10) as resp:
                return True, "解析服务可达"
        except urllib.error.HTTPError as e:
            return True, "服务可达（HTTP %s）" % e.code
        except Exception as e:
            return False, "解析服务不可达：%s" % e
    return False, "未知错误"


def format_video_info(data: Optional[Dict[str, Any]]) -> Optional[str]:
    """将解析结果格式化为可读文本（支持视频/图集/实况）"""
    if not data:
        return None
    if isinstance(data, dict) and data.get("_error"):
        return "❌ 抖音解析失败：%s" % data["_error"]
    info = data if isinstance(data, dict) else None
    if not info:
        return None

    ctype = info.get("type") or "video"
    title = info.get("title") or info.get("desc") or ""
    author = info.get("author") or info.get("nickname") or ""
    duration = info.get("duration") or info.get("duration_text") or ""
    play_url = info.get("play_url") or info.get("video_url") or ""
    cover = info.get("cover") or info.get("cover_url") or ""
    web_url = info.get("web_url") or ""
    images = info.get("images") or []
    live_photo = info.get("live_photo") or []

    label = {"video": "🎵 抖音视频", "image": "🖼 抖音图集", "live": "🎞 抖音实况"}.get(ctype, "🎵 抖音内容")
    lines = [label]
    if title:
        lines.append(f"📌 {title}")
    if author:
        lines.append(f"👤 {author}")
    if duration:
        lines.append(f"⏱ {duration}")
    if info.get("music"):
        lines.append(f"🎶 {info['music']}")
    if play_url:
        lines.append(f"📎 播放地址: {play_url}")
    elif web_url:
        lines.append(f"📎 视频页: {web_url}")
    if images:
        lines.append(f"🖼 图片({len(images)}张): {images[0]}")
        if len(images) > 1:
            lines[-1] += f" …等{len(images)}张"
    if live_photo:
        lines.append(f"🎞 实况({len(live_photo)}条): {live_photo[0].get('image','') if isinstance(live_photo[0], dict) else live_photo[0]}")
    if cover:
        lines.append(f"🖼 封面: {cover}")
    if info.get("publish_time"):
        lines.append(f"🕐 {info['publish_time']}")

    return "\n".join(lines) if len(lines) > 1 else None


def format_video_caption(data: Dict[str, Any]) -> Optional[str]:
    """视频已作为原生视频发出后的配文：只保留标题/作者/时长/音乐，不带任何链接。"""
    if not data or data.get("_error"):
        return None
    info = data if isinstance(data, dict) else None
    if not info:
        return None
    title = info.get("title") or info.get("desc") or ""
    author = info.get("author") or ""
    if isinstance(author, dict):
        author = author.get("name") or author.get("nickname") or ""
    duration = info.get("duration") or ""
    music = info.get("music") or ""
    if isinstance(music, dict):
        music = music.get("title") or ""
    if isinstance(duration, (int, float)) and duration > 0:
        duration = "%ss" % round(duration, 2)

    lines = []
    if title:
        lines.append("📹 📌 " + title)
    if author:
        lines.append("👤 " + str(author))
    if duration:
        lines.append("⏱ " + str(duration))
    if music:
        lines.append("🎶 " + str(music))
    return "\n".join(lines) if lines else None


# ---------------------------------------------------------------- 下载视频
# 下载整体硬超时（秒）：防止慢链把消息处理线程卡死
DOWNLOAD_TOTAL_TIMEOUT = 60
# 微信友好的体积上限：优先选此体积以下的档位，无需压缩、上传快
WECHAT_FRIENDLY_SIZE = 18 * 1024 * 1024


def _probe_size(url: str, headers: Dict[str, str]) -> int:
    """HEAD 探测直链体积，失败返回 0。"""
    try:
        req = urllib.request.Request(url, headers=headers, method="HEAD")
        with urllib.request.urlopen(req, timeout=6) as resp:
            n = int(resp.headers.get("Content-Length") or 0)
            return n
    except Exception:
        return 0


def download_video(data: Dict[str, Any], dest_dir: str = "/tmp",
                   max_bytes: int = 100 * 1024 * 1024) -> Tuple[Optional[str], str]:
    """把解析结果的视频直链下载到本地文件，返回 (文件路径, 错误信息)。

    - HEAD 探测各直链体积，优先下小体积档（微信友好、速度快），避开 87MB 原画。
    - 整体硬超时 DOWNLOAD_TOTAL_TIMEOUT：慢链直接放弃切下一条，避免卡死。
    - 大文件仍会走后续 compress_video_for_wechat 压缩。
    """
    if not isinstance(data, dict):
        return None, "解析结果为空"
    ctype = data.get("type") or "video"
    if ctype == "image":
        return None, "该作品是图文图集，不是视频"
    url = data.get("play_url") or ""
    candidates = [url] + list(data.get("video_backup") or [])
    # 去重且保序
    seen = set()
    candidates = [u for u in candidates if isinstance(u, str) and u.startswith("http")
                  and not (u in seen or seen.add(u))]
    if not candidates:
        return None, "没有可下载的视频直链"

    import os
    import time
    import uuid
    from concurrent.futures import ThreadPoolExecutor

    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/128.0.0.0 Safari/537.36",
        "Referer": "https://www.douyin.com/",
    }

    # 并发探测体积，按「微信友好优先 + 体积升序」排序
    sizes = {}
    with ThreadPoolExecutor(max_workers=4) as ex:
        futs = {ex.submit(_probe_size, u, headers): u for u in candidates[:6]}
        for fut, u in futs.items():
            try:
                sizes[u] = fut.result(timeout=8)
            except Exception:
                sizes[u] = 0

    def sort_key(u):
        s = sizes.get(u, 0)
        # 已知体积且 <=18MB 的优先（friendly=0），其余 friendly=1；各自按体积升序
        friendly = 0 if (0 < s <= WECHAT_FRIENDLY_SIZE) else 1
        return (friendly, s if s > 0 else max_bytes + 1)

    ordered = sorted(candidates[:6], key=sort_key)
    logger.info("下载候选排序: %s", [(urllib.parse.urlparse(u).netloc, sizes.get(u, 0)) for u in ordered])

    os.makedirs(dest_dir, exist_ok=True)
    last_err = ""
    for idx, u in enumerate(ordered):
        path = os.path.join(dest_dir, f"wxbot_dy_{uuid.uuid4().hex}.mp4")
        try:
            req = urllib.request.Request(u, headers=headers)
            downloaded = 0
            started = time.time()
            # 读超时 15s；整体硬超时 60s，防止慢链卡死消息线程
            with urllib.request.urlopen(req, timeout=15) as resp, open(path, "wb") as f:
                while True:
                    if time.time() - started > DOWNLOAD_TOTAL_TIMEOUT:
                        raise TimeoutError("整体下载超时（>%ds）" % DOWNLOAD_TOTAL_TIMEOUT)
                    chunk = resp.read(256 * 1024)
                    if not chunk:
                        break
                    downloaded += len(chunk)
                    if downloaded > max_bytes:
                        f.close()
                        os.remove(path)
                        return None, "视频文件过大（超过 %dMB）" % (max_bytes // 1024 // 1024)
                    f.write(chunk)
            if downloaded < 1024:
                os.remove(path)
                last_err = "下载内容为空"
                continue
            logger.info("抖音视频下载成功: %d bytes, source=%d, sec=%.1f",
                        downloaded, idx, time.time() - started)
            return path, ""
        except Exception as e:
            last_err = str(e)
            try:
                if os.path.exists(path):
                    os.remove(path)
            except Exception:
                pass
            logger.warning("抖音视频下载失败(source=%d): %s", idx, e)
    return None, last_err or "下载失败"


# ---------------------------------------------------------------- 视频压缩
# 微信网页版上传视频有大小上限（约 25MB），超过后 webwxsendvideomsg
# 返回非 JSON（Ret -1000, no BaseResponse），导致只能回退文字。
# 下载后若超过阈值，用 ffmpeg 降到安全体积，仍以原生视频消息发出。
WECHAT_VIDEO_LIMIT = 18 * 1024 * 1024   # 触发压缩阈值
WECHAT_VIDEO_TARGET = 14 * 1024 * 1024  # 压缩目标体积


def compress_video_for_wechat(path: str) -> Tuple[str, str]:
    """视频超过微信网页版上限时用 ffmpeg 压缩，返回 (可用路径, 错误信息)。

    - 文件本就够小：原样返回，err 为空。
    - 压缩成功：返回压缩后文件路径，删除原文件，err 为空。
    - 无法压缩：返回 (原路径, 错误原因)，由调用方决定回退策略。
    """
    import os
    import shutil
    import subprocess
    import uuid

    try:
        size = os.path.getsize(path)
    except OSError:
        return path, ""
    if size <= WECHAT_VIDEO_LIMIT:
        return path, ""

    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        return path, "视频过大(%dMB)且缺少 ffmpeg，无法压缩" % (size // 1024 // 1024)

    # 读取时长以计算目标码率
    try:
        dur = float(subprocess.check_output([
            ffprobe, "-v", "error", "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1", path,
        ], stderr=subprocess.DEVNULL, timeout=30).decode().strip())
    except Exception:
        dur = 0
    if dur <= 0:
        return path, "视频过大(%dMB)且无法读取时长，无法压缩" % (size // 1024 // 1024)

    # 目标总码率（bps），留 10% 余量后扣除音频 96k
    video_bitrate = max(200_000, int(WECHAT_VIDEO_TARGET * 8 / dur * 0.9) - 96_000)
    out = os.path.join(os.path.dirname(path), "wxbot_dy_c_%s.mp4" % uuid.uuid4().hex)
    cmd = [
        ffmpeg, "-y", "-i", path,
        "-vf", "scale='min(1280,iw)':-2",
        "-c:v", "libx264", "-preset", "veryfast", "-b:v", str(video_bitrate),
        "-maxrate", str(int(video_bitrate * 1.2)), "-bufsize", str(int(video_bitrate * 2)),
        "-c:a", "aac", "-b:a", "96k",
        "-pix_fmt", "yuv420p", "-movflags", "+faststart",
        out,
    ]
    try:
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL,
                       stderr=subprocess.PIPE, timeout=900)
        new_size = os.path.getsize(out)
        logger.info("视频压缩完成: %d -> %d bytes, bitrate=%d", size, new_size, video_bitrate)
        try:
            os.remove(path)
        except OSError:
            pass
        if new_size > WECHAT_VIDEO_LIMIT * 1.3:
            try:
                os.remove(out)
            except OSError:
                pass
            return path, "视频压缩后仍过大(%dMB)" % (new_size // 1024 // 1024)
        return out, ""
    except Exception as e:
        try:
            if os.path.exists(out):
                os.remove(out)
        except OSError:
            pass
        logger.warning("视频压缩失败: %s", e)
        return path, "视频压缩失败: %s" % e
