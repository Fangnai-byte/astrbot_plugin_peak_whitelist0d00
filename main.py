"""准入名单（astrbot_plugin_peak_whitelist0d00）

只让"名单里的群 / 名单里的人"触发机器人，没有任何时间限制。

和旧的 astrbot_plugin_peak_whitelist0d00 的区别：
  * 去掉了 time_windows / weekday_only —— 不再按星期和时段限制
  * 群聊、私聊分开管：群有群的名单，私聊可以单独设置
  * 加了 /准入 指令，能自己查"我在不在名单里、为什么被拦"

改配置：WebUI → 插件 → 准入名单 → 配置，改完重载插件（或重启 AstrBot）生效。
注意：白名单模式下列表留空 = 不限制（和 AstrBot 自带白名单一致），
      这种情况下启动时会打一条 WARNING 提醒。
"""

from __future__ import annotations

import re
import time

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.event.filter import EventMessageType
from astrbot.api.star import Context, Star, register

PLUGIN_NAME = "astrbot_plugin_peak_whitelist0d00"
PLUGIN_VERSION = "1.1.0"

# 自己的指令前缀：以它开头的消息永远放行（否则管理员自己也被拦住）
COMMAND_PREFIX = "准入"
_SELF_CMD = re.compile(r"^[/／!！.]?\s*" + COMMAND_PREFIX)

# 名单既支持列表，也支持 "123, 456、789" 这种手写字符串
_SPLIT = re.compile(r"[\s,，、;；|/]+")

_RECENT_MAX = 50


def _as_list(raw) -> list[str]:
    """把配置项统一成去空的字符串列表。"""
    if raw is None:
        return []
    if isinstance(raw, (str, int, float)):
        raw = _SPLIT.split(str(raw))
    out: list[str] = []
    for item in raw:
        text = str(item).strip()
        if text and text not in out:
            out.append(text)
    return out


def _as_bool(raw, default: bool = False) -> bool:
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    return str(raw).strip().lower() in ("1", "true", "yes", "on", "是", "开", "真")


def _as_mode(raw, allowed: tuple[str, ...], default: str) -> str:
    text = str(raw or "").strip().lower()
    return text if text in allowed else default


@register(
    PLUGIN_NAME,
    "Fangnai-byte",
    "准入名单：只让名单里的群/人触发机器人（无时间限制）",
    PLUGIN_VERSION,
)
class Allowlist(Star):
    """准入名单"""

    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        self.started_at = time.time()
        self.blocked_count = 0
        self.blocked_recent: list[str] = []
        self._warn_if_open()

    # ---------------------------------------------------------------- 配置
    @property
    def enabled(self) -> bool:
        return _as_bool(self.config.get("enable"), True)

    @property
    def block_scope(self) -> str:
        """wake=只拦会唤醒机器人的消息；all=群里什么都拦。"""
        return _as_mode(self.config.get("block_scope"), ("wake", "all"), "wake")

    @property
    def group_mode(self) -> str:
        return _as_mode(self.config.get("group_mode"), ("off", "whitelist", "blacklist"), "whitelist")

    @property
    def group_whitelist(self) -> list[str]:
        return _as_list(self.config.get("group_whitelist"))

    @property
    def group_blacklist(self) -> list[str]:
        return _as_list(self.config.get("group_blacklist"))

    @property
    def user_mode(self) -> str:
        return _as_mode(self.config.get("user_mode"), ("off", "whitelist", "blacklist"), "whitelist")

    @property
    def group_check_user(self) -> bool:
        """群聊里要不要也按用户名单筛人。默认关 = 群只看群名单，人名单只管私聊。"""
        return _as_bool(self.config.get("group_check_user"), False)

    @property
    def user_whitelist(self) -> list[str]:
        return _as_list(self.config.get("user_whitelist"))

    @property
    def user_blacklist(self) -> list[str]:
        return _as_list(self.config.get("user_blacklist"))

    @property
    def private_mode(self) -> str:
        """follow=私聊沿用用户名单；allow_all=私聊不查；deny=私聊一律不理。"""
        return _as_mode(self.config.get("private_mode"), ("follow", "allow_all", "deny"), "follow")

    @property
    def admin_exempt(self) -> bool:
        return _as_bool(self.config.get("admin_exempt"), True)

    @property
    def log_blocked(self) -> bool:
        return _as_bool(self.config.get("log_blocked"), True)

    @property
    def notice_blocked(self) -> bool:
        return _as_bool(self.config.get("notice_blocked"), False)

    @property
    def dry_run(self) -> bool:
        """演习模式：只记日志，不真的拦（用来先看会拦到谁）。"""
        return _as_bool(self.config.get("dry_run"), False)

    def _warn_if_open(self) -> None:
        """白名单是空的时候提醒一句，免得以为已经生效了。"""
        try:
            if not self.enabled:
                logger.info(f"[{PLUGIN_NAME}] 总开关是关的，当前不拦截任何消息。")
                return
            if self.group_mode == "whitelist" and not self.group_whitelist:
                logger.warning(f"[{PLUGIN_NAME}] group_whitelist 是空的 → 群聊白名单等于没生效（空名单=不限制）")
            if self.private_mode == "follow" and self.user_mode == "whitelist" and not self.user_whitelist:
                logger.warning(f"[{PLUGIN_NAME}] user_whitelist 是空的 → 私聊白名单等于没生效（空名单=不限制）")
            if self.group_check_user and self.user_mode == "whitelist" and not self.user_whitelist:
                logger.warning(f"[{PLUGIN_NAME}] group_check_user 开着但 user_whitelist 是空的 → 群里也不会限制人")
        except Exception as exc:  # 配置读不动也不能把插件拖死
            logger.error(f"[{PLUGIN_NAME}] 读配置出错：{exc}")

    # ---------------------------------------------------------------- 判定
    def _decide(self, event: AstrMessageEvent, kind: str) -> tuple[bool, str]:
        """返回 (是否放行, 拦截原因)。kind 取 group / private。"""
        if _SELF_CMD.match((event.message_str or "").strip()):
            return True, ""
        return self._verdict(
            uid=str(event.get_sender_id() or "").strip(),
            gid=str(event.get_group_id() or "").strip(),
            kind=kind,
            role=event.role or "",
        )

    def _verdict(self, uid: str, gid: str, kind: str, role: str = "member") -> tuple[bool, str]:
        """纯判定：群只看「群名单」；「用户名单」默认只管私聊（group_check_user 打开时群聊才查）。"""
        if self.admin_exempt and role == "admin":
            return True, ""

        # 私聊总策略
        if kind == "private":
            mode = self.private_mode
            if mode == "allow_all":
                return True, ""
            if mode == "deny":
                return False, "私聊已关闭"

        # 用户黑名单：群聊、私聊都先看它（这是"讨厌的人一律不理"，跟白名单不是一回事）
        if uid and uid in self.user_blacklist:
            return False, f"用户在黑名单 {uid}"

        # 群名单
        if kind == "group":
            if self.group_mode == "blacklist" and gid in self.group_blacklist:
                return False, f"群在黑名单 {gid}"
            if self.group_mode == "whitelist":
                wl = self.group_whitelist
                if wl and gid not in wl:
                    return False, f"群不在白名单 {gid}"

        # 用户名单：默认只管私聊
        if kind == "private" or self.group_check_user:
            if self.user_mode == "whitelist":
                wl = self.user_whitelist
                if wl and uid not in wl:
                    return False, f"用户不在白名单 {uid}"

        return True, ""

    def _record(self, event: AstrMessageEvent, reason: str) -> None:
        self.blocked_count += 1
        gid = str(event.get_group_id() or "私聊")
        uid = str(event.get_sender_id() or "?")
        text = (event.message_str or "").replace("\n", " ").strip()[:30]
        line = f"{time.strftime('%m-%d %H:%M:%S')} [{gid}] {uid} {reason} | {text}"
        self.blocked_recent.append(line)
        del self.blocked_recent[: -_RECENT_MAX]
        if self.log_blocked:
            tag = "会拦截(演习)" if self.dry_run else "已拦截"
            logger.info(f"[{PLUGIN_NAME}] {tag}：{line}")

    async def _maybe_notice(self, event: AstrMessageEvent, reason: str) -> None:
        if not self.notice_blocked:
            return
        try:
            await event.send(event.plain_result(f"（{reason}，这次不回应）"))
        except Exception:
            logger.debug(f"[{PLUGIN_NAME}] 拦截提示没发出去：{reason}")

    # ---------------------------------------------------------------- 挂钩
    @filter.event_message_type(EventMessageType.GROUP_MESSAGE)
    async def check_group(self, event: AstrMessageEvent):
        """群聊准入"""
        try:
            if not self.enabled:
                return
            # 只拦"会唤醒机器人"的消息，普通聊天照常留给统计/记录类插件
            if self.block_scope == "wake" and not event.is_at_or_wake_command:
                return
            allow, reason = self._decide(event, "group")
            if allow:
                return
            self._record(event, reason)
            if self.dry_run:
                return
            await self._maybe_notice(event, reason)
            event.stop_event()
        except Exception as exc:
            logger.error(f"[{PLUGIN_NAME}] 群聊判定异常，已放行：{exc}")

    @filter.event_message_type(EventMessageType.PRIVATE_MESSAGE)
    async def check_private(self, event: AstrMessageEvent):
        """私聊准入"""
        try:
            if not self.enabled:
                return
            allow, reason = self._decide(event, "private")
            if allow:
                return
            self._record(event, reason)
            if self.dry_run:
                return
            await self._maybe_notice(event, reason)
            event.stop_event()
        except Exception as exc:
            logger.error(f"[{PLUGIN_NAME}] 私聊判定异常，已放行：{exc}")

    # ---------------------------------------------------------------- 指令
    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command(COMMAND_PREFIX)
    async def cmd_allowlist(self, event: AstrMessageEvent, arg: str = ""):
        """查看状态 / 查自己 / 试算判定 / 查记录"""
        arg = (arg or "").strip().lower()
        tokens = arg.split()
        head = tokens[0] if tokens else ""
        if arg in ("我", "me", "who"):
            yield event.plain_result(self._whoami(event))
        elif head in ("试", "test", "模拟"):
            if len(tokens) < 2:
                yield event.plain_result(
                    f"用法：/{COMMAND_PREFIX} 试 <QQ号> [群号]\n不给群号就按私聊算。例：/{COMMAND_PREFIX} 试 2559826254 748791823"
                )
                return
            uid = tokens[1]
            gid = tokens[2] if len(tokens) > 2 else ""
            kind = "group" if gid else "private"
            allow, reason = self._verdict(uid, gid, kind, "member")
            where = f"群 {gid}" if gid else "私聊"
            if allow:
                yield event.plain_result(f"试算：{where} 里的 {uid} → ✅ 放行")
            else:
                yield event.plain_result(f"试算：{where} 里的 {uid} → ⛔ 拦截（{reason}）")
        elif arg in ("最近", "记录", "log"):
            if not self.blocked_recent:
                yield event.plain_result("暂时没有拦截记录。")
            else:
                yield event.plain_result("最近拦截（新的在下面）：\n" + "\n".join(self.blocked_recent[-15:]))
        elif arg in ("清空", "clear"):
            self.blocked_count = 0
            self.blocked_recent.clear()
            yield event.plain_result("拦截记录已清空。")
        else:
            yield event.plain_result(self._status_text())

    @filter.command(COMMAND_PREFIX + "帮助")
    async def cmd_allowlist_help(self, event: AstrMessageEvent):
        yield event.plain_result(
            f"【{COMMAND_PREFIX}名单】用法：\n"
            f"/{COMMAND_PREFIX}              查看当前规则和拦截统计\n"
            f"/{COMMAND_PREFIX} 我           查看我在不在名单里、为什么被拦\n"
            f"/{COMMAND_PREFIX} 试 <QQ> [群]  试算某个号在某个群/私聊里会不会被拦\n"
            f"/{COMMAND_PREFIX} 最近         看最近 15 条拦截记录\n"
            f"/{COMMAND_PREFIX} 清空         清空统计和记录\n"
            "管理在 WebUI → 插件 → 准入名单 → 配置。"
        )

    def _whoami(self, event: AstrMessageEvent) -> str:
        kind = "group" if event.get_group_id() else "private"
        allow, reason = self._decide(event, kind)
        uid = event.get_sender_id() or "?"
        where = f"群 {event.get_group_id()}" if kind == "group" else "私聊"
        head = f"你在：{where}\n你的 QQ：{uid}\n身份：{event.role or 'member'}\n"
        if allow:
            return head + "结果：✅ 放行（在名单里，或者规则没限制你）"
        return head + f"结果：⛔ 会被拦截 —— {reason}"

    def _status_text(self) -> str:
        alive = time.time() - self.started_at
        group_names = {
            "off": "不看群（全部群都能用）",
            "whitelist": "白名单",
            "blacklist": "黑名单",
        }[self.group_mode]
        user_names = {
            "off": "不看人（谁都能用）",
            "whitelist": "白名单",
            "blacklist": "黑名单",
        }[self.user_mode]
        private_names = {
            "follow": "沿用用户名单",
            "allow_all": "不限制",
            "deny": "一律不理",
        }[self.private_mode]

        def join(items: list[str]) -> str:
            return "、".join(items) if items else "（空 = 不限制）"

        lines = [
            f"【准入名单】v{PLUGIN_VERSION}",
            f"总开关：{'开' if self.enabled else '关'}",
            f"拦截范围：{'只拦会唤醒机器人的消息' if self.block_scope == 'wake' else '群里所有消息都拦'}"
            + ("　⚠️ 演习模式：只记不拦" if self.dry_run else ""),
            f"群聊：{group_names}｜{len(self.group_whitelist)} 个：{join(self.group_whitelist)}",
            f"　└ 群里要不要也查用户名单：{'查' if self.group_check_user else '不查（群名单里的群，谁 @ 都能用）'}",
            f"群黑名单：{join(self.group_blacklist)}",
            f"私聊：{private_names}",
            f"　└ 私聊用户{user_names}｜{len(self.user_whitelist)} 个：{join(self.user_whitelist)}",
            f"用户黑名单（群+私聊都拦）：{join(self.user_blacklist)}",
            f"管理员免除：{'是' if self.admin_exempt else '否'}",
            f"本次运行已拦 {self.blocked_count} 条，已运行 {alive / 3600:.1f} 小时",
            f"用法：/{COMMAND_PREFIX} 我 ｜ /{COMMAND_PREFIX} 试 <QQ> [群] ｜ /{COMMAND_PREFIX} 最近 ｜ /{COMMAND_PREFIX} 清空",
        ]
        return "\n".join(lines)

    async def terminate(self):
        logger.info(f"[{PLUGIN_NAME}] 已卸载（本次共拦截 {self.blocked_count} 条）。")
