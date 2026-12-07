"""
WxPowerBot — CFTC 图床上传
"""
import http.cookiejar
import json
import logging
import os
import re
import time
import threading
import urllib.request
import uuid
from pathlib import Path

logger = logging.getLogger("WxPowerBot.cftc")


def _encode_multipart(fields: dict, files: list):
    """构造 multipart/form-data 请求体。files: [(field, filename, bytes)]"""
    boundary = "----WxPowerBot%s" % uuid.uuid4().hex
    out = bytearray()
    for k, v in (fields or {}).items():
        out += ("--%s\r\n" % boundary).encode()
        out += ('Content-Disposition: form-data; name="%s"\r\n\r\n' % k).encode()
        out += (str(v) + "\r\n").encode()
    for field, filename, payload in files:
        out += ("--%s\r\n" % boundary).encode()
        out += ('Content-Disposition: form-data; name="%s"; filename="%s"\r\n'
                % (field, filename)).encode()
        out += b"Content-Type: application/octet-stream\r\n\r\n"
        out += payload
        out += b"\r\n"
    out += ("--%s--\r\n" % boundary).encode()
    return bytes(out), "multipart/form-data; boundary=%s" % boundary


class CFTCUploader:
    """CFTC 图床/文件上传。"""

    def __init__(self, data_dir: Path, state_dir: Path):
        self.media_dir = data_dir / "cftc_media"
        self.cookie_file = state_dir / "cftc_cookie.json"
        self.state_file = state_dir / "cftc_state.json"
        self.media_dir.mkdir(parents=True, exist_ok=True)
        self._recent_media = {}

    def register_handlers(self, bot) -> None:
        """注册 itchat 媒体消息处理器。"""
        from itchat.content import PICTURE, VIDEO, ATTACHMENT
        bot_ref = bot
        # 复用 bot 已创建的 itchat 实例（1.5.x 实例式 API / 1.4.x 模块级 API 都兼容）
        itchat = getattr(bot, "_itchat", None)
        if itchat is None:
            import itchat as _m
            _factory = getattr(_m, "load_sync_itchat", None)
            itchat = _factory() if callable(_factory) else _m

        @itchat.msg_register(PICTURE, isGroupChat=True)
        def pic_handler(msg):
            self._cache_media(msg, bot_ref)

        @itchat.msg_register(VIDEO, isGroupChat=True)
        def video_handler(msg):
            self._cache_media(msg, bot_ref)

        @itchat.msg_register(ATTACHMENT, isGroupChat=True)
        def attach_handler(msg):
            self._cache_media(msg, bot_ref)

        logger.info("CFTC: media handlers registered")

    def _cache_media(self, msg, bot) -> None:
        group_id = getattr(msg, "fromUserName", None) or msg.get("FromUserName", "")
        if not group_id:
            return
        file_name = getattr(msg, "fileName", None) or msg.get("FileName", "unknown")
        new_msg_id = getattr(msg, "newMsgId", None) or msg.get("NewMsgId", 0)
        now = time.time()
        entry = {
            "path": self.media_dir / f"cftc_{new_msg_id}_{file_name}",
            "name": file_name,
            "time": now,
        }
        try:
            if hasattr(msg, "download"):
                msg.download(str(entry["path"]))
            else:
                msg["Text"](str(entry["path"]))
        except Exception as e:
            logger.warning("CFTC: download failed: %s", e)
            return
        cache = self._recent_media.setdefault(group_id, [])
        cache.append(entry)
        if len(cache) > 10:
            oldest = cache.pop(0)
            self._remove_file(oldest["path"])
        logger.info("CFTC: cached %s for %s", file_name, group_id[:16])

    def _remove_file(self, path) -> None:
        try:
            if path and hasattr(path, "exists") and path.exists():
                path.unlink()
        except Exception: pass

    def _clean_expired(self, group_id: str) -> None:
        cache = self._recent_media.get(group_id, [])
        now = time.time()
        fresh = [e for e in cache if now - e["time"] < 600]
        for e in cache:
            if now - e["time"] >= 600:
                self._remove_file(e["path"])
        self._recent_media[group_id] = fresh

    def find_latest(self, group_id: str) -> dict:
        self._clean_expired(group_id)
        cache = self._recent_media.get(group_id, [])
        return cache[-1] if cache else {}

    # 分片上传阈值：K-Vault 小文件直接 /upload，>=20MB 走分片
    CHUNK_THRESHOLD = 20 * 1024 * 1024
    CHUNK_SIZE = 5 * 1024 * 1024

    def _login(self, opener, cftc_url: str, username: str, password: str, ua: dict):
        """登录并返回 (是否成功, token, 是否 K-Vault)。

        优先试 K-Vault 的 /api/auth/login（cookie 鉴权），失败回退旧 CFTC 的 /login。
        """
        # 1) K-Vault: /api/auth/login
        try:
            req = urllib.request.Request(
                f"{cftc_url}/api/auth/login",
                data=json.dumps({"username": username, "password": password}).encode("utf-8"),
                headers={**ua, "Content-Type": "application/json"},
            )
            with opener.open(req, timeout=20) as resp:
                raw = resp.read().decode("utf-8", "replace")
            try:
                body = json.loads(raw or "{}")
            except Exception:
                body = {"_raw": raw}
            if self._login_ok(body):
                token = ""
                data = body.get("data") if isinstance(body.get("data"), dict) else body
                if isinstance(data, dict):
                    for key in ("token", "access_token", "ticket", "jwt"):
                        if data.get(key):
                            token = str(data[key]); break
                logger.info("CFTC: K-Vault 登录成功")
                return True, token, True
        except Exception as e:
            logger.debug("CFTC: /api/auth/login 不可用，回退 /login: %s", e)

        # 2) 旧 CFTC: /login
        try:
            req = urllib.request.Request(
                f"{cftc_url}/login",
                data=json.dumps({"username": username, "password": password}).encode("utf-8"),
                headers={**ua, "Content-Type": "application/json"},
            )
            with opener.open(req, timeout=20) as resp:
                raw = resp.read().decode("utf-8", "replace")
            try:
                body = json.loads(raw or "{}")
            except Exception:
                body = {"_raw": raw}
            if not self._login_ok(body):
                logger.warning("CFTC: 登录失败：%s", str(body)[:160])
                return False, "", False
            token = ""
            data = body.get("data") if isinstance(body.get("data"), dict) else body
            if isinstance(data, dict):
                for key in ("token", "access_token", "ticket", "jwt"):
                    if data.get(key):
                        token = str(data[key]); break
            return True, token, False
        except Exception as e:
            logger.warning("CFTC: 登录请求失败：%s", e)
            return False, "", False

    def _post_json(self, opener, url: str, payload: dict, ua: dict, timeout=30):
        req = urllib.request.Request(
            url, data=json.dumps(payload).encode("utf-8"),
            headers={**ua, "Content-Type": "application/json"}, method="POST")
        with opener.open(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", "replace") or "{}")

    def _upload_kvault(self, opener, cftc_url: str, file_path, file_name: str,
                       storage_type: str, payload: bytes, ua: dict) -> str:
        """K-Vault 上传：小文件直传 /upload，大文件走分片。返回直链。"""
        from pathlib import Path as _P
        size = len(payload)
        storage_mode = storage_type if storage_type in ("telegram", "r2") else "telegram"
        if size <= self.CHUNK_THRESHOLD:
            body_bytes, content_type = _encode_multipart(
                fields={"storageMode": storage_mode, "folderPath": "", "r2Bucket": ""},
                files=[("file", file_name or "upload.bin", payload)],
            )
            req = urllib.request.Request(
                f"{cftc_url}/upload", data=body_bytes,
                headers={**ua, "Content-Type": content_type}, method="POST")
            with opener.open(req, timeout=180) as resp:
                raw = resp.read().decode("utf-8", "replace")
            try:
                result = json.loads(raw or "{}")
            except Exception:
                result = {"_raw": raw}
        else:
            # 分片上传：init -> chunks -> complete
            init = self._post_json(opener, f"{cftc_url}/api/chunked-upload/init", {
                "fileName": file_name or "upload.bin",
                "fileSize": size,
                "fileType": "application/octet-stream",
                "totalChunks": (size - 1) // self.CHUNK_SIZE + 1,
                "storageMode": storage_mode,
                "folderPath": "",
                "r2Bucket": "",
            }, ua, timeout=60)
            upload_id = init.get("uploadId")
            if not upload_id:
                logger.warning("CFTC: 分片初始化失败：%s", str(init)[:200])
                return ""
            total = (size - 1) // self.CHUNK_SIZE + 1
            for i in range(total):
                chunk = payload[i * self.CHUNK_SIZE:(i + 1) * self.CHUNK_SIZE]
                body_bytes, content_type = _encode_multipart(fields={}, files=[])
                # 重新构造带 chunk 字段的 multipart
                boundary = "----WxPowerBot%s" % uuid.uuid4().hex
                cb = bytearray()
                for k, v in (("uploadId", upload_id), ("chunkIndex", str(i))):
                    cb += ("--%s\r\n" % boundary).encode()
                    cb += ('Content-Disposition: form-data; name="%s"\r\n\r\n' % k).encode()
                    cb += (str(v) + "\r\n").encode()
                cb += ("--%s\r\n" % boundary).encode()
                cb += ('Content-Disposition: form-data; name="chunk"; filename="chunk%d"\r\n' % i).encode()
                cb += b"Content-Type: application/octet-stream\r\n\r\n" + chunk + b"\r\n"
                cb += ("--%s--\r\n" % boundary).encode()
                req = urllib.request.Request(
                    f"{cftc_url}/api/chunked-upload/chunk", data=bytes(cb),
                    headers={**ua, "Content-Type": "multipart/form-data; boundary=%s" % boundary},
                    method="POST")
                with opener.open(req, timeout=180) as resp:
                    resp.read()
            result = self._post_json(opener, f"{cftc_url}/api/chunked-upload/complete",
                                     {"uploadId": upload_id}, ua, timeout=120)
        return self._extract_url(result, base_url=cftc_url)

    def upload_file(self, file_path, file_name, cftc_config: dict, storage_type="telegram") -> str:
        """登录图床（K-Vault 或旧 CFTC）并上传文件，返回直链。

        用 urllib + CookieJar 实现（镜像里没有 curl）。
        """
        cftc_url = (cftc_config.get("url") or "").strip().rstrip("/")
        username = cftc_config.get("username", "")
        password = cftc_config.get("password", "")
        if not cftc_url or not username or not password:
            logger.warning("CFTC: 配置不完整（url/username/password）")
            return ""

        jar = http.cookiejar.CookieJar()
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
        ua = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) WxPowerBot/1.0"}

        try:
            ok, token, is_kvault = self._login(opener, cftc_url, username, password, ua)
            if not ok:
                return ""

            with open(str(file_path), "rb") as f:
                payload = f.read()

            if is_kvault:
                url = self._upload_kvault(opener, cftc_url, file_path, file_name, storage_type, payload, ua)
            else:
                body_bytes, content_type = _encode_multipart(
                    fields={"category": "", "storage_type": storage_type},
                    files=[("file", file_name or "upload.bin", payload)],
                )
                headers = {**ua, "Content-Type": content_type}
                if token:
                    headers["Authorization"] = f"Bearer {token}"
                req = urllib.request.Request(
                    f"{cftc_url}/upload", data=body_bytes, headers=headers, method="POST")
                with opener.open(req, timeout=180) as resp:
                    raw = resp.read().decode("utf-8", "replace")
                try:
                    result = json.loads(raw or "{}")
                except Exception:
                    result = {"_raw": raw}
                url = self._extract_url(result, base_url=cftc_url)

            if url:
                logger.info("CFTC: 上传成功 %s", url[:100])
                return url
            logger.warning("CFTC: 上传失败：%s", str(result)[:200])
            return ""
        except Exception:
            logger.exception("CFTC: upload error")
            return ""

    @staticmethod
    def _login_ok(body) -> bool:
        if isinstance(body, dict) and "_raw" in body:
            raw = str(body.get("_raw", "")).strip().lower()
            return ("成功" in raw) or ("success" in raw) or raw in ("ok", "true")
        if not isinstance(body, dict):
            return False
        if body.get("success") is True:
            return True
        if body.get("status") in (1, "1", True):
            return True
        if body.get("code") in (0, "0", 200, "200"):
            return True
        # 有些版本只返回 token
        data = body.get("data") if isinstance(body.get("data"), dict) else body
        return bool(isinstance(data, dict) and (data.get("token") or data.get("access_token")))

    @staticmethod
    def _extract_url(body, base_url: str = "") -> str:
        """从各种响应格式中提取直链，相对路径按 base_url 补全。"""
        def normalize(v):
            if not isinstance(v, str) or not v:
                return ""
            if v.startswith("http://") or v.startswith("https://"):
                return v
            if v.startswith("/") and base_url:
                return base_url.rstrip("/") + v
            return ""

        # 顶层列表（K-Vault: [{src:"/file/xxx"}]）
        if isinstance(body, list) and body:
            first = body[0]
            if isinstance(first, dict):
                for key in ("src", "url", "link", "file_url", "download"):
                    u = normalize(first.get(key))
                    if u:
                        return u
            return ""
        if not isinstance(body, dict):
            return ""
        # 纯文本响应：直接正则找链接
        if "_raw" in body:
            m = re.search(r"https?://[^\s\"'<>]+", str(body.get("_raw", "")))
            return m.group(0) if m else ""
        data = body.get("data") if isinstance(body.get("data"), dict) else {}
        # links 对象（K-Vault API v1: {links:{share,download}}）
        for src in (body, data):
            links = src.get("links") if isinstance(src.get("links"), dict) else {}
            for key in ("download", "share", "url"):
                u = normalize(links.get(key))
                if u:
                    return u
            for key in ("url", "link", "src", "file_url", "download"):
                u = normalize(src.get(key))
                if u:
                    return u
        # data 列表
        if isinstance(body.get("data"), list) and body["data"]:
            first = body["data"][0]
            if isinstance(first, dict):
                for key in ("src", "url", "link", "download"):
                    u = normalize(first.get(key))
                    if u:
                        return u
        return ""