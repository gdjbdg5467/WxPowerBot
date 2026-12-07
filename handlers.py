"""
WxPowerBot — 群聊命令处理器
"""

import json
import logging
import time
import urllib.request
from douyin import (DEFAULT_API_URL, compress_video_for_wechat, download_video,
                    extract_douyin_url, format_video_caption, format_video_info, parse_video)
from typing import Any, Dict, List, Optional
from urllib.parse import quote as _urlquote

logger = logging.getLogger("WxPowerBot.handlers")


def _video_send_ok(value) -> bool:
    """判断 itchat.send_video 返回的 ReturnValue 是否成功。"""
    if value is None or value is False:
        return False
    if isinstance(value, dict):
        return (value.get("BaseResponse") or {}).get("Ret", 0) == 0
    return True


class CommandHandlers:
    """命令处理器 Mixin，需要绑定到 WxPowerBot 实例使用。"""

    # ── ACL 命令 ──────────────────────────────────────────────────────

    def handle_acl_command(self, text: str, *, sender: str, sender_id: str, chat_id: str, group_name: str) -> bool:
        parts = (text or "").strip().split()
        if not parts:
            return False
        cmd = parts[0].lower()
        if self._itchat is None:
            return True

        with self._acl_lock:
            group = self._group_acl(chat_id, group_name)
            self._remember_member(group, sender_id, nick=sender, display=sender)

        if self._is_group_authorize_command(text):
            with self._acl_lock:
                group = self._group_acl(chat_id, group_name)
                if not group.get("authorized"):
                    group["authorized"] = True
                    group["initial_admin_uid"] = sender_id
                    _add_unique = lambda s, v: (s.append(v) if v and v not in s else None)
                    _add_unique(group.setdefault("admins", []), sender_id)
                    group["updated_at"] = int(time.time())
                    self._save_acl()
                    try:
                        self._refresh_group_members(chat_id, group_name)
                    except Exception:
                        pass
                    self._send_text(chat_id, f"本群已授权成功。\n管理员：{sender}")
                    try:
                        self._auto_add_tg_fwd_group(chat_id, group_name)
                    except Exception:
                        pass
                    return True
                if self._is_group_admin(group, sender, sender_id):
                    if group.get("restored_from_group_id"):
                        return True
                    self._send_text(chat_id, "本群已授权，无需重复授权。")
                    return True
                group["initial_admin_uid"] = sender_id
                _add_unique = lambda s, v: (s.append(v) if v and v not in s else None)
                _add_unique(group.setdefault("admins", []), sender_id)
                group.pop("restored_from_group_id", None)
                group["updated_at"] = int(time.time())
                self._save_acl()
                try:
                    self._refresh_group_members(chat_id, group_name)
                except Exception:
                    pass
                self._send_text(chat_id, f"本群已授权成功。\n管理员：{sender}")
                return True

        if self._is_group_deauthorize_command(text):
            with self._acl_lock:
                group = self._group_acl(chat_id, group_name)
                if not group.get("authorized"):
                    self._send_text(chat_id, "本群尚未授权，无需关闭。")
                    return True
                if not self._is_group_admin(group, sender, sender_id):
                    self._send_text(chat_id, "你没有权限关闭本群的授权。")
                    return True
                group["authorized"] = False
                group["updated_at"] = int(time.time())
                self._save_acl()
            self._send_text(chat_id, "本群已关闭授权，机器人将不再响应群消息。\n如需重新开启，请发送：@机器人 开启授权")
            return True

        # ACL 管理命令
        aliases = {
            "/allow", "allow", "授权", "添加权限", "加权限",
            "/deny", "deny", "取消授权", "移除权限", "删权限",
            "/admin", "admin", "设管理员", "添加管理员", "管理员",
            "/unadmin", "unadmin", "取消管理员", "移除管理员",
            "/acl", "acl", "权限列表", "名单",
            "/refresh", "refresh", "刷新成员", "刷新群成员",
        }
        if cmd not in aliases:
            chinese_prefixes = [
                "取消管理员", "移除管理员", "取消授权", "移除权限",
                "添加管理员", "设管理员", "添加权限", "加权限", "删权限", "管理员", "授权",
            ]
            for prefix in chinese_prefixes:
                if cmd.startswith(prefix) and cmd != prefix:
                    target = cmd[len(prefix):].strip()
                    if target:
                        cmd = prefix
                        parts = [prefix, target]
                        break
            else:
                return False

        with self._acl_lock:
            group = self._group_acl(chat_id, group_name)
            authorized = bool(group.get("authorized"))
            is_admin = self._is_group_admin(group, sender, sender_id)
        if not authorized:
            self._send_text(chat_id, "当前群尚未授权。请发送：@机器人 开启授权 或 授权此群聊")
            return True
        if not is_admin:
            self._send_text(chat_id, "你没有权限管理本群机器人。")
            return True
        if cmd in {"/acl", "acl", "权限列表", "名单"}:
            self._send_text(chat_id, self._format_acl(chat_id, group_name))
            return True
        if cmd in {"/refresh", "refresh", "刷新成员", "刷新群成员"}:
            count = self._refresh_group_members(chat_id, group_name)
            self._send_text(chat_id, f"成员列表已刷新。\n当前缓存成员数：{count}")
            return True
        if len(parts) < 2:
            self._send_text(chat_id, "格式：授权/取消授权/设管理员/取消管理员 昵称或UID")
            return True
        target_name = " ".join(parts[1:]).strip()
        target_uid, err = self._find_member_uid(chat_id, group_name, target_name)
        if err:
            self._send_text(chat_id, err)
            return True
        with self._acl_lock:
            group = self._group_acl(chat_id, group_name)
            label = self._member_display(group, target_uid, target_name)
            if cmd in {"/allow", "allow", "授权", "添加权限", "加权限"}:
                _add_unique(group.setdefault("allowed_users", []), target_uid)
                action = "已授权"
            elif cmd in {"/deny", "deny", "取消授权", "移除权限", "删权限"}:
                if target_uid in group.get("admins", []):
                    self._send_text(chat_id, "不能用取消授权命令移除管理员。")
                    return True
                group.setdefault("allowed_users", [])[:] = [u for u in group.get("allowed_users", []) if u != target_uid]
                action = "已取消授权"
            elif cmd in {"/admin", "admin", "设管理员", "添加管理员", "管理员"}:
                _add_unique(group.setdefault("admins", []), target_uid)
                action = "已设为管理员"
            else:
                if target_uid == group.get("owner_uid") or target_uid == group.get("initial_admin_uid"):
                    self._send_text(chat_id, "不能移除群主或初始管理员。")
                    return True
                group.setdefault("admins", [])[:] = [u for u in group.get("admins", []) if u != target_uid]
                action = "已取消管理员"
            group["updated_at"] = int(time.time())
            self._save_acl()
        self._send_text(chat_id, f"{action}：{label}")
        return True

    # ── PanSou 盘搜 ──────────────────────────────────────────────────

    PANSOU_ALLOWED_TYPES = {"quark", "115", "baidu", "uc", "magnet"}
    PANSOU_SOURCE_LABELS = {
        "quark": "夸克网盘", "115": "115网盘", "baidu": "百度网盘",
        "uc": "UC网盘", "magnet": "磁力链接",
        "aliyun": "阿里云盘", "tianyi": "天翼云盘", "xunlei": "迅雷云盘",
        "guangya": "光亚网盘", "mobile": "移动云盘", "unknown": "其他",
    }

    def _is_pansou_command(self, text: str) -> Optional[str]:
        if not text:
            return None
        s = text.strip()
        if s.startswith("搜索"):
            kw = s[2:].strip()
            return kw if kw else None
        if s.startswith("搜 "):
            return s[3:].strip() or None
        if s.startswith("搜"):
            kw = s[2:].strip() if len(s) > 2 else ""
            return kw if kw else None
        return None

    def _pansou_is_enabled(self, group_id: str) -> bool:
        with self._acl_lock:
            return self._group_acl(group_id, "").get("pansou_enabled", True)

    def handle_pansou_search(self, text: str, group_id: str, group_name: str, sender: str = "", sender_id: str = "") -> Optional[bool]:
        keyword = self._is_pansou_command(text)
        if keyword is None:
            return None
        if self._itchat is None:
            return True
        if not self._pansou_is_enabled(group_id):
            return None
        with self._acl_lock:
            group = self._group_acl(group_id, group_name)
            if not group.get("authorized"):
                self._send_text(group_id, "本群尚未开启授权，请先发送：开启授权")
                return True
            if not sender_id and not sender:
                self._send_text(group_id, "无法识别发送者身份。")
                return True
            if not self._is_group_admin(group, sender, sender_id) and sender_id not in group.get("allowed_users", []):
                if self.get("allowed_users", []) and (sender in self.get("allowed_users", []) or sender_id in self.get("allowed_users", [])):
                    pass
                else:
                    self._send_text(group_id, "你没有使用盘搜的权限。请联系管理员为你授权。")
                    return True
        pansou_api = self.get("pansou_api", "")
        if not pansou_api:
            self._send_text(group_id, "盘搜 API 未配置。")
            return True
        try:
            url = f"{pansou_api}?kw={_urlquote(keyword)}&page=1&size=400"
            req = urllib.request.Request(url, headers={"User-Agent": "WxPowerBot/1.0"})
            with urllib.request.urlopen(req, timeout=15) as resp:
                raw = json.loads(resp.read().decode("utf-8"), strict=False)
            merged = raw.get("data", {}).get("merged_by_type", {})
            # 允许通过 config.json 的 pansou_types 覆盖白名单（逗号分隔），默认保持原 5 类
            allowed = self.PANSOU_ALLOWED_TYPES
            custom_types = self.get("pansou_types", "")
            if isinstance(custom_types, str) and custom_types.strip():
                allowed = {t.strip().lower() for t in custom_types.replace("，", ",").split(",") if t.strip()}
            elif isinstance(custom_types, (list, tuple, set)) and custom_types:
                allowed = {str(t).strip().lower() for t in custom_types if str(t).strip()}
            results = []
            for src_type, items in merged.items():
                if str(src_type).lower() not in allowed:
                    continue
                for item in items[:5]:
                    url_str = item.get("url", "")
                    pw = item.get("password", "")
                    if pw:
                        url_str = f"{url_str} 密码:{pw}"
                    results.append({
                        "source": str(src_type).lower(),
                        "note": item.get("note", ""),
                        "url_str": url_str,
                        "datetime": item.get("datetime", ""),
                    })
            results.sort(key=lambda x: x.get("datetime", ""), reverse=True)
            self._send_pansou_results(keyword, results, group_id)
        except Exception as e:
            logger.exception("PanSou API error")
            self._send_text(group_id, f"[盘搜] API 请求失败: {e}")
        return True

    def _send_pansou_results(self, keyword: str, results: List[Dict[str, Any]], group_id: str) -> None:
        if not results:
            self._send_text(group_id, f"🔍 搜索「{keyword}」没找到匹配的资源")
            return
        grouped = {}
        for r in results:
            grouped.setdefault(r["source"], []).append(r)
        self._send_text(group_id, f"🔍 搜索「{keyword}」共 {len(results)} 条结果")
        for src_type, items in grouped.items():
            label = self.PANSOU_SOURCE_LABELS.get(src_type, src_type)
            lines = [f"━━━ {label} ━━━"]
            for i, item in enumerate(items[:5], 1):
                lines.append(f"{i}. {item['note']}")
                lines.append(f"   📎 {item['url_str']}")
            self._send_text(group_id, "\n".join(lines))

    def handle_pansou_toggle_command(self, text: str, *, group_id: str, group_name: str, sender: str, sender_id: str) -> bool:
        s = (text or "").strip().lower()
        c = s.replace(" ", "")
        if c not in ("开启盘搜", "关闭盘搜"):
            return False
        if self._itchat is None:
            return True
        with self._acl_lock:
            group = self._group_acl(group_id, group_name)
            self._remember_member(group, sender_id, nick=sender, display=sender)
            if not group.get("authorized"):
                self._send_text(group_id, "本群尚未开启，请先发送：开启授权"); return True
            if not self._is_group_admin(group, sender, sender_id):
                self._send_text(group_id, "你没有权限管理盘搜。"); return True
            en = c == "开启盘搜"
            group["pansou_enabled"] = en
            group["updated_at"] = int(time.time())
            self._save_acl()
        self._send_text(group_id, f"✅ 盘搜{'已开启' if en else '已关闭'}")
        return True

    # ── TG 转发开关 ──────────────────────────────────────────────────

    def handle_tg_fwd_toggle_command(self, compact: str, *, group_id: str, group_name: str, sender: str, sender_id: str) -> bool:
        if compact not in ("开启转发", "关闭转发", "开启tg转发", "关闭tg转发"):
            return False
        if self._itchat is None:
            return True
        with self._acl_lock:
            group = self._group_acl(group_id, group_name)
            self._remember_member(group, sender_id, nick=sender, display=sender)
            if not group.get("authorized"):
                self._send_text(group_id, "本群尚未开启，请先发送：开启授权"); return True
            if not self._is_group_admin(group, sender, sender_id):
                self._send_text(group_id, "你没有权限管理转发。"); return True
        en = compact in ("开启转发", "开启tg转发")
        gs = self.tg_fwd_dir / "group_state.json"
        st = {}
        if gs.exists():
            try: st = json.loads(gs.read_text())
            except Exception: pass
        st[group_id] = {"enabled": en, "updated_at": int(time.time())}
        gs.write_text(json.dumps(st, ensure_ascii=False, indent=2))
        self._send_text(group_id, f"✅ TG 转发{'已开启' if en else '已关闭'}")
        return True

    def auto_add_tg_fwd_group(self, group_id: str, group_name: str) -> None:
        cfg_file = self.tg_fwd_dir / "config.json"
        if not cfg_file.exists():
            return
        try:
            cfg = json.loads(cfg_file.read_text())
        except Exception:
            return
        changed = False
        for rule in cfg.get("forward_rules", []):
            groups = rule.get("wechat_groups", [])
            if group_id not in groups:
                groups.append(group_id)
                changed = True
        if changed:
            cfg_file.write_text(json.dumps(cfg, ensure_ascii=False, indent=2))
        gs = self.tg_fwd_dir / "group_state.json"
        st = {}
        if gs.exists():
            try: st = json.loads(gs.read_text())
            except Exception: pass
        entry = st.setdefault(group_id, {})
        if not entry.get("enabled"):
            entry["enabled"] = True
            entry["updated_at"] = int(time.time())
            gs.write_text(json.dumps(st, ensure_ascii=False, indent=2))
        logger.info("TG forward: auto-added %s (%s)", group_name, group_id[:16])

    # ── CFTC 上传 ────────────────────────────────────────────────────

    def handle_cftc_toggle_command(self, compact: str, *, group_id: str, group_name: str, sender: str, sender_id: str) -> bool:
        compact = compact.strip()
        if compact not in {"开启上传", "关闭上传"}:
            return False
        if self._itchat is None:
            return True
        with self._acl_lock:
            group = self._group_acl(group_id, group_name)
            self._remember_member(group, sender_id, nick=sender, display=sender)
            if not group.get("authorized"):
                self._send_text(group_id, "当前群尚未授权。请发送：@机器人 开启授权"); return True
            if not self._is_group_admin(group, sender, sender_id):
                self._send_text(group_id, "你没有权限。"); return True
            en = compact == "开启上传"
            group["cftc_enabled"] = en
            group["updated_at"] = int(time.time())
            self._save_acl()
        self._send_text(group_id, f"✅ 图床上传已{'开启' if en else '关闭'}")
        return True

    def handle_cftc_upload_command(self, text: str, *, group_id: str, group_name: str, sender: str, sender_id: str) -> bool:
        s = text.strip().lower().replace(" ", "")
        if s != "上传" and not s.startswith("上传"):
            return False
        if self._itchat is None:
            return True
        with self._acl_lock:
            group = self._group_acl(group_id, group_name)
            if not group.get("authorized"):
                self._send_text(group_id, "当前群尚未授权。"); return True
            if not group.get("cftc_enabled", True):
                self._send_text(group_id, "本群图床上传已关闭。"); return True
            if not self._can_use_group(group_id, group_name, sender, sender_id):
                return True
        parts = text.strip().split()
        storage_type = parts[-1].strip().lower() if len(parts) >= 2 and parts[-1].strip().lower() in ("telegram", "r2") else "telegram"
        media = self._cftc_find_latest(group_id)
        if not media:
            self._send_text(group_id, "没有找到可上传的媒体文件。请先发送图片/文件到群聊。"); return True
        fp = media["path"]
        if not fp.exists():
            self._send_text(group_id, "媒体文件已过期，请重新发送。"); return True
        self._send_text(group_id, f"⏫ 正在上传 {media['name']} 到图床...")
        url = self._cftc_upload_file(fp, media["name"], storage_type)
        if not url:
            self._send_text(group_id, "上传失败，请重试。")
            return True

        # 生成短链（K-Vault: /file/xxx → /s/xxx）与二维码
        short_url = self._cftc_short_url(url)
        qr_path = self._make_qrcode(short_url or url)
        # 先发二维码图片，再发格式化文字
        if qr_path:
            try:
                self._send_image(group_id, qr_path)
            except Exception:
                logger.exception("cftc send qrcode failed")
            finally:
                import os
                try:
                    os.remove(qr_path)
                except Exception:
                    pass
        shown = short_url or url
        self._send_text(
            group_id,
            "✅ 文件上传成功\n\n"
            "📝 图床直链：\n" + shown + "\n\n"
            "🔍 扫描上方二维码快速访问",
        )
        return True

    # ── LSPosed 模块更新 ─────────────────────────────────────────────

    def handle_lsposed_text_command(self, text: str, *, group_id: str, group_name: str, sender: str, sender_id: str) -> bool:
        s = text.strip().lower().replace(" ", "")
        if s not in {"开启更新", "关闭更新", "模块更新状态"}:
            return False
        if self._itchat is None:
            return True
        with self._acl_lock:
            group = self._group_acl(group_id, group_name)
            self._remember_member(group, sender_id, nick=sender, display=sender)
            if not group.get("authorized"):
                self._send_text(group_id, "当前群尚未授权。"); return True
            if not self._is_group_admin(group, sender, sender_id):
                self._send_text(group_id, "你没有权限。"); return True
        if s == "开启更新":
            with self._acl_lock:
                group = self._group_acl(group_id, group_name)
                group["lsposed_enabled"] = True
                group["updated_at"] = int(time.time())
                self._save_acl()
            self._send_text(group_id, "✅ 模块更新已开启"); return True
        if s == "关闭更新":
            with self._acl_lock:
                group = self._group_acl(group_id, group_name)
                group["lsposed_enabled"] = False
                group["updated_at"] = int(time.time())
                self._save_acl()
            self._send_text(group_id, "✅ 模块更新已关闭"); return True
        if s == "模块更新状态":
            cfg = self._lsposed_load_config()
            state = self._lsposed_load_state()
            with self._acl_lock:
                group = self._group_acl(group_id, group_name)
                en = "🟢 已开启" if group.get("lsposed_enabled") else "🔴 已关闭"
            self._send_text(group_id, f"模块更新：{en}\n已跟踪：{len(state.get('modules', {}))} 个模块\n自定义仓库：{len(cfg.get('custom_repos', []))} 个")
            return True
        return False

    # ── WeRSS 公众号推文 ─────────────────────────────────────────────

    def handle_werss_text_command(self, text: str, *, group_id: str, group_name: str, sender: str, sender_id: str) -> bool:
        s = text.strip().lower().replace(" ", "")
        if s not in {"开启推文", "关闭推文"}:
            return False
        if self._itchat is None:
            return True
        with self._acl_lock:
            group = self._group_acl(group_id, group_name)
            self._remember_member(group, sender_id, nick=sender, display=sender)
            if not group.get("authorized"):
                self._send_text(group_id, "当前群尚未授权。"); return True
            if not self._is_group_admin(group, sender, sender_id):
                self._send_text(group_id, "你没有权限。"); return True
        if s == "开启推文":
            with self._acl_lock:
                group = self._group_acl(group_id, group_name)
                group["werss_enabled"] = True
                group["updated_at"] = int(time.time())
                self._save_acl()
            self._send_text(group_id, "✅ 公众号推文推送已开启"); return True
        if s == "关闭推文":
            with self._acl_lock:
                group = self._group_acl(group_id, group_name)
                group["werss_enabled"] = False
                group["updated_at"] = int(time.time())
                self._save_acl()
            self._send_text(group_id, "✅ 公众号推文推送已关闭"); return True
        return False

    # ── GID 迁移 ────────────────────────────────────────────────────

    def _handle_custom_command(self, text: str, *, group_id: str, group_name: str, sender: str, sender_id: str) -> bool:
        """自定义指令处理：在 ACL 中定义，支持三级权限。"""
        s = (text or "").strip()
        if not s or self._itchat is None:
            return False
        with self._acl_lock:
            group = self._group_acl(group_id, group_name)
            cmds = group.get("custom_commands", {}) or {}
            if not cmds:
                return False
            # 检查触发词（支持前缀匹配和精确匹配）
            matched = None
            for trigger, cfg in cmds.items():
                if not isinstance(cfg, dict):
                    continue
                if s.lower() == trigger.lower():
                    matched = (trigger, cfg)
                    break
            if not matched:
                # 前缀匹配（如 trigger="查快递", s="查快递123456"）
                for trigger, cfg in cmds.items():
                    if not isinstance(cfg, dict):
                        continue
                    if s.lower().startswith(trigger.lower()):
                        matched = (trigger, cfg)
                        break
            if not matched:
                return False
            trigger, cfg = matched
            # 权限检查
            permission = cfg.get("permission", "admin")  # all / authorized / admin
            if permission == "admin":
                if not self._is_group_admin(group, sender, sender_id):
                    self._send_text(group_id, "你没有权限使用此指令。")
                    return True
            elif permission == "authorized":
                if not self._is_group_admin(group, sender, sender_id) and \
                   sender_id not in group.get("allowed_users", []):
                    self._send_text(group_id, "你没有权限使用此指令。")
                    return True
            # permission == "all": 所有人都可以用
            # 解析回复模板
            response = cfg.get("response", "")
            if not response:
                return True
            # 支持模板变量
            response = response.replace("{sender}", sender)
            response = response.replace("{group}", group.get("name", group_name))
            response = response.replace("{trigger}", trigger)
            # 如果带了额外的参数，替换 {args}
            args = s[len(trigger):].strip() if len(s) > len(trigger) else ""
            response = response.replace("{args}", args)
            self._send_text(group_id, response)
        return True

    def migrate_external_gid(self, old_gid: str, new_gid: str, group_name: str) -> None:
        try:
            cfg_file = self.tg_fwd_dir / "config.json"
            if cfg_file.exists():
                cfg = json.loads(cfg_file.read_text())
                changed = False
                for rule in cfg.get("forward_rules", []):
                    for i, gid in enumerate(rule.get("wechat_groups", [])):
                        if gid == old_gid:
                            rule["wechat_groups"][i] = new_gid
                            changed = True
                if changed:
                    cfg_file.write_text(json.dumps(cfg, ensure_ascii=False, indent=2))

            gs_file = self.tg_fwd_dir / "group_state.json"
            if gs_file.exists():
                gs = json.loads(gs_file.read_text())
                if old_gid in gs:
                    gs[new_gid] = gs.pop(old_gid)
                    gs_file.write_text(json.dumps(gs, ensure_ascii=False, indent=2))

            lsposed_cfg = self.data_dir / "lsposed" / "config.json"
            if lsposed_cfg.exists():
                lcfg = json.loads(lsposed_cfg.read_text())
                tg = lcfg.get("target_groups", [])
                changed = False
                for i, g in enumerate(tg):
                    if g == old_gid:
                        tg[i] = new_gid
                        changed = True
                if changed:
                    lcfg["target_groups"] = tg
                    lsposed_cfg.write_text(json.dumps(lcfg, ensure_ascii=False, indent=2))
        except Exception:
            logger.exception("GID migration error")

    # ── 抖音解析 ───────────────────────────────────────────────────

    def handle_douyin_toggle_command(self, compact: str, *, group_id: str, group_name: str, sender: str, sender_id: str) -> bool:
        if compact not in ("开启抖音解析", "关闭抖音解析"):
            return False
        if self._itchat is None:
            return True
        with self._acl_lock:
            group = self._group_acl(group_id, group_name)
            self._remember_member(group, sender_id, nick=sender, display=sender)
            if not group.get("authorized"):
                self._send_text(group_id, "本群尚未开启，请先发送：开启授权"); return True
            if not self._is_group_admin(group, sender, sender_id):
                self._send_text(group_id, "你没有权限管理抖音解析。"); return True
            en = compact == "开启抖音解析"
            group["douyin_enabled"] = en
            group["updated_at"] = int(time.time())
            self._save_acl()
        self._send_text(group_id, f"✅ 抖音解析已{'开启' if en else '关闭'}")
        return True

    def handle_douyin_parse(self, text: str, *, group_id: str, group_name: str, sender: str, sender_id: str) -> bool:
        """检测消息中的抖音链接并解析"""
        url = extract_douyin_url(text)
        if not url:
            return False
        if self._itchat is None:
            return True
        with self._acl_lock:
            group = self._group_acl(group_id, group_name)
            if not group.get("authorized"):
                return True
            if not group.get("douyin_enabled", True):
                return True
        self._send_text(group_id, "⏳ 正在解析下载抖音视频...")
        data = parse_video(
            url,
            self.get("douyin_api", "") or DEFAULT_API_URL,
            self.get("douyin_cookie", "") or "",
            api_key=self.get("douyin_api_key", "") or "",
        )
        if not data or data.get("_error"):
            self._send_text(group_id, format_video_info(data) or "❌ 抖音视频解析失败")
            return True

        ctype = data.get("type") or "video"
        # 图文/实况无法作为视频消息发送，回退文字信息
        if ctype in ("image", "live"):
            self._send_text(group_id, format_video_info(data) or "❌ 抖音内容解析失败")
            return True

        path, err = download_video(data)
        if not path:
            self._send_text(group_id, f"❌ 视频下载失败：{err}")
            return True

        # 大视频压缩到微信网页版可上传的体积，保证能发原生视频
        path, cerr = compress_video_for_wechat(path)
        if cerr:
            self._send_text(group_id, f"❌ {cerr}，改为发送文字信息\n" + (format_video_info(data) or ""))
            return True

        # 先发配文（标题/作者/时长/音乐，不带链接），视频放最后发
        caption = format_video_caption(data)
        if caption:
            self._send_text(group_id, caption)

        # 发送微信原生视频消息（Type=43，客户端可直接播放）——放在最后
        try:
            ret = self._itchat.send_video(path, toUserName=group_id)
            ok = _video_send_ok(ret)
            if ok:
                logger.info("SEND VIDEO -> %s", group_id[:16])
            else:
                logger.warning("send_video failed: %s", ret)
                # 配文已发出，失败时只补链接作为兜底，不重复标题等信息
                self._send_text(group_id, "❌ 视频发送失败，链接：\n" + (data.get("play_url") or format_video_info(data) or ""))
        except Exception:
            logger.exception("send_video exception")
            self._send_text(group_id, "❌ 视频发送异常，链接：\n" + (data.get("play_url") or format_video_info(data) or ""))
        finally:
            import os
            try:
                os.remove(path)
            except Exception:
                pass
        return True