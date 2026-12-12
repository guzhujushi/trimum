"""一次性审批请求通道（A2）。

为什么：现在高风险操作只有 CLI 能弹窗确认——`SecurityRule.confirm()` 是
「把 user_response 传进去」的纯函数，web / API / workflow 这些非交互通道
拿到 `confirm` 决策后没有路可走，只能全放行或全拒。本模块提供一条**一次性**
审批请求通道：请求方（任意进程）落盘一条 pending 请求，人在 CLI 上用
`trm approve` 批准/拒绝，请求方再 `consume()` 一次性取走结果。

口径（2026-10-05 定）：
- 落点 `data_dir("approvals", env="TRIMUM_APPROVALS_DIR")`，默认
  `<TRIMUM_HOME>/approvals/`；一请求一文件 `<id>.json`，原子写、权限 0600。
- TTL 优先级：显式参数 > `TRIMUM_APPROVAL_TTL` > 配置 `approvals.ttl_seconds`
  > 300 秒；解析失败 / <=0 一律回 300。
- **过期即 fail-closed**：过期记录记为 `expired`，任何路径都不得当成放行。
"""

from __future__ import annotations

import json
import logging
import hashlib
import os
import time
import uuid
import math
import secrets
import threading
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Optional

from .paths import data_dir

log = logging.getLogger("trimum_core.approvals")

STATUS_PENDING = "pending"
STATUS_APPROVED = "approved"
STATUS_DENIED = "denied"
STATUS_EXPIRED = "expired"
STATUS_CONSUMED = "consumed"

DEFAULT_TTL_SECONDS = 300.0
TTL_ENV = "TRIMUM_APPROVAL_TTL"
DIR_ENV = "TRIMUM_APPROVALS_DIR"

# 终态：进入其一后状态不可再改变（fail-closed 的落点）。
_TERMINAL_STATUSES = (
    STATUS_APPROVED,
    STATUS_DENIED,
    STATUS_EXPIRED,
    STATUS_CONSUMED,
)

_KNOWN_FIELDS = (
    "id",
    "agent_id",
    "tool",
    "command",
    "cwd",
    "risk_level",
    "reason",
    "created_at",
    "expires_at",
    "status",
    "decided_at",
    "decided_by",
    "used_at",
)


@dataclass
class ApprovalRequest:
    """一条一次性审批请求（落盘为 `<id>.json`）。"""

    id: str
    agent_id: str = ""
    tool: str = ""
    command: str = ""
    cwd: str = ""
    risk_level: str = ""
    reason: str = ""
    created_at: float = 0.0
    expires_at: float = 0.0
    status: str = STATUS_PENDING
    decided_at: float = 0.0
    decided_by: str = ""
    used_at: float = 0.0

    def is_expired(self, now: float | None = None) -> bool:
        """pending 且已过期 ⇒ True（已决/已消费的记录不再算过期）。"""
        if self.status != STATUS_PENDING:
            return False
        return (now if now is not None else time.time()) >= self.expires_at

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ApprovalRequest":
        """只取已知字段：未知键忽略、缺失用默认。"""
        return cls(**{key: data[key] for key in _KNOWN_FIELDS if key in data})


def load_allow_rules(config: Any = None) -> list[dict[str, Any]]:
    """读配置 ``approvals.allow`` 声明式放行表。缺失/坏配置/类型不对 ⇒ []（静默走默认，不许抛）。"""
    try:
        if config is None:
            from .config import Config

            config = Config()
        raw = config.get("approvals.allow", None)
    except Exception:
        return []
    if not isinstance(raw, list):
        return []
    return [rule for rule in raw if isinstance(rule, dict)]


def match_allow_rules(rules: Any, *, tool: str = "", cwd: str = "") -> bool:
    """声明式放行匹配：tool 精确（空=任意）+ cwd 前缀（空=任意）；非 list / 异常 ⇒ False（fail-closed）。"""
    if not isinstance(rules, list):
        return False
    try:
        for rule in rules:
            if not isinstance(rule, dict):
                continue
            rule_tool = rule.get("tool", "") or ""
            if rule_tool and rule_tool != tool:
                continue
            rule_cwd = rule.get("cwd", "")
            if not (cwd or "").startswith(rule_cwd):
                continue
            return True
        return False
    except Exception:
        return False


class ApprovalStore:
    """一次性审批请求的文件存储（web/API/workflow 与 CLI 共用同一份落盘）。"""

    def __init__(
        self,
        directory: str | Path | None = None,
        *,
        default_ttl: float | None = None,
        clock: Any = None,
        config: Any = None,
    ) -> None:
        # directory 为 None ⇒ 走配置口径（env > config > 默认），配置缺失静默走默认。
        self._directory = (
            Path(directory)
            if directory is not None
            else data_dir("approvals", env=DIR_ENV)
        )
        self._default_ttl = default_ttl
        self._clock = clock or time.time
        self._config = config

    @property
    def directory(self) -> Path:
        return self._directory

    def request(
        self,
        *,
        agent_id: str = "",
        tool: str = "",
        command: str = "",
        cwd: str = "",
        risk_level: str = "",
        reason: str = "",
        ttl: float | None = None,
    ) -> ApprovalRequest:
        """创建一条 pending 请求并落盘，返回记录。"""
        now = float(self._clock())
        record = ApprovalRequest(
            id=uuid.uuid4().hex[:16],
            agent_id=agent_id,
            tool=tool,
            command=command,
            cwd=cwd,
            risk_level=risk_level,
            reason=reason,
            created_at=now,
            expires_at=now + self._parse_ttl(ttl),
        )
        self._write(record)
        return record

    def get(self, request_id: str) -> Optional[ApprovalRequest]:
        """读一条记录；找不到 / 坏 JSON / 不可读 ⇒ None（静默，不抛）。

        读到 pending 且已过期 ⇒ 就地写回 expired 再返回（fail-closed 落盘）。
        """
        record = self._read(request_id)
        if record is None:
            return None
        if record.is_expired():
            record.status = STATUS_EXPIRED
            self._write(record)
        return record

    def decide(
        self,
        request_id: str,
        *,
        approved: bool,
        decided_by: str = "user",
    ) -> Optional[ApprovalRequest]:
        """批准/拒绝一条 pending 请求。

        **fail-closed**：已是终态或已过期 ⇒ 不改变状态，原样返回
        （过期时先落盘 expired）。只有 pending 且未过期才落盘决策。
        记录不存在 ⇒ None。
        """
        record = self._read(request_id)
        if record is None:
            return None
        if record.is_expired():
            record.status = STATUS_EXPIRED
            self._write(record)
            return record
        if record.status != STATUS_PENDING:
            return record
        record.status = STATUS_APPROVED if approved else STATUS_DENIED
        record.decided_at = float(self._clock())
        record.decided_by = decided_by
        self._write(record)
        return record

    def consume(self, request_id: str) -> Optional[ApprovalRequest]:
        """一次性消费：仅 `approved` 且未 used 的记录被翻成 `consumed`。

        其余（pending/denied/expired/已 consumed/不存在）一律原样返回，
        不得当成放行。
        """
        record = self._read(request_id)
        if record is None:
            return None
        if record.is_expired():
            record.status = STATUS_EXPIRED
            self._write(record)
            return record
        if record.status != STATUS_APPROVED:
            return record
        if record.used_at:
            record.status = STATUS_CONSUMED
            self._write(record)
            return record
        record.used_at = float(self._clock())
        record.status = STATUS_CONSUMED
        self._write(record)
        return record

    def list_pending(self) -> list[ApprovalRequest]:
        """扫目录下 `*.json`，只返回未过期的 pending（过期的顺手落盘 expired）。

        坏文件 / 不可读静默跳过，不抛。
        """
        records: list[ApprovalRequest] = []
        if not self._directory.is_dir():
            return records
        for path in sorted(self._directory.glob("*.json")):
            if not path.is_file():
                continue
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                continue
            if not isinstance(data, dict):
                continue
            record = ApprovalRequest.from_dict(data)
            if record.status != STATUS_PENDING:
                continue
            if record.is_expired():
                record.status = STATUS_EXPIRED
                self._write(record)
                continue
            records.append(record)
        return records

    def claim_once(self, key: str, *, meta: dict[str, Any] | None = None) -> bool:
        """一次性令牌申领（cfm1d）：首次 `True`，其余（已领过 / 任何异常）一律 `False`。

        落盘在 `<approvals_dir>/claims/<sha256(key)>.json`（**子目录**，不污染
        `list_pending()` 的 `*.json` 口径）。用 `O_CREAT|O_EXCL` 保证原子；坏 key /
        不可写目录 / 已存在 ⇒ fail-closed 返回 False，**不抛**。
        """
        try:
            text = str(key or "")
            if not text:
                return False
            digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
            directory = self._directory / "claims"
            directory.mkdir(parents=True, exist_ok=True)
            path = directory / f"{digest}.json"
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            try:
                payload = {
                    "key": text,
                    "claimed_at": float(self._clock()),
                    "meta": dict(meta or {}),
                }
                os.write(fd, json.dumps(payload, ensure_ascii=False).encode("utf-8"))
            finally:
                os.close(fd)
            return True
        except FileExistsError:
            return False
        except Exception:  # noqa: BLE001 —— fail-closed
            return False

    def preauthorized(self, *, tool: str = "", cwd: str = "", config: Any = None) -> bool:
        """声明式放行：tool 精确（空=任意）+ cwd 前缀（空=任意）；无规则/异常 ⇒ False（fail-closed）。"""
        try:
            cfg = config if config is not None else self._config
            return match_allow_rules(load_allow_rules(cfg), tool=tool, cwd=cwd)
        except Exception:
            return False

    # ------------------------------------------------------------------
    # 内部
    # ------------------------------------------------------------------

    def _parse_ttl(self, ttl: float | None) -> float:
        """TTL 优先级：显式参数 > env > 配置 `approvals.ttl_seconds` > 300。

        任何解析失败 / <=0 都回默认 300，配置缺失静默走默认（不抛）。
        """
        for raw in (
            ttl,
            os.environ.get(TTL_ENV),
            self._config_ttl(),
            self._default_ttl,
        ):
            if raw is None:
                continue
            try:
                value = float(raw)
            except (TypeError, ValueError):
                continue
            if value > 0:
                return value
        return DEFAULT_TTL_SECONDS

    def _config_ttl(self) -> Any:
        try:
            if self._config is None:
                from .config import Config

                self._config = Config()
            return self._config.get("approvals.ttl_seconds", None)
        except Exception:
            return None

    def _path(self, request_id: str) -> Path:
        return self._directory / f"{request_id}.json"

    def _read(self, request_id: str) -> Optional[ApprovalRequest]:
        path = self._path(request_id)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return None
        if not isinstance(data, dict):
            return None
        return ApprovalRequest.from_dict(data)

    def _write(self, record: ApprovalRequest) -> None:
        """原子写：同目录 `<id>.json.tmp` 写完后 os.replace，文件权限 0600。"""
        self._directory.mkdir(parents=True, exist_ok=True)
        final_path = self._path(record.id)
        tmp_path = final_path.with_name(f"{record.id}.json.tmp")
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(record.to_dict(), handle, ensure_ascii=False, indent=2)
            os.replace(tmp_path, final_path)
        except Exception:
            try:
                tmp_path.unlink()
            except OSError:
                pass
            raise


# ---------------------------------------------------------------------------
# Desktop Bridge 一次性挑战（G1 第二片）
# ---------------------------------------------------------------------------

CHALLENGE_DEFAULT_TTL_SECONDS = 120.0
CHALLENGE_TTL_CONFIG_KEY = "desktop.bridge.approval_challenge_ttl_seconds"


class ApprovalChallenges:
    """`approvals.open/resolve` 的内存一次性挑战表（G1 第二片）。

    口径：
    - `issue()` = `secrets.token_urlsafe(32)`；同 id 再次 issue 覆盖旧挑战（新的生效）。
    - `verify_and_consume()` 一次性：无论 token 是否匹配，验证一次即消费；
      错 id / 错 token / TTL 过期 / 类型错 ⇒ False（fail-closed），常数时间比较，不抛。
    - TTL 优先级：显式参数 > 配置 `desktop.bridge.approval_challenge_ttl_seconds` >
      120.0；缺失 / 坏值静默走默认（不抛）。
    - 不落盘：daemon 进程生命周期即边界，重启后所有挑战自然失效。
    - 本模块顶层不 import `api_server`（避免环）。
    """

    def __init__(
        self,
        *,
        ttl_seconds: float | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._clock = clock or time.time
        self._ttl = self._resolve_ttl(ttl_seconds)
        # approval_id -> (token, issued_at)
        self._entries: dict[str, tuple[str, float]] = {}

    @property
    def ttl_seconds(self) -> float:
        return self._ttl

    def issue(self, approval_id: str) -> str:
        """签发一次性挑战；同 id 覆盖旧挑战。空 id / 类型错 ⇒ ""（不抛）。"""
        if not isinstance(approval_id, str) or not approval_id:
            return ""
        token = secrets.token_urlsafe(32)
        now = float(self._clock())
        with self._lock:
            self._prune(now)
            self._entries[approval_id] = (token, now)
        return token

    def verify_and_consume(self, approval_id: str, challenge: str) -> bool:
        """一次性校验：消费优先（错 token 也消费），常数时间比较，TTL 过期 ⇒ False。"""
        if not isinstance(approval_id, str) or not approval_id:
            return False
        if not isinstance(challenge, str) or not challenge:
            return False
        with self._lock:
            entry = self._entries.pop(approval_id, None)
            if entry is None:
                return False
            token, issued_at = entry
            if float(self._clock()) - issued_at > self._ttl:
                return False
            return secrets.compare_digest(token, challenge)

    def discard(self, approval_id: str) -> None:
        """丢弃一个挑战（幂等、不抛）。"""
        if not isinstance(approval_id, str) or not approval_id:
            return
        with self._lock:
            self._entries.pop(approval_id, None)

    # ------------------------------------------------------------------
    # 内部
    # ------------------------------------------------------------------

    def _prune(self, now: float) -> None:
        expired = [
            key
            for key, (_, issued_at) in self._entries.items()
            if now - issued_at > self._ttl
        ]
        for key in expired:
            del self._entries[key]

    def _resolve_ttl(self, ttl_seconds: float | None) -> float:
        """TTL 优先级：显式参数 > 配置 > 120.0；任何坏值静默走下一档（不抛）。"""
        for raw in (ttl_seconds, self._config_ttl()):
            if raw is None:
                continue
            try:
                value = float(raw)
            except (TypeError, ValueError):
                continue
            if math.isfinite(value) and value > 0:
                return value
        return CHALLENGE_DEFAULT_TTL_SECONDS

    def _config_ttl(self) -> Any:
        try:
            from .config import Config

            return Config().get(CHALLENGE_TTL_CONFIG_KEY, None)
        except Exception:
            return None


__all__ = [
    "ApprovalRequest",
    "ApprovalChallenges",
    "ApprovalStore",
    "load_allow_rules",
    "match_allow_rules",
    "CHALLENGE_DEFAULT_TTL_SECONDS",
    "CHALLENGE_TTL_CONFIG_KEY",
    "DEFAULT_TTL_SECONDS",
    "STATUS_PENDING",
    "STATUS_APPROVED",
    "STATUS_DENIED",
    "STATUS_EXPIRED",
    "STATUS_CONSUMED",
]
