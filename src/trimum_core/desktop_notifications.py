"""原生桌面通知（G2 第三片）：Core 直发待审批通知。

真源：`docs/architecture/gnome-integration-plan-v0.1.md`
- §4.4 通知由 Core（trmd）直接经 `org.freedesktop.Notifications` 发送，不经过 Bridge。
- §6 G2 步骤⑤：通知只提示及打开详情，不在通知按钮上直接批准高风险操作。
- §4.3 安全不变量：通知不显示密钥、完整提示词、敏感文件内容。

fail-safe 纪律：
- 无会话总线 / 发送失败 / 开关关闭 ⇒ 一律静默返回 False，绝不抛错。
- 通知失败只降可见性，不降安全边界，绝不把 confirm 变 allow/deny，
  不影响审批决策与 ApprovalStore 语义。
"""

from __future__ import annotations

import logging
import os
import re
from typing import Any, Callable, Optional

log = logging.getLogger(__name__)

APP_NAME = "Trimum"
NOTIFICATIONS_BUS_NAME = "org.freedesktop.Notifications"
NOTIFICATIONS_BUS_PATH = "/org/freedesktop/Notifications"
NOTIFICATIONS_IFACE = "org.freedesktop.Notifications"

#: 正文里 tool / risk 脱敏文本的最大长度（超出截断）。
MAX_FIELD_LEN = 80
#: approval_id 在自定义 hint 中的最大长度。
MAX_ID_LEN = 64
#: 通知自动消隐的默认时长（毫秒）；“有界”= 永不取无限/超时值。
DEFAULT_EXPIRE_MS = 10_000
#: 时长上限（毫秒）；超出边界或坏值静默回退默认。
MAX_EXPIRE_MS = 300_000

#: 开关：`TRIMUM_DESKTOP_NOTIFICATIONS=0` 关；默认开；坏值按开处理；只读一次。
ENV_SWITCH = "TRIMUM_DESKTOP_NOTIFICATIONS"
#: 消隐时长覆盖（毫秒）；解析顺序：显式参数 > env > 配置文件 > 默认。
ENV_EXPIRE_MS = "TRIMUM_DESKTOP_NOTIFICATION_EXPIRE_MS"
#: 配置文件点分键（见 config.py）；缺失 / 坏配置静默走默认。
CONFIG_KEY_EXPIRE_MS = "desktop.notifications.expire_ms"

#: 自定义 hint：携带 approval_id 供通知点击打开详情（正文按 §4.3 不得携带）。
HINT_APPROVAL_ID = "trimum.approval-id"

#: 传输签名：(app_name, replaces_id, icon_name, summary, body,
#:            actions, hints, expire_timeout_ms) -> Any
Transport = Callable[
    [str, int, str, str, str, list, dict, int],
    Any,
]

_switch_cached: Optional[bool] = None


def _sanitize(text: Any, limit: int = MAX_FIELD_LEN) -> str:
    """脱敏：去控制字符（含换行/制表/DEL）、空白归一、截断到 limit 字符。"""
    if text is None:
        return "unknown"
    s = "".join(ch for ch in str(text) if ch >= " " and ch != "\x7f")
    s = " ".join(s.split())
    if len(s) > limit:
        s = s[: limit - 1] + "…"
    return s or "unknown"


#: tool/risk token 的禁词子串（小写比较）：出现任一即不允许进入正文。
_FORBIDDEN_FIELD_SUBSTRINGS = (
    "secret",
    "token",
    "password",
    "passwd",
    "api_key",
    "apikey",
    "credential",
    "authorization",
    "bearer",
)
#: tool/risk 首个 token 白名单：首字符字母数字，其后字母数字加 `_.-`。
_FIELD_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")


def _sanitize_field(text: Any) -> str:
    """tool/risk 脱敏：只保留首个白名单 token，其余一律 "unknown"。

    去控制字符后按空白切分，只取第一个 token（无 token → "unknown"）；
    token 须全匹配 [A-Za-z0-9][A-Za-z0-9_.-]*（含 =、/、\\、: 等一律不合格），
    且小写后不含任一密钥类子串；不合格 → "unknown"；合格 token 截断到
    MAX_FIELD_LEN。
    """
    if text is None:
        return "unknown"
    s = "".join(ch for ch in str(text) if ch >= " " and ch != "\x7f")
    tokens = s.split()
    if not tokens:
        return "unknown"
    token = tokens[0]
    if _FIELD_TOKEN_RE.fullmatch(token) is None:
        return "unknown"
    lowered = token.lower()
    if any(sub in lowered for sub in _FORBIDDEN_FIELD_SUBSTRINGS):
        return "unknown"
    return token[:MAX_FIELD_LEN]


def build_approval_notification(
    approval_id: str,
    tool: str,
    risk_level: str,
) -> dict[str, Any]:
    """构造通知 payload（纯函数，无 IO）。

    正文只含 tool 与 risk 的脱敏文本；绝不包含 command/cwd/reason/agent_id
    原文（这些字段根本不进入本函数签名）。actions 只有 `default`
    （打开详情），禁止 approve/reject 动作（G2 步骤⑤）。approval_id 只进
    自定义 hint，供点击时打开详情。
    """
    safe_tool = _sanitize_field(tool)
    safe_risk = _sanitize_field(risk_level)
    safe_id = _sanitize(approval_id, MAX_ID_LEN)
    return {
        "summary": f"{APP_NAME}：有待审批操作",
        "body": f"tool: {safe_tool}; risk: {safe_risk}",
        "actions": ["default", "打开详情"],
        "hints": {
            "category": "security",
            HINT_APPROVAL_ID: safe_id,
        },
    }


def _notifications_enabled() -> bool:
    """开关：默认开；`TRIMUM_DESKTOP_NOTIFICATIONS=0` 关；坏值按开；只读一次。"""
    global _switch_cached
    if _switch_cached is None:
        raw = os.environ.get(ENV_SWITCH)
        _switch_cached = not (raw is not None and raw.strip().lower() == "0")
    return _switch_cached


def _reset_switch_cache() -> None:
    """测试专用：让开关下次从环境变量重读。"""
    global _switch_cached
    _switch_cached = None


def _config_expire_ms() -> Optional[Any]:
    """读配置文件时长键；缺失 / 坏配置 / 读失败 ⇒ None（走下一级）。"""
    try:
        from .config import Config

        return Config().get(CONFIG_KEY_EXPIRE_MS)
    except Exception:
        return None


def _expire_timeout_ms(explicit: Optional[int]) -> int:
    """时长解析：显式参数 > env > 配置文件 > 默认；结果有界。

    最高优先级“已出现”的候选决定结果：显式参数非 None 即已出现；env 变量
    已设置（哪怕空串）即已出现；配置键非 None 即已出现。已出现候选若解析
    为整数且 0<值<=MAX_EXPIRE_MS 用该值；已出现但 <=0、>MAX 或非整数一律
    直接返回 DEFAULT_EXPIRE_MS。只有候选缺失才落到下一级；全缺失返回默认。
    0 在 freedesktop 语义里是“永不过期”，与“有界”冲突，已出现的 0 一律
    视为坏值。
    """

    def _resolve(raw: Any) -> int:
        if isinstance(raw, bool) or isinstance(raw, float):
            return DEFAULT_EXPIRE_MS
        if isinstance(raw, int):
            value = raw
        elif isinstance(raw, str):
            try:
                value = int(raw)
            except ValueError:
                return DEFAULT_EXPIRE_MS
        else:
            return DEFAULT_EXPIRE_MS
        return value if 0 < value <= MAX_EXPIRE_MS else DEFAULT_EXPIRE_MS

    if explicit is not None:
        return _resolve(explicit)
    env_raw = os.environ.get(ENV_EXPIRE_MS)
    if env_raw is not None:
        return _resolve(env_raw)
    config_raw = _config_expire_ms()
    if config_raw is not None:
        return _resolve(config_raw)
    return DEFAULT_EXPIRE_MS


def _default_transport(
    app_name: str,
    replaces_id: int,
    icon_name: str,
    summary: str,
    body: str,
    actions: list,
    hints: dict,
    expire_timeout_ms: int,
) -> bool:
    """默认传输：Gio 会话总线调 `org.freedesktop.Notifications.Notify`。

    无会话总线 ⇒ 返回 False；调用失败抛 GLib.Error，由外层吞掉。
    call_sync 用 2 秒有界超时（非 -1）：通知守护无响应不拖慢审批调用链。
    """
    from gi.repository import GLib, Gio

    params = GLib.Variant(
        "(susssasa{sv}i)",
        (
            app_name,
            replaces_id,
            icon_name,
            summary,
            body,
            list(actions),
            {k: GLib.Variant("s", str(v)) for k, v in dict(hints).items()},
            int(expire_timeout_ms),
        ),
    )
    connection = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    if connection is None:
        return False
    connection.call_sync(
        NOTIFICATIONS_BUS_NAME,
        NOTIFICATIONS_BUS_PATH,
        NOTIFICATIONS_IFACE,
        "Notify",
        params,
        None,
        Gio.DBusCallFlags.NONE,
        2000,
        None,
    )
    return True


def notify_approval_pending(
    approval_id: str,
    tool: str,
    risk_level: str,
    *,
    transport: Optional[Transport] = None,
    expire_timeout_ms: Optional[int] = None,
) -> bool:
    """发送待审批原生通知（best-effort）。

    只有发送成功返回 True；无会话总线 / 发送失败 / 开关关闭一律静默
    返回 False，绝不抛错。传输可注入（测试用）；默认走 Gio 会话总线。
    本函数只影响通知可见性，绝不参与审批决策。
    """
    if not _notifications_enabled():
        return False
    payload = build_approval_notification(approval_id, tool, risk_level)
    send = transport if transport is not None else _default_transport
    try:
        ok = send(
            APP_NAME,
            0,
            "",
            payload["summary"],
            payload["body"],
            list(payload["actions"]),
            dict(payload["hints"]),
            _expire_timeout_ms(expire_timeout_ms),
        )
        return bool(ok)
    except Exception:
        log.debug("desktop_notifications.send_failed", exc_info=True)
        return False
