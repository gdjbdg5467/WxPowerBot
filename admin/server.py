"""WxPowerBot 管理后台 — FastAPI 服务器"""

import json
import logging
import os
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlencode as _urlencode
from typing import Any, Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from admin.auth import (
    DEFAULT_USERNAME,
    change_password,
    create_token,
    verify_password,
    verify_token,
)

logger = logging.getLogger("WxPowerBot.admin")

# ── 中间件：JWT 认证 ──────────────────────────────────────────

PUBLIC_PATHS = {"/api/admin/login", "/api/admin/health"}


def _itchat_inst(bot: Any):
    """bot._itchat 可能是 itchat 实例（1.5.x）或模块（1.4.x），统一取到可用对象。"""
    it = getattr(bot, "_itchat", None)
    if it is None:
        return None
    return getattr(it, "instance", None) or it


def _wechat_state(bot: Any) -> dict:
    """统一的微信登录态读取（兼容两种 itchat 形态与 loginInfo 结构差异）。"""
    if not bot:
        return {"logged_in": False}
    inst = _itchat_inst(bot)
    if not inst:
        return {"logged_in": False, "qr_status": getattr(bot, "_qr_status", "waiting")}
    alive = bool(getattr(inst, "alive", False))
    login_info = getattr(inst, "loginInfo", {}) or {}
    if not isinstance(login_info, dict):
        login_info = {}
    user = login_info.get("User") or {}
    if not isinstance(user, dict):
        user = {}
    nickname = login_info.get("NickName") or user.get("NickName") or getattr(bot, "_login_name", "")
    user_name = user.get("UserName") or getattr(bot, "_my_user_name", "")
    if alive:
        return {
            "logged_in": True,
            "nickname": nickname,
            "user_name": user_name,
            "login_time": int(getattr(bot, "_login_ts", 0) or 0),
        }
    return {"logged_in": False, "qr_status": getattr(bot, "_qr_status", "waiting")}


def _get_token(request: Request) -> Optional[str]:
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        return auth[7:]
    return None


async def auth_middleware(request: Request, call_next):
    """JWT 认证中间件，公开路径和静态文件跳过。"""
    path = request.url.path

    # 静态文件放行
    if path.startswith("/admin/static/") or path == "/admin" or path.startswith("/admin/index"):
        return await call_next(request)

    # API 公开路径放行
    if path in PUBLIC_PATHS:
        return await call_next(request)

    # 登录背景是登录页要用的公开数据（仅 GET）
    if path == "/api/admin/settings" and request.method == "GET":
        return await call_next(request)

    # 需要认证的 API
    if path.startswith("/api/admin/") and path != "/api/admin/health":
        token = _get_token(request)
        if not token or not verify_token(token):
            return JSONResponse(status_code=401, content={"detail": "未授权，请登录"})

    return await call_next(request)


# ── 创建 App ──────────────────────────────────────────────────


def create_app(bot: Any = None) -> FastAPI:
    """创建 FastAPI 应用，可接受 WxPowerBot 实例。"""
    app = FastAPI(title="WxPowerBot Admin", version="1.0.0")

    # CORS
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.middleware("http")(auth_middleware)

    # 注入 bot 实例到 app.state
    app.state.bot = bot

    # 静态文件服务 + SPA 回退
    static_dir = Path(__file__).resolve().parent / "static"
    if static_dir.exists() and (static_dir / "index.html").exists():
        from fastapi.responses import FileResponse, HTMLResponse
        index_html_content = (static_dir / "index.html").read_text(encoding="utf-8")

        @app.get("/admin/static/{file_path:path}", include_in_schema=False)
        async def admin_static(file_path: str):
            fp = static_dir / file_path
            if fp.exists() and fp.is_file():
                return FileResponse(str(fp))
            return HTMLResponse(index_html_content, status_code=404)

        @app.get("/", include_in_schema=False)
        async def root_redirect():
            from fastapi.responses import RedirectResponse
            return RedirectResponse(url="/admin")

        @app.get("/admin", include_in_schema=False)
        @app.get("/admin/", include_in_schema=False)
        async def admin_index():
            return HTMLResponse(index_html_content)

        @app.api_route("/admin/{path:path}", methods=["GET"], include_in_schema=False)
        async def admin_spa(path: str):
            fp = static_dir / path
            if fp.exists() and fp.is_file() and not path.endswith("/"):
                return FileResponse(str(fp))
            return HTMLResponse(index_html_content)

    def _data_dir() -> Path:
        if bot:
            return bot.data_dir
        return Path(os.environ.get("WXPOWERBOT_DATA_DIR", "/data"))

    def _cfg_get(key: str, default: Any = "") -> Any:
        """读 bot.config（来自 data/state/config.json）。"""
        if not bot:
            return default
        try:
            v = bot.get(key, default)
        except Exception:
            return default
        return default if v is None else v

    def _cfg_update(updates: dict) -> dict:
        """写 data/state/config.json 并同步内存中的 bot.config。"""
        path = _data_dir() / "state" / "config.json"
        cfg: dict = {}
        if path.exists():
            try:
                cfg = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                cfg = {}
        for k, v in updates.items():
            if v is not None:
                cfg[k] = v
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        if bot is not None and isinstance(getattr(bot, "config", None), dict):
            bot.config.update(cfg)
        return cfg

    def _tracker():
        """模块推送器：bot.py 里实际属性名是 lsposed。"""
        return getattr(bot, "lsposed_tracker", None) or getattr(bot, "lsposed", None)

    def _http_json(url: str, data=None, headers: dict = None, timeout: int = 15, method: str = None):
        req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", "replace")
        try:
            return json.loads(raw)
        except Exception:
            return {"_raw": raw[:300]}

    def _plugin_states() -> dict:
        tg_token = ""
        try:
            p = _data_dir() / "tg_fwd" / "config.json"
            if p.exists():
                tg_token = json.loads(p.read_text(encoding="utf-8")).get("bot_token", "")
        except Exception:
            pass
        lsposed_token = ""
        tr = _tracker()
        if tr:
            try:
                lsposed_token = tr.load_config().get("github_token", "")
            except Exception:
                pass
        werss_base = os.getenv("WERSS_BASE") or _cfg_get("werss_base", "")
        if werss_base == "http://localhost:8001/api/v1/wx":
            werss_base = ""
        return {
            "pansou": bool(_cfg_get("pansou_api", "")),
            "tg_forward": bool(tg_token),
            "cftc": bool(_cfg_get("cftc_username", "")),
            "lsposed": bool(lsposed_token),
            "werss": bool(werss_base and (os.getenv("WERSS_USER") or _cfg_get("werss_user", ""))),
            "douyin": bool(_cfg_get("douyin_api", "")),
        }

    # ── 路由 ──────────────────────────────────────────────────

    @app.get("/api/admin/health")
    async def health():
        return {"status": "ok"}

    @app.post("/api/admin/login")
    async def login(body: dict):
        username = body.get("username", "")
        password = body.get("password", "")
        if not verify_password(_data_dir(), username, password):
            raise HTTPException(status_code=401, detail="用户名或密码错误")
        token = create_token(_data_dir())
        return {"token": token, "username": username, "expires_in": 86400}

    # ── 仪表盘 ──────────────────────────────────────────────

    @app.get("/api/admin/dashboard")
    async def dashboard():
        data = {"wechat_status": {}, "group_stats": {}, "plugin_states": {}, "system_info": {}}

        if bot:
            # 微信状态
            data["wechat_status"] = _wechat_state(bot)

            # 群统计
            acl = getattr(bot, "_acl", {}) or {}
            groups = acl.get("groups", {})
            authorized = sum(1 for g in groups.values() if isinstance(g, dict) and g.get("authorized"))
            data["group_stats"] = {"total": len(groups), "authorized": authorized}

            # 插件状态
            data["plugin_states"] = _plugin_states()

        return data

    def a_cls_conf(key: str) -> Any:
        if not bot:
            return None
        return getattr(bot, key, None) or getattr(bot, f"_{key}", None)

    # ── 系统设置 ──────────────────────────────────────────────

    @app.get("/api/admin/settings")
    async def get_settings():
        """读取系统设置。"""
        conf = a_cls_conf("config") if bot else {}
        if not isinstance(conf, dict):
            conf = {}
        config_path = _data_dir() / "state" / "config.json"
        try:
            if config_path.exists():
                loaded = json.loads(config_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    conf = loaded
        except Exception:
            pass
        return {
            "login_background": conf.get("login_background", {"type": "gradient", "value": ""}),
        }

    @app.put("/api/admin/settings")
    async def update_settings(body: dict):
        """更新系统设置。"""
        config_path = _data_dir() / "state" / "config.json"
        try:
            if config_path.exists():
                cfg = json.loads(config_path.read_text(encoding="utf-8"))
            else:
                cfg = {}
            if "login_background" in body:
                cfg["login_background"] = body["login_background"]
            if "admin_password" in body:
                cfg["admin_password"] = body["admin_password"]
            config_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
            return {"success": True}
        except Exception as e:
            raise HTTPException(status_code=500, detail=str(e))

    @app.put("/api/admin/settings/password")
    async def change_pwd(body: dict):
        ok, msg = change_password(_data_dir(), body.get("old_password", ""), body.get("new_password", ""))
        if not ok:
            raise HTTPException(status_code=400, detail=msg)
        return {"success": True, "message": msg}

    # ── 微信登录 ──────────────────────────────────────────────

    @app.get("/api/admin/wechat/qr")
    async def wechat_qr():
        """返回二维码 base64 图片。"""
        if not bot:
            return {"qr_base64": "", "exists": False, "logged_in": False}
        if _wechat_state(bot).get("logged_in"):
            return {"qr_base64": "", "exists": False, "logged_in": True}
        qp = getattr(bot, "qr_png", None)
        generated_at = 0.0
        if qp and qp.exists():
            import base64
            raw = qp.read_bytes()
            b64 = base64.b64encode(raw).decode()
            try:
                generated_at = qp.stat().st_mtime
            except OSError:
                generated_at = 0.0
            return {
                "qr_base64": b64,
                "exists": True,
                "logged_in": False,
                "uuid": getattr(bot, "_qr_uuid", ""),
                "status": getattr(bot, "_qr_status", "waiting"),
                "generated_at": int(generated_at),
                "age": int(time.time() - generated_at) if generated_at else -1,
            }
        # Fallback: read the QR URL text file
        qr_url = getattr(bot, "qr_url_txt", None)
        url = ""
        if qr_url and qr_url.exists():
            url = qr_url.read_text().strip()
        return {
            "qr_base64": "", "exists": False, "logged_in": False, "qr_url": url,
            "uuid": getattr(bot, "_qr_uuid", ""),
            "status": getattr(bot, "_qr_status", "waiting"),
            "generated_at": 0, "age": -1,
        }

    @app.get("/api/admin/wechat/status")
    async def wechat_status():
        return _wechat_state(bot)

    @app.post("/api/admin/wechat/refresh-qr")
    async def refresh_qr():
        if not bot:
            raise HTTPException(status_code=400, detail="Bot 未初始化")
        if _wechat_state(bot).get("logged_in"):
            return {"success": False, "message": "已登录，无需刷新二维码"}
        # 置位后由 bot 的二维码回调打断当前登录循环并重新取码
        try:
            bot._qr_refresh_requested = True
        except Exception as e:
            raise HTTPException(status_code=500, detail="无法请求刷新：%s" % e)
        return {"success": True, "message": "正在重新生成二维码"}

    @app.post("/api/admin/wechat/logout")
    async def wechat_logout():
        if not bot:
            raise HTTPException(status_code=400, detail="Bot 未初始化")
        itchat = getattr(bot, "_itchat", None)
        if itchat and hasattr(itchat, "logout"):
            try:
                itchat.logout()
            except Exception:
                pass
        # 会话已持久化（hotReload），登出必须同时删掉 pkl，否则重启会自动重新登录
        pkl = getattr(bot, "pkl_file", None)
        if pkl and Path(str(pkl)).exists():
            try:
                Path(str(pkl)).unlink()
            except Exception:
                pass
        return {"success": True}

    # ── 群授权 ──────────────────────────────────────────────

    @app.get("/api/admin/groups")
    async def list_groups():
        if not bot:
            return {"groups": []}
        acl = getattr(bot, "_acl", {}) or {}
        groups = []
        for gid, g in acl.get("groups", {}).items():
            if not isinstance(g, dict):
                continue
            mc = g.get("members_cache", {}) or {}
            groups.append({
                "id": gid,
                "name": g.get("name", ""),
                "authorized": bool(g.get("authorized")),
                "member_count": len(mc),
                "pansou_enabled": bool(g.get("pansou_enabled")),
                "tg_fwd_enabled": bool(g.get("tg_fwd_enabled")),
                "cftc_enabled": bool(g.get("cftc_enabled")),
                "lsposed_enabled": bool(g.get("lsposed_enabled")),
                "werss_enabled": bool(g.get("werss_enabled")),
            })
        return {"groups": groups}

    @app.get("/api/admin/groups/{group_id}")
    async def get_group(group_id: str):
        if not bot:
            raise HTTPException(status_code=400, detail="Bot 未初始化")
        acl = getattr(bot, "_acl", {}) or {}
        g = acl.get("groups", {}).get(group_id)
        if not isinstance(g, dict):
            raise HTTPException(status_code=404, detail="群不存在")
        return _format_group(g, group_id)

    @app.put("/api/admin/groups/{group_id}")
    async def update_group(group_id: str, body: dict):
        if not bot:
            raise HTTPException(status_code=400, detail="Bot 未初始化")
        acl = getattr(bot, "_acl", {}) or {}
        g = acl.get("groups", {}).get(group_id)
        if not isinstance(g, dict):
            raise HTTPException(status_code=404, detail="群不存在")
        with getattr(bot, "_acl_lock", __import__("threading").Lock()):
            for key in ("authorized", "pansou_enabled", "tg_fwd_enabled",
                        "cftc_enabled", "lsposed_enabled", "werss_enabled", "name"):
                if key in body:
                    g[key] = body[key]
            g["updated_at"] = int(__import__("time").time())
            if hasattr(bot, "_save_acl"):
                bot._save_acl()
        return {"success": True}

    @app.put("/api/admin/groups/{group_id}/admins")
    async def update_admins(group_id: str, body: dict):
        if not bot:
            raise HTTPException(status_code=400, detail="Bot 未初始化")
        acl = getattr(bot, "_acl", {}) or {}
        g = acl.get("groups", {}).get(group_id)
        if not isinstance(g, dict):
            raise HTTPException(status_code=404, detail="群不存在")
        with getattr(bot, "_acl_lock", __import__("threading").Lock()):
            g["admins"] = body.get("admins", [])
            g["updated_at"] = int(__import__("time").time())
            if hasattr(bot, "_save_acl"):
                bot._save_acl()
        return {"success": True}

    @app.put("/api/admin/groups/{group_id}/users")
    async def update_users(group_id: str, body: dict):
        if not bot:
            raise HTTPException(status_code=400, detail="Bot 未初始化")
        acl = getattr(bot, "_acl", {}) or {}
        g = acl.get("groups", {}).get(group_id)
        if not isinstance(g, dict):
            raise HTTPException(status_code=404, detail="群不存在")
        with getattr(bot, "_acl_lock", __import__("threading").Lock()):
            g["allowed_users"] = body.get("allowed_users", [])
            g["updated_at"] = int(__import__("time").time())
            if hasattr(bot, "_save_acl"):
                bot._save_acl()
        return {"success": True}

    @app.get("/api/admin/groups/{group_id}/members")
    async def search_members(group_id: str, q: str = ""):
        if not bot:
            return {"members": []}
        acl = getattr(bot, "_acl", {}) or {}
        g = acl.get("groups", {}).get(group_id)
        if not isinstance(g, dict):
            return {"members": []}
        mc = g.get("members_cache", {}) or {}
        results = []
        q_lower = q.strip().lower()
        for uid, meta in mc.items():
            if not isinstance(meta, dict):
                continue
            display = meta.get("display_name", "") or meta.get("nick_name", "")
            if q_lower and q_lower not in display.lower() and q_lower not in (meta.get("nick_name", "") or "").lower():
                continue
            results.append({
                "uid": uid,
                "display_name": display,
                "nick_name": meta.get("nick_name", ""),
                "remark_name": meta.get("remark_name", ""),
                "is_admin": uid in g.get("admins", []),
                "is_allowed": uid in g.get("allowed_users", []),
            })
        return {"members": results}

    # ── 盘搜 ──────────────────────────────────────────────

    @app.get("/api/admin/pansou/config")
    async def pansou_config():
        api_url = _cfg_get("pansou_api", "")
        return {"api_url": api_url, "enabled": bool(api_url)}

    @app.put("/api/admin/pansou/config")
    async def update_pansou(body: dict):
        if not bot:
            raise HTTPException(status_code=400, detail="Bot 未初始化")
        # 只在字段出现时才写，避免前端漏传时把已配置的地址清空
        if "api_url" in body:
            _cfg_update({"pansou_api": (body.get("api_url") or "").strip()})
        return {"success": True}

    # ── TG 转发 ──────────────────────────────────────────────

    @app.get("/api/admin/tg-forward/config")
    async def tgf_config():
        if not bot or not hasattr(bot, "tg_forwarder"):
            return {"bot_token": "", "tg_channel": "", "enabled": False}
        # 从文件读取真实配置
        cfg_file = _data_dir() / "tg_fwd" / "config.json"
        cfg = {}
        if cfg_file.exists():
            try: cfg = json.loads(cfg_file.read_text(encoding="utf-8"))
            except Exception: pass
        rules = cfg.get("forward_rules", [])
        tg_channel = rules[0].get("tg_channel", "") if rules else ""
        return {
            "bot_token": "***" if cfg.get("bot_token") else "",
            "tg_channel": tg_channel,
            "enabled": bool(cfg.get("bot_token")),
        }

    @app.put("/api/admin/tg-forward/config")
    async def update_tgf(body: dict):
        if not bot:
            raise HTTPException(status_code=400, detail="Bot 未初始化")
        if not hasattr(bot, "tg_forwarder"):
            return {"success": False, "message": "TG 转发器未初始化"}
        # 先读旧配置：前端用 *** 表示「已配置但不回显」，不能把它当成空值覆盖掉
        conf_dir = _data_dir() / "tg_fwd"
        conf_dir.mkdir(parents=True, exist_ok=True)
        cfg_file = conf_dir / "config.json"
        old: dict = {}
        if cfg_file.exists():
            try:
                old = json.loads(cfg_file.read_text(encoding="utf-8"))
            except Exception:
                old = {}
        token = (body.get("bot_token") or "").strip()
        if not token or token == "***":
            token = old.get("bot_token", "")
        tg_channel = (body.get("tg_channel") or "").strip()
        # 获取已授权且开启转发的群
        acl = getattr(bot, "_acl", {}) or {}
        groups = acl.get("groups", {})
        wechat_groups = []
        for gid, g in groups.items():
            if isinstance(g, dict) and g.get("authorized") and g.get("tg_fwd_enabled"):
                wechat_groups.append(gid)
        # 构建正确的配置格式（即使暂时没有符合条件的群也保留频道，避免配置被清空）
        cfg = dict(old)
        cfg["bot_token"] = token
        if tg_channel:
            cfg["forward_rules"] = [{
                "tg_channel": tg_channel,
                "wechat_groups": wechat_groups,
            }]
        cfg_file.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        return {"success": True, "wechat_groups": len(wechat_groups)}

    # ── CF 图床 ──────────────────────────────────────────────

    @app.get("/api/admin/cftc/config")
    async def cftc_config():
        username = _cfg_get("cftc_username", "")
        return {
            "url": _cfg_get("cftc_url", ""),
            "username": username,
            "enabled": bool(username),
        }

    @app.put("/api/admin/cftc/config")
    async def update_cftc(body: dict):
        if not bot:
            raise HTTPException(status_code=400, detail="Bot 未初始化")
        updates: dict = {}
        if "url" in body:
            updates["cftc_url"] = (body["url"] or "").strip()
        if "username" in body:
            updates["cftc_username"] = (body["username"] or "").strip()
        if body.get("password"):
            updates["cftc_password"] = body["password"]
        _cfg_update(updates)
        return {"success": True}

    # ── 模块推送 ──────────────────────────────────────────────

    @app.get("/api/admin/module-push/config")
    async def module_push_config():
        tr = _tracker()
        if not tr:
            return {"github_token": "", "repos": [], "enabled": False}
        try:
            cfg = tr.load_config()
        except Exception:
            cfg = {}
        return {
            "github_token": "***" if cfg.get("github_token") else "",
            "repos": cfg.get("custom_repos", []),
            "enabled": bool(cfg.get("github_token")),
        }

    @app.put("/api/admin/module-push/config")
    async def update_module_push(body: dict):
        if not bot:
            raise HTTPException(status_code=400, detail="Bot 未初始化")
        tr = _tracker()
        if not tr:
            return {"success": False, "message": "模块推送器未初始化"}
        try:
            cfg = tr.load_config()
        except Exception:
            cfg = {}
        changed = False
        token = (body.get("github_token") or "").strip()
        if token and token != "***" and token != cfg.get("github_token", ""):
            cfg["github_token"] = token
            changed = True
        if isinstance(body.get("custom_repos"), list):
            repos = [str(x).strip() for x in body["custom_repos"] if str(x).strip()]
            if repos != cfg.get("custom_repos", []):
                cfg["custom_repos"] = repos
                changed = True
        if not changed:
            return {"success": True, "message": "无变化"}
        try:
            tr.config_file.parent.mkdir(parents=True, exist_ok=True)
            tr.config_file.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception as e:
            raise HTTPException(status_code=500, detail="写入失败：%s" % e)
        return {"success": True}

    # ── WeRSS 推文 ──────────────────────────────────────────

    @app.get("/api/admin/werss/config")
    async def werss_config():
        base = os.getenv("WERSS_BASE") or _cfg_get("werss_base", "")
        if base == "http://localhost:8001/api/v1/wx":
            base = ""
        username = os.getenv("WERSS_USER") or _cfg_get("werss_user", "")
        return {"base_url": base, "username": username, "enabled": bool(base and username)}

    @app.put("/api/admin/werss/config")
    async def update_werss(body: dict):
        if not bot:
            raise HTTPException(status_code=400, detail="Bot 未初始化")
        updates: dict = {}
        if "base_url" in body:
            updates["werss_base"] = (body["base_url"] or "").strip()
        if "username" in body:
            updates["werss_user"] = (body["username"] or "").strip()
        if body.get("password"):
            updates["werss_pass"] = body["password"]
        if updates:
            _cfg_update(updates)
            # 环境变量优先级高于配置文件，同步一份让轮询器立即生效
            for env_key, cfg_key in (("WERSS_BASE", "werss_base"), ("WERSS_USER", "werss_user"), ("WERSS_PASS", "werss_pass")):
                if cfg_key in updates:
                    os.environ[env_key] = updates[cfg_key]
        poller = getattr(bot, "werss", None)
        if poller is not None and hasattr(poller, "reload_config"):
            try:
                poller.reload_config()
            except Exception:
                pass
        return {"success": True}

    # ── 插件连通性测试 ──────────────────────────────────────

    @app.post("/api/admin/pansou/test")
    async def pansou_test():
        api = _cfg_get("pansou_api", "")
        if not api:
            return {"ok": False, "message": "未配置盘搜 API 地址"}
        try:
            body = _http_json(f"{api}?kw=%E6%B5%8B%E8%AF%95&page=1&size=1",
                              headers={"User-Agent": "WxPowerBot/1.0"})
            data = body.get("data") if isinstance(body, dict) else {}
            total = (data or {}).get("total")
            return {"ok": True, "message": "连接正常，命中 %s 条" % total}
        except Exception as e:
            return {"ok": False, "message": "连接失败：%s" % e}

    @app.post("/api/admin/werss/test")
    async def werss_test():
        base = (os.getenv("WERSS_BASE") or _cfg_get("werss_base", "")).rstrip("/")
        user = os.getenv("WERSS_USER") or _cfg_get("werss_user", "")
        pw = os.getenv("WERSS_PASS") or _cfg_get("werss_pass", "")
        if not base:
            return {"ok": False, "message": "未配置 WeRSS 地址"}
        try:
            body = _http_json(
                f"{base}/auth/login",
                data=_urlencode({"username": user, "password": pw, "grant_type": "password"}).encode(),
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            payload = body.get("data") if isinstance(body, dict) and isinstance(body.get("data"), dict) else body
            token = (payload or {}).get("access_token") or (payload or {}).get("token")
            if not token:
                return {"ok": False, "message": "登录失败：账号密码或地址不正确"}
            arts = _http_json(f"{base}/articles?page=1&page_size=3",
                              headers={"Authorization": "Bearer %s" % token})
            data = arts.get("data") if isinstance(arts, dict) else None
            lst = data.get("list") if isinstance(data, dict) else (data if isinstance(data, list) else [])
            return {"ok": True, "message": "登录成功，最新文章 %d 条" % len(lst or [])}
        except Exception as e:
            return {"ok": False, "message": "连接失败：%s" % e}

    @app.post("/api/admin/douyin/test")
    async def douyin_test():
        api = _cfg_get("douyin_api", "")
        key = _cfg_get("douyin_api_key", "")
        if not api:
            return {"ok": False, "message": "未配置解析 API 地址"}
        try:
            from douyin import test_service
            ok, msg = test_service(api, key)
            return {"ok": ok, "message": msg}
        except Exception as e:
            return {"ok": False, "message": "连接失败：%s" % e}

    @app.post("/api/admin/cftc/test")
    async def cftc_test():
        url = (_cfg_get("cftc_url", "") or "").rstrip("/")
        user = _cfg_get("cftc_username", "")
        pw = _cfg_get("cftc_password", "")
        if not url or not user or not pw:
            return {"ok": False, "message": "请先填写图床地址、用户名和密码"}
        try:
            from cftc import CFTCUploader
            last = ""
            # 先试 K-Vault (/api/auth/login)，再回退旧 CFTC (/login)
            for path in ("/api/auth/login", "/login"):
                try:
                    body = _http_json(
                        f"{url}{path}",
                        data=json.dumps({"username": user, "password": pw}).encode("utf-8"),
                        headers={"Content-Type": "application/json", "User-Agent": "WxPowerBot/1.0"},
                    )
                    if CFTCUploader._login_ok(body):
                        return {"ok": True, "message": "登录成功"}
                    last = str(body)[:120]
                except Exception as e:
                    last = str(e)
            return {"ok": False, "message": "登录失败：%s" % last}
        except Exception as e:
            return {"ok": False, "message": "连接失败：%s" % e}

    @app.post("/api/admin/module-push/test")
    async def module_test():
        tr = _tracker()
        token = ""
        if tr:
            try:
                token = tr.load_config().get("github_token", "")
            except Exception:
                pass
        if not token:
            return {"ok": False, "message": "未配置 GitHub Token"}
        try:
            body = _http_json("https://api.github.com/rate_limit",
                              headers={"Authorization": "Bearer %s" % token,
                                       "User-Agent": "WxPowerBot/1.0"})
            core = ((body.get("resources") or {}) if isinstance(body, dict) else {}).get("core") or {}
            return {"ok": True, "message": "Token 可用，剩余配额 %s/%s" % (
                core.get("remaining"), core.get("limit"))}
        except Exception as e:
            return {"ok": False, "message": "Token 校验失败：%s" % e}

    @app.post("/api/admin/tg-forward/test")
    async def tg_test():
        cfg_file = _data_dir() / "tg_fwd" / "config.json"
        token = ""
        if cfg_file.exists():
            try:
                token = json.loads(cfg_file.read_text(encoding="utf-8")).get("bot_token", "")
            except Exception:
                pass
        if not token:
            return {"ok": False, "message": "未配置 Bot Token（先保存一次配置）"}
        try:
            body = _http_json("https://api.telegram.org/bot%s/getMe" % token, timeout=15)
            if isinstance(body, dict) and body.get("ok"):
                u = body.get("result") or {}
                return {"ok": True, "message": "Token 可用：@%s" % u.get("username")}
            return {"ok": False, "message": (body or {}).get("description", "Token 无效")}
        except Exception as e:
            return {"ok": False, "message": "连接失败：%s" % e}

    # ── 群管理（创建/删除） ──────────────────────────────────

    @app.post("/api/admin/groups")
    async def create_group(body: dict):
        if not bot:
            raise HTTPException(status_code=400, detail="Bot 未初始化")
        name = body.get("name", "")
        gid = body.get("group_id", "")
        if not name and not gid:
            raise HTTPException(status_code=400, detail="群名称或 ID 必填")
        if not gid:
            gid = f"@@admin_created_{int(__import__('time').time())}"
        acl = getattr(bot, "_acl", {}) or {}
        with getattr(bot, "_acl_lock", __import__("threading").Lock()):
            groups = acl.setdefault("groups", {})
            if gid in groups:
                raise HTTPException(status_code=409, detail="群已存在")
            now = int(__import__("time").time())
            groups[gid] = {
                "name": name or gid, "authorized": False,
                "admins": [], "allowed_users": [],
                "members_cache": {}, "created_at": now, "updated_at": now,
            }
            if hasattr(bot, "_save_acl"):
                bot._save_acl()
        return {"success": True, "group_id": gid}

    @app.delete("/api/admin/groups/{group_id}")
    async def delete_group(group_id: str):
        if not bot:
            raise HTTPException(status_code=400, detail="Bot 未初始化")
        acl = getattr(bot, "_acl", {}) or {}
        with getattr(bot, "_acl_lock", __import__("threading").Lock()):
            groups = acl.get("groups", {})
            if group_id not in groups:
                raise HTTPException(status_code=404, detail="群不存在")
            del groups[group_id]
            if hasattr(bot, "_save_acl"):
                bot._save_acl()
        return {"success": True}

    @app.post("/api/admin/groups/{group_id}/sync-members")
    async def sync_members(group_id: str):
        if not bot:
            raise HTTPException(status_code=400, detail="Bot 未初始化")
        acl = getattr(bot, "_acl", {}) or {}
        g = acl.get("groups", {}).get(group_id)
        if not isinstance(g, dict):
            raise HTTPException(status_code=404, detail="群不存在")
        count = 0
        if hasattr(bot, "_refresh_group_members"):
            count = bot._refresh_group_members(group_id, g.get("name", ""))
        return {"success": True, "member_count": count}

    @app.get("/api/admin/groups/{group_id}/commands")
    async def get_commands(group_id: str):
        if not bot:
            raise HTTPException(status_code=400, detail="Bot 未初始化")
        acl = getattr(bot, "_acl", {}) or {}
        g = acl.get("groups", {}).get(group_id)
        if not isinstance(g, dict):
            raise HTTPException(status_code=404, detail="群不存在")
        cmds = g.get("custom_commands", {}) or {}
        cmd_list = []
        for trigger, cfg in cmds.items():
            if not isinstance(cfg, dict):
                continue
            cmd_list.append({
                "trigger": trigger,
                "response": cfg.get("response", ""),
                "permission": cfg.get("permission", "admin"),
            })
        return {"commands": cmd_list}

    @app.put("/api/admin/groups/{group_id}/commands")
    async def update_commands(group_id: str, body: dict):
        if not bot:
            raise HTTPException(status_code=400, detail="Bot 未初始化")
        acl = getattr(bot, "_acl", {}) or {}
        g = acl.get("groups", {}).get(group_id)
        if not isinstance(g, dict):
            raise HTTPException(status_code=404, detail="群不存在")
        cmd_list = body.get("commands", []) or []
        commands = {}
        for item in cmd_list:
            trigger = (item.get("trigger") or "").strip()
            if not trigger:
                continue
            commands[trigger] = {
                "response": (item.get("response") or "").strip(),
                "permission": item.get("permission", "admin"),
            }
        with getattr(bot, "_acl_lock", __import__("threading").Lock()):
            g["custom_commands"] = commands
            g["updated_at"] = int(__import__("time").time())
            if hasattr(bot, "_save_acl"):
                bot._save_acl()
        return {"success": True}

    # ── Bot 控制 ──────────────────────────────────────────────

    @app.post("/api/admin/bot/restart")
    async def bot_restart():
        if not bot:
            raise HTTPException(status_code=400, detail="Bot 未初始化")
        itchat = getattr(bot, "_itchat", None)
        if itchat and hasattr(itchat, "logout"):
            try:
                itchat.logout()
            except Exception:
                pass
        # 清除热重载缓存，触发重新登录
        pkl = getattr(bot, "state_dir", Path("/data/state")) / "itchat.pkl"
        if pkl.exists():
            try:
                pkl.unlink()
            except Exception:
                pass
        return {"success": True, "message": "Bot 已重启，请等待重新扫码"}

    @app.post("/api/admin/bot/shutdown")
    async def bot_shutdown():
        if not bot:
            raise HTTPException(status_code=400, detail="Bot 未初始化")
        itchat = getattr(bot, "_itchat", None)
        if itchat and hasattr(itchat, "logout"):
            try:
                itchat.logout()
            except Exception:
                pass
        return {"success": True, "message": "微信连接已关闭"}

    # ── 抖音解析 ──────────────────────────────────────────────

    @app.get("/api/admin/douyin/config")
    async def douyin_config():
        api_url = _cfg_get("douyin_api", "")
        return {"api_url": api_url, "enabled": bool(api_url),
                "cookie": _cfg_get("douyin_cookie", ""),
                "api_key": _cfg_get("douyin_api_key", "")}

    @app.put("/api/admin/douyin/config")
    async def update_douyin(body: dict):
        if not bot:
            raise HTTPException(status_code=400, detail="Bot 未初始化")
        updates: dict = {}
        if "api_url" in body:
            updates["douyin_api"] = (body["api_url"] or "").strip()
        if "cookie" in body:
            updates["douyin_cookie"] = body["cookie"] or ""
        if "api_key" in body:
            updates["douyin_api_key"] = (body["api_key"] or "").strip()
        if updates:
            _cfg_update(updates)
        # v5 的 Cookie 通过 identity import 接口导入（需要管理员 session），不再走 v4 的全局 Cookie 同步
        synced = None
        return {"success": True, "cookie_synced": synced}

    # ── 工具函数 ──────────────────────────────────────────────

    def _format_group(g: dict, gid: str) -> dict:
        mc = g.get("members_cache", {}) or {}
        admins = []
        for uid in g.get("admins", []):
            meta = mc.get(uid, {})
            admins.append({
                "uid": uid,
                "display_name": (isinstance(meta, dict) and (meta.get("display_name") or meta.get("nick_name"))) or uid,
            })
        users = []
        for uid in g.get("allowed_users", []):
            meta = mc.get(uid, {})
            users.append({
                "uid": uid,
                "display_name": (isinstance(meta, dict) and (meta.get("display_name") or meta.get("nick_name"))) or uid,
            })
        return {
            "id": gid,
            "name": g.get("name", ""),
            "authorized": bool(g.get("authorized")),
            "admins": admins,
            "allowed_users": users,
            "member_count": len(mc),
            "pansou_enabled": bool(g.get("pansou_enabled")),
            "tg_fwd_enabled": bool(g.get("tg_fwd_enabled")),
            "cftc_enabled": bool(g.get("cftc_enabled")),
            "lsposed_enabled": bool(g.get("lsposed_enabled")),
            "werss_enabled": bool(g.get("werss_enabled")),
            "douyin_enabled": bool(g.get("douyin_enabled")),
        }

    return app


def run_admin_server(bot, host: str = "0.0.0.0", port: int = 8645):
    """启动管理后台服务器（阻塞）。"""
    import uvicorn
    app = create_app(bot)
    logger.info(f"管理后台启动: http://{host}:{port}/admin")
    uvicorn.run(app, host=host, port=port, log_level="info")