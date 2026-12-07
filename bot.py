"""
WxPowerBot — 独立 WeChat UOS 多功能机器人主程序
===============================================
合并 itchat-uos + 群授权/盘搜/TG转发/CFTC上传/LSPosed模块更新
"""

from __future__ import annotations

import html
import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from handlers import CommandHandlers
from tg_forward import TGForwarder
from cftc import CFTCUploader
from lsposed import LSPosedTracker
from werss import WeRSSPoller
from douyin import extract_douyin_url, format_video_info, parse_video

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("WxPowerBot")


class _QRRefreshRequested(Exception):
    """后台请求刷新二维码时，从 itchat 的登录轮询回调里抛出，用于打断当前登录流程。"""


def _truthy(value: Any, default: bool = False) -> bool:
    if value is None: return default
    if isinstance(value, bool): return value
    return str(value).strip().lower() in {"1", "true", "yes", "on", "y"}


def _csv(value: Any) -> List[str]:
    if not value: return []
    if isinstance(value, (list, tuple, set)): return [str(v).strip() for v in value if str(v).strip()]
    return [v.strip() for v in str(value).split(",") if v.strip()]


def _strip_at_prefix(text: str) -> str:
    if not text: return ""
    # 微信 @消息格式: @昵称\u2005消息内容
    # 不将 \u2005 替换为空格，直接用它分割
    s = text.strip()
    if s.startswith("@"):
        # 先找 \u2005 分隔符
        idx = s.find("\u2005")
        if idx >= 0:
            return s[idx + 1:].strip()
        # 没有 \u2005 时再用空格分割（兼容其他客户端）
        parts = s.split(maxsplit=1)
        if len(parts) == 2:
            return parts[1].strip()
    return s


def _add_unique(seq: List[str], value: str) -> None:
    if value and value not in seq: seq.append(value)


class WxPowerBot:
    """独立版 WeChat UOS 多功能机器人。"""

    def __init__(self, data_dir: str = "/data"):
        self.data_dir = Path(data_dir)
        self.state_dir = self.data_dir / "state"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.state_dir.mkdir(parents=True, exist_ok=True)

        # 配置文件
        self.config_file = self.state_dir / "config.json"
        self.config: Dict[str, Any] = {}
        self._load_config()

        # 路径
        self.acl_file = self.state_dir / "acl.json"
        self.qr_png = self.state_dir / "itchat_qr.png"
        self.qr_url_txt = self.state_dir / "itchat_qr_url.txt"
        self.pkl_file = self.state_dir / "itchat.pkl"
        self.pansou_state_file = self.state_dir / "pansou_state.json"
        (self.data_dir / "cftc_media").mkdir(exist_ok=True)
        (self.data_dir / "tg_fwd").mkdir(parents=True, exist_ok=True)
        self.tg_fwd_dir = self.data_dir / "tg_fwd"
        (self.data_dir / "lsposed").mkdir(parents=True, exist_ok=True)

        # itchat
        self._itchat = None
        self._thread: Optional[threading.Thread] = None
        self._login_name = ""
        self._my_user_name = ""
        self._login_ts = 0
        self._chat_names: Dict[str, str] = {}
        self._startup_ts = time.time()
        # 二维码状态（供管理后台展示 / 刷新）
        self._qr_status = "waiting"
        self._qr_uuid = ""
        self._qr_generated_at = 0.0
        self._qr_refresh_requested = False

        # ACL
        self._acl_lock = threading.RLock()
        self._acl: Dict[str, Any] = self._load_acl()
        self._admin_users = _csv(self.get("admin_users", ""))
        self._allowed_users = _csv(self.get("allowed_users", ""))
        self._allowed_groups = _csv(self.get("allowed_groups", ""))
        self._respond_to_dms = bool(self.get("respond_to_dms", False))

        # 子模块
        self.tg_forwarder = TGForwarder(self.data_dir)
        self.cftc = CFTCUploader(self.data_dir, self.state_dir)
        self.lsposed = LSPosedTracker(self.data_dir)
        self.werss = WeRSSPoller(self.data_dir)

        # 盘搜配置（CommandHandlers mixin 需要）
        self.PANSOU_ALLOWED_TYPES = {"quark", "115", "baidu", "uc", "magnet"}
        self.PANSOU_SOURCE_LABELS = {
            "quark": "夸克网盘", "115": "115网盘", "baidu": "百度网盘",
            "uc": "UC网盘", "magnet": "磁力链接",
            "aliyun": "阿里云盘", "tianyi": "天翼云盘", "xunlei": "迅雷云盘",
            "guangya": "光亚网盘", "mobile": "移动云盘", "unknown": "其他",
        }

    # ── 配置 ──────────────────────────────────────────────────────────

    def _load_config(self) -> None:
        try:
            if self.config_file.exists():
                self.config = json.loads(self.config_file.read_text())
        except Exception:
            self.config = {}

    def get(self, key: str, default: Any = None) -> Any:
        v = os.getenv(f"WXPOWERBOT_{key.upper()}")
        if v is not None: return v
        return self.config.get(key, default)

    def reload_config(self) -> None:
        self._load_config()
        self._admin_users = _csv(self.get("admin_users", ""))
        self._allowed_users = _csv(self.get("allowed_users", ""))
        self._allowed_groups = _csv(self.get("allowed_groups", ""))

    # ── ACL ──────────────────────────────────────────────────────────

    def _load_acl(self) -> Dict[str, Any]:
        try:
            if self.acl_file.exists():
                data = json.loads(self.acl_file.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    data.setdefault("groups", {})
                    return data
        except Exception:
            logger.exception("ACL load failed")
        return {"groups": {}}

    def _save_acl(self) -> None:
        try:
            tmp = self.acl_file.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(self._acl, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
            tmp.replace(self.acl_file)
        except Exception:
            logger.exception("ACL save failed")

    def _normalize_group_name(self, name: str) -> str:
        return html.unescape(str(name or "")).strip()

    def _find_restorable_group_acl(self, group_id: str, group_name: str) -> Optional[Dict[str, Any]]:
        normalized = self._normalize_group_name(group_name)
        if not normalized: return None
        for eid, ex in self._acl.get("groups", {}).items():
            if eid == group_id or not isinstance(ex, dict) or not ex.get("authorized"):
                continue
            if self._normalize_group_name(ex.get("name", "")) == normalized:
                return ex
        return None

    def _group_acl(self, group_id: str, group_name: str = "") -> Dict[str, Any]:
        groups = self._acl.setdefault("groups", {})
        now = int(time.time())
        g = groups.get(group_id)
        if not isinstance(g, dict):
            restored = self._find_restorable_group_acl(group_id, group_name)
            if isinstance(restored, dict):
                old_id = next((eid for eid, ex in groups.items() if ex is restored), "")
                # 完整继承旧条目（含各功能开关、自定义指令、管理员/授权用户），
                # 否则重新登录后 GID 变化会把这些配置重置成默认值
                g = dict(restored)
                g.update({
                    "name": group_name or restored.get("name") or group_id,
                    "members_cache": {},
                    "updated_at": now,
                    "restored_from_group_id": old_id,
                })
                groups[group_id] = g
                # 删除旧 ID 条目，避免同群名重复
                if old_id and old_id != group_id:
                    del groups[old_id]
                logger.info("ACL restored: %s new=%s old=%s (已删除旧记录)", g.get("name"), group_id[:16], old_id[:16])
                self._migrate_external_gid(old_id, group_id, g.get("name") or group_name)
        if not isinstance(g, dict):
            g = groups.setdefault(group_id, {
                "name": group_name or group_id, "authorized": False, "owner_uid": "",
                "initial_admin_uid": "", "admins": [], "allowed_users": [],
                "members_cache": {}, "created_at": now, "updated_at": now,
            })
        if group_name and g.get("name") != group_name:
            g["name"] = group_name; g["updated_at"] = now
        for k in ("authorized", "owner_uid", "initial_admin_uid", "admins",
                  "allowed_users", "members_cache", "created_at", "updated_at",
                  "restored_from_group_id", "tg_fwd_enabled", "lsposed_enabled", "cftc_enabled",
                  "pansou_enabled", "werss_enabled", "douyin_enabled", "custom_commands"):
            if k not in g:
                g[k] = ([] if k in ("admins", "allowed_users") else
                        {} if k in ("members_cache", "custom_commands") else
                        False if k in ("authorized", "tg_fwd_enabled", "lsposed_enabled", "cftc_enabled", "pansou_enabled", "werss_enabled", "douyin_enabled") else
                        "" if k in ("owner_uid", "initial_admin_uid", "restored_from_group_id") else
                        now)
        if g.get("restored_from_group_id") and g.get("updated_at") == now:
            self._save_acl()
        return g

    def _refresh_group_members(self, group_id: str, group_name: str = "") -> int:
        if self._itchat is None or not group_id: return 0
        with self._acl_lock:
            g = self._group_acl(group_id, group_name)
            room = None
            try:
                updater = getattr(self._itchat, "update_chatroom", None)
                if callable(updater):
                    try: room = updater(group_id, detailedMember=True)
                    except TypeError: room = updater(group_id)
            except Exception: pass
            if not isinstance(room, dict):
                try: room = self._itchat.search_chatrooms(userName=group_id)
                except Exception: room = None
            if not isinstance(room, dict): return 0
            if room.get("NickName"): g["name"] = html.unescape(str(room.get("NickName")))
            for m in room.get("MemberList") or []:
                if not isinstance(m, dict): continue
                uid = str(m.get("UserName") or "")
                if not uid: continue
                cache = g.setdefault("members_cache", {})
                old = cache.get(uid) if isinstance(cache.get(uid), dict) else {}
                cache[uid] = {
                    "nick_name": html.unescape(str(m.get("NickName") or old.get("nick_name") or "")),
                    "display_name": html.unescape(str(m.get("DisplayName") or old.get("display_name") or m.get("NickName") or old.get("display_name") or "")),
                    "remark_name": html.unescape(str(m.get("RemarkName") or old.get("remark_name") or "")),
                }
            if room.get("MemberList"):
                owner = room["MemberList"][0]
                ouid = str(owner.get("UserName") or "")
                if ouid: g["owner_uid"] = ouid; _add_unique(g.setdefault("admins", []), ouid)
            g["updated_at"] = int(time.time()); self._save_acl()
            return len(room.get("MemberList") or [])

    def _find_member_uid(self, group_id: str, group_name: str, target: str):
        target = (target or "").strip()
        if not target: return None, "请提供群内昵称。"
        if target.startswith("@"): return target, None
        self._refresh_group_members(group_id, group_name)
        with self._acl_lock:
            g = self._group_acl(group_id, group_name)
            matches = []
            for uid, meta in g.get("members_cache", {}).items():
                if isinstance(meta, dict):
                    names = {str(meta.get("nick_name") or ""), str(meta.get("display_name") or ""), str(meta.get("remark_name") or "")}
                else: names = {str(meta or "")}
                if target in names: matches.append(uid)
            if not matches: return target, None
            if len(matches) > 1:
                return None, f"找到多个叫“{target}”的成员，请使用更完整的群昵称。匹配：{'、'.join(self._member_display(g, uid) for uid in matches[:5])}"
            return matches[0], None

    def _member_display(self, g: Dict[str, Any], uid: str, fallback: str = "") -> str:
        meta = g.get("members_cache", {}).get(uid)
        if isinstance(meta, dict):
            for k in ("display_name", "remark_name", "nick_name"):
                if meta.get(k): return str(meta[k])
        elif isinstance(meta, str) and meta: return meta
        return fallback or uid

    def _remember_member(self, g: Dict[str, Any], uid: str, nick: str = "", display: str = "", remark: str = "") -> None:
        if not uid: return
        cache = g.setdefault("members_cache", {})
        old = cache.get(uid) if isinstance(cache.get(uid), dict) else {}
        cache[uid] = {"nick_name": html.unescape(str(nick or old.get("nick_name") or "")),
                      "display_name": html.unescape(str(display or old.get("display_name") or nick or old.get("display_name") or "")),
                      "remark_name": html.unescape(str(remark or old.get("remark_name") or ""))}

    def _is_group_admin(self, g: Dict[str, Any], sender: str, sender_id: str) -> bool:
        if sender in self._admin_users or sender_id in self._admin_users: return True
        return sender_id in g.get("admins", [])

    def _can_use_group(self, group_id: str, group_name: str, sender: str, sender_id: str) -> bool:
        with self._acl_lock:
            g = self._group_acl(group_id, group_name)
            self._remember_member(g, sender_id, nick=sender, display=sender)
            if not g.get("authorized"): self._save_acl(); return False
            allowed = sender_id in g.get("admins", []) or sender_id in g.get("allowed_users", [])
            if not allowed: allowed = self._admin_users and (sender in self._admin_users or sender_id in self._admin_users)
            self._save_acl(); return allowed

    def _format_acl(self, group_id: str, group_name: str) -> str:
        with self._acl_lock:
            g = self._group_acl(group_id, group_name)
            al = [f"- {self._member_display(g, uid)}" for uid in g.get("admins", [])] or ["- 无"]
            al2 = [f"- {self._member_display(g, uid)}" for uid in g.get("allowed_users", [])] or ["- 无"]
            s = "已授权" if g.get("authorized") else "未授权"
            return "\n".join([f"当前群：{g.get('name') or group_name or group_id}", f"状态：{s}", "", "管理员：", *al, "", "已授权用户：", *al2])

    def _is_group_authorize_command(self, text: str) -> bool:
        c = (text or "").strip().lower().replace(" ", "")
        return c in {"授权此群聊", "授权本群", "启用本群", "开启本群", "开启授权", "authorizegroup", "/authorizegroup"}

    def _is_group_deauthorize_command(self, text: str) -> bool:
        c = (text or "").strip().lower().replace(" ", "")
        return c in {"关闭授权", "关闭本群", "禁用本群", "deauthorizegroup", "/deauthorizegroup"}

    # ── 发送 ──────────────────────────────────────────────────────────

    def _send_text(self, chat_id: str, text: str) -> None:
        if self._itchat is None: return
        try:
            self._itchat.send(str(text), toUserName=chat_id)
            logger.info("SEND -> %s: %s", chat_id[:16], str(text).replace("\n", " ")[:80])
        except Exception: logger.exception("send to %s failed", chat_id[:16])

    # ── 命令处理 ──────────────────────────────────────────────────────

    _cmd_handlers = CommandHandlers()

    def _handle_acl_command(self, *a, **kw): return CommandHandlers.handle_acl_command(self, *a, **kw)
    def _is_pansou_command(self, *a, **kw): return self._cmd_handlers._is_pansou_command(*a, **kw)
    def _pansou_is_enabled(self, *a, **kw): return CommandHandlers._pansou_is_enabled(self, *a, **kw)
    def _handle_pansou_search(self, *a, **kw): return CommandHandlers.handle_pansou_search(self, *a, **kw)
    def _handle_pansou_toggle_command(self, *a, **kw): return CommandHandlers.handle_pansou_toggle_command(self, *a, **kw)
    def _handle_tg_fwd_toggle_command(self, *a, **kw): return CommandHandlers.handle_tg_fwd_toggle_command(self, *a, **kw)
    def _auto_add_tg_fwd_group(self, *a, **kw): return CommandHandlers.auto_add_tg_fwd_group(self, *a, **kw)
    def _handle_cftc_toggle_command(self, *a, **kw): return CommandHandlers.handle_cftc_toggle_command(self, *a, **kw)
    def _handle_cftc_upload_command(self, *a, **kw): return CommandHandlers.handle_cftc_upload_command(self, *a, **kw)
    def _handle_lsposed_text_command(self, *a, **kw): return CommandHandlers.handle_lsposed_text_command(self, *a, **kw)
    def _handle_werss_text_command(self, *a, **kw): return CommandHandlers.handle_werss_text_command(self, *a, **kw)
    def _handle_douyin_toggle_command(self, *a, **kw): return CommandHandlers.handle_douyin_toggle_command(self, *a, **kw)
    def _handle_douyin_parse(self, *a, **kw): return CommandHandlers.handle_douyin_parse(self, *a, **kw)
    def _handle_custom_command(self, *a, **kw): return CommandHandlers._handle_custom_command(self, *a, **kw)
    def _migrate_external_gid(self, *a, **kw): return CommandHandlers.migrate_external_gid(self, *a, **kw)
    def _send_pansou_results(self, keyword, results, group_id):
        return CommandHandlers._send_pansou_results(self, keyword, results, group_id)

    # ── 消息帮助（未被命令处理的消息） ──────────────────────────────

    def _send_help(self, chat_id: str) -> None:
        self._send_text(chat_id, """🤖 WxPowerBot 已就绪

📋 可用命令：
━━━ 授权 ━━━
开启授权 / 关闭授权
授权 昵称 / 取消授权 昵称
权限列表 / 刷新成员

━━━ 功能开关（仅管理员）━━━
开启盘搜 / 关闭盘搜
开启转发 / 关闭转发
开启上传 / 关闭上传
开启更新 / 关闭更新
开启推文 / 关闭推文
开启抖音解析 / 关闭抖音解析

━━━ 使用 ━━━
搜索 <关键词> — 盘搜资源
上传 — 上传最新图片/文件到图床""")

    # ── @ 检测（itchat-uos 不设置 IsAt，需要手动判断）───────

    def _is_at_me(self, raw_text: str) -> bool:
        """检查消息是否@了机器人（兼容 itchat-uos 不设置 IsAt 的问题）"""
        if not raw_text or not raw_text.startswith("@"):
            return False
        # 提取 @ 后面的昵称（直到 \u2005 分隔符）
        s = raw_text.strip()
        idx = s.find("\u2005")
        if idx < 0:
            idx = s.find(" ")
        if idx < 0:
            return False
        at_name = s[1:idx].strip()
        if not at_name:
            return False
        if self._login_name and (at_name == self._login_name or at_name in self._login_name or self._login_name in at_name):
            return True
        if self._my_user_name and at_name == self._my_user_name:
            return True
        return False

    # ── itchat 启动 ──────────────────────────────────────────────────

    def _qr_callback(self, uuid: str, status: str, qrcode: bytes = b"", **kwargs: Any) -> None:
        data = qrcode or kwargs.get("qrcode_data") or b""
        logger.info("QR: uuid=%s status=%s", uuid, status)
        if data: self.qr_png.write_bytes(data)
        if uuid: self.qr_url_txt.write_text(f"https://login.weixin.qq.com/l/{str(uuid).strip()}\n")
        # 记录状态供后台展示
        self._qr_status = {
            "0": "waiting", "408": "waiting", "201": "scanned",
            "200": "confirmed", "400": "expired",
        }.get(str(status), str(status))
        self._qr_uuid = str(uuid or "")
        self._qr_generated_at = time.time()

        # 后台点了「刷新二维码」：抛出异常打断 itchat 的登录循环，由 _run_itchat 重新发起
        if self._qr_refresh_requested:
            self._qr_refresh_requested = False
            logger.info("收到刷新二维码请求，重新获取二维码")
            raise _QRRefreshRequested()

        # itchat 1.5.x 的登录轮询循环里没有 sleep（Dockerfile 的慢速轮询补丁未命中），
        # 扫码后高频请求会被微信侧判死（返回 400），这里把轮询压到 ~1.5s
        if str(status) != "0":
            time.sleep(1.5)

    def _login_callback(self) -> None:
        self._login_ts = time.time()
        try:
            user = self._itchat.search_friends() if self._itchat else {}
            if not isinstance(user, dict): user = {}
            self._login_name = html.unescape(str(user.get("NickName") or ""))
            self._my_user_name = str(user.get("UserName") or "")
            logger.info("登录成功：%s (UserName=%s)", self._login_name, self._my_user_name[:16])
        except Exception: logger.info("登录成功")

        # 登录成功后清除二维码文件
        try:
            if self.qr_png.exists(): self.qr_png.unlink()
        except Exception: pass

        # ── 群去重：清理登录后已不存在的旧 GroupID 记录 ──
        self._cleanup_stale_groups()

    def _cleanup_stale_groups(self) -> None:
        """登录后清理同名群重复记录：每个群名只保留最新一条。"""
        with self._acl_lock:
            groups = self._acl.get("groups", {})
            # 按群名分组，每组选最新 updated_at 的 ID
            name_best: Dict[str, tuple] = {}  # name → (best_gid, best_ts)
            for gid, g in list(groups.items()):
                if not isinstance(g, dict): continue
                name = self._normalize_group_name(g.get("name", ""))
                if not name: continue
                ts = g.get("updated_at", 0) or 0
                if name not in name_best or ts > name_best[name][1]:
                    name_best[name] = (gid, ts)

            to_delete = []
            for gid, g in list(groups.items()):
                if not isinstance(g, dict): continue
                name = self._normalize_group_name(g.get("name", ""))
                if not name: continue
                best_id = name_best.get(name, ("", 0))[0]
                if gid != best_id:
                    # 先把旧条目里有、而保留条目缺失/为假的配置迁过去，避免去重时丢开关
                    keep = groups.get(best_id)
                    if isinstance(keep, dict):
                        for k, v in g.items():
                            if k in ("name", "members_cache", "created_at", "updated_at", "restored_from_group_id"):
                                continue
                            if k not in keep:
                                keep[k] = v
                            elif isinstance(v, bool) and v and not keep.get(k):
                                keep[k] = True
                            elif isinstance(v, (list, dict)) and v and not keep.get(k):
                                keep[k] = v
                    to_delete.append(gid)
                    logger.info("清理重复群: name=%s old_id=%s (保留 %s)",
                                name, gid[:16], best_id[:16])

            for gid in to_delete:
                del groups[gid]

            if to_delete:
                self._save_acl()
                logger.info("群去重完成: 清理了 %d 个重复记录", len(to_delete))

    def _run_itchat(self) -> None:
        try:
            import itchat as _itchat_mod
            from itchat.content import TEXT
            # itchat-uos 1.5.x 是实例式 API（模块只有 load_sync_itchat），
            # 1.4.x 仍是模块级包装函数 —— 两种形态都兼容
            _factory = getattr(_itchat_mod, "load_sync_itchat", None)
            itchat = _factory() if callable(_factory) else _itchat_mod
            self._itchat = itchat

            @itchat.msg_register(TEXT, isGroupChat=True)
            def group_text_handler(msg):
                logger.info("GROUP_MSG: IsAt=%s FromUserName=%s Content=%s Type=%s",
                    getattr(msg, "IsAt", "N/A"),
                    msg.get("FromUserName","")[:20],
                    (msg.get("Text") or msg.get("Content") or "")[:80],
                    msg.get("Type",""))
                raw_text = getattr(msg, "text", None) or msg.get("Text") or msg.get("Content") or ""
                is_at = getattr(msg, "IsAt", False) or self._is_at_me(raw_text)
                if not is_at: return
                group_id = getattr(msg, "fromUserName", None) or msg.get("FromUserName")
                sender_id = getattr(msg, "actualUserName", None) or msg.get("ActualUserName") or ""
                sender = getattr(msg, "actualNickName", None) or msg.get("ActualNickName") or sender_id
                if self._login_ts > 0:
                    mt = getattr(msg, "createTime", None) or msg.get("CreateTime", 0)
                    if isinstance(mt, (int, float)) and mt < self._login_ts - 2: return
                text = _strip_at_prefix(raw_text)
                group_name = self._resolve_group_name(group_id)
                if self._allowed_groups and group_id not in self._allowed_groups and group_name not in self._allowed_groups:
                    return

                # 命令链
                logger.info("CMD: text='%s' sender='%s' group_name='%s'", text, sender, group_name)
                result = self._handle_acl_command(text, sender=sender, sender_id=sender_id, chat_id=group_id, group_name=group_name)
                logger.info("CMD_ACL_RESULT: %s", result)
                if result: return
                if self._handle_pansou_search(text, group_id, group_name, sender=sender, sender_id=sender_id) is not None: return
                if self._handle_pansou_toggle_command(text, group_id=group_id, group_name=group_name, sender=sender, sender_id=sender_id): return
                tc = text.strip().lower().replace(" ", "")
                if self._handle_tg_fwd_toggle_command(tc, group_id=group_id, group_name=group_name, sender=sender, sender_id=sender_id): return
                cc = text.strip().lower().replace(" ", "")
                if self._handle_cftc_toggle_command(cc, group_id=group_id, group_name=group_name, sender=sender, sender_id=sender_id): return
                if self._handle_cftc_upload_command(text, group_id=group_id, group_name=group_name, sender=sender, sender_id=sender_id): return
                if self._handle_lsposed_text_command(text, group_id=group_id, group_name=group_name, sender=sender, sender_id=sender_id): return
                wc = text.strip().lower().replace(" ", "")
                if self._handle_werss_text_command(wc, group_id=group_id, group_name=group_name, sender=sender, sender_id=sender_id): return
                dc = text.strip().lower().replace(" ", "")
                if self._handle_douyin_toggle_command(dc, group_id=group_id, group_name=group_name, sender=sender, sender_id=sender_id): return
                # 抖音解析
                if self._handle_douyin_parse(text, group_id=group_id, group_name=group_name, sender=sender, sender_id=sender_id): return
                # 自定义指令（在 ACL 中配置）
                if self._handle_custom_command(text, group_id=group_id, group_name=group_name, sender=sender, sender_id=sender_id): return
                if not self._can_use_group(group_id, group_name, sender, sender_id): return
                # 未识别命令 → 帮助
                if text.strip().lower().replace(" ", "") in ("帮助", "help", "菜单", "功能"):
                    self._send_help(group_id)
                else:
                    self._send_text(group_id, f"你好 @{sender}！发送 @机器人 帮助 查看可用命令。")

            @itchat.msg_register(TEXT, isGroupChat=False)
            def private_text_handler(msg):
                if not self._respond_to_dms: return
                user_id = getattr(msg, "fromUserName", None) or msg.get("FromUserName")
                sender = msg.get("User", {}).get("NickName") if isinstance(msg.get("User"), dict) else ""
                sender = sender or user_id
                if self._admin_users and user_id not in self._admin_users and sender not in self._admin_users: return
                text = getattr(msg, "text", None) or msg.get("Text") or msg.get("Content") or ""
                self._send_text(user_id, f"收到私信：{text[:200]}\n请在群中 @ 我使用。")

            for p in (self.qr_png, self.qr_url_txt):
                try: p.unlink()
                except FileNotFoundError: pass

            # auto_login 失败/被要求换码时重试（登录成功才 break）
            # hotReload=True：会话落盘到 state/itchat.pkl，重启容器无需重新扫码
            while True:
                try:
                    itchat.auto_login(hotReload=True,
                                      statusStorageDir=str(self.pkl_file),
                                      qrCallback=self._qr_callback, loginCallback=self._login_callback,
                                      exitCallback=lambda: logger.warning("已退出登录"))
                    break
                except _QRRefreshRequested:
                    # itchat 的 login() 异常退出后 isLogging 仍为 True，必须复位才能重新登录
                    try: itchat.isLogging = False
                    except Exception: pass
                    continue
                except Exception:
                    logger.exception("登录失败，5 秒后重试")
                    try: itchat.isLogging = False
                    except Exception: pass
                    time.sleep(5)
            logger.info("消息监听已启动")
            self.tg_forwarder.start_poll(self._itchat, lambda: self._acl.get("groups", {}))
            self.lsposed.start(self._itchat, lambda: self._acl.get("groups", {}))
            # 公众号推文轮询（原来漏了启动调用，导致 WeRSS 推送完全不工作）
            self.werss.start(self._itchat, lambda: self._acl.get("groups", {}))
            self.cftc.register_handlers(self)
            itchat.run(blockThread=True)
        except Exception:
            logger.exception("itchat 监听器崩溃")

    def _resolve_group_name(self, group_id: str) -> str:
        if group_id in self._chat_names: return self._chat_names[group_id]
        try:
            room = self._itchat.search_chatrooms(userName=group_id) if self._itchat else None
            if not isinstance(room, dict): room = {}
            name = html.unescape(str(room.get("NickName") or group_id))
        except Exception: name = group_id
        self._chat_names[group_id] = name
        return name

    # ── CFTC 快捷方法 ────────────────────────────────────────────────

    def _cftc_find_latest(self, group_id: str) -> dict:
        return self.cftc.find_latest(group_id)

    def _cftc_upload_file(self, fp, name, storage="telegram"):
        return self.cftc.upload_file(fp, name, {
            "url": self.get("cftc_url", "https://cftc.lliic.com"),
            "username": self.get("cftc_username", ""),
            "password": self.get("cftc_password", ""),
        }, storage)

    def _cftc_short_url(self, url: str) -> str:
        """K-Vault: /file/xxx → /s/xxx 短链；其它图床原样返回。"""
        if not url:
            return ""
        try:
            from urllib.parse import urlparse, urlunparse
            p = urlparse(url)
            if "/file/" in p.path:
                short_path = p.path.replace("/file/", "/s/", 1)
                return urlunparse(p._replace(path=short_path))
        except Exception:
            pass
        return url

    def _make_qrcode(self, url: str) -> str:
        """生成链接二维码图片，返回临时文件路径；失败返回空串。"""
        if not url:
            return ""
        try:
            import uuid
            import qrcode
            img = qrcode.make(url)
            path = str(self.data_dir / ("qr_%s.png" % uuid.uuid4().hex))
            img.save(path)
            return path
        except Exception:
            logger.exception("生成二维码失败")
            return ""

    def _send_image(self, chat_id: str, file_path: str) -> None:
        if self._itchat is None:
            return
        try:
            self._itchat.send_image(file_path, toUserName=chat_id)
            logger.info("SEND IMAGE -> %s: %s", chat_id[:16], file_path)
        except Exception:
            logger.exception("send image to %s failed", chat_id[:16])

    # ── 启动/停止 ────────────────────────────────────────────────────

    def start(self) -> None:
        """启动机器人。"""
        logger.info("=" * 40)
        logger.info("WxPowerBot 启动中...")
        logger.info("数据目录: %s", self.data_dir)
        logger.info("=" * 40)
        self._ensure_itchat_running()
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            self.stop()

    def _ensure_itchat_running(self) -> None:
        """启动 itchat 线程，崩溃后自动重连。"""
        self._itchat_stop = threading.Event()
        self._thread = threading.Thread(target=self._run_itchat, name="wxpowerbot", daemon=True)
        self._thread.start()
        # 后台监控线程：检测 itchat 是否崩溃，自动重启
        def watchdog():
            while not self._itchat_stop.is_set():
                self._itchat_stop.wait(10)
                if self._thread and not self._thread.is_alive() and not self._itchat_stop.is_set():
                    logger.warning("itchat 线程已退出，30秒后自动重连...")
                    time.sleep(30)
                    # 清除旧会话
                    try:
                        itchat_pkl = self.state_dir / "itchat.pkl"
                        if itchat_pkl.exists():
                            itchat_pkl.unlink()
                    except Exception:
                        pass
                    # 重启
                    self._thread = threading.Thread(target=self._run_itchat, name="wxpowerbot", daemon=True)
                    self._thread.start()
                    logger.info("itchat 重连线程已启动")
            logger.info("watchdog 已停止")
        watchdog_thread = threading.Thread(target=watchdog, name="wxpowerbot-watchdog", daemon=True)
        watchdog_thread.start()
        logger.info("WxPowerBot 已启动 (看门狗已启用)")

    def stop(self) -> None:
        logger.info("WxPowerBot 停止中...")
        try:
            if self._itchat is not None: self._itchat.logout()
        except Exception: pass
        logger.info("WxPowerBot 已停止")