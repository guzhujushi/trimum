"""G2 第三片：Core 直发原生通知（待审批提示）测试。

真源：docs/architecture/gnome-integration-plan-v0.1.md §4.3 / §4.4 / §6 G2 步骤⑤。
覆盖：payload 脱敏（secret/路径/换行不泄漏）、无 approve 动作、
fake transport 成功/抛错/无会话总线三路、开关（关/坏值/只读一次）、
时长解析（显式参数 > env > 配置 > 默认，坏值/缺失静默走默认）、
_request_approval 通知失败仍返回 id 且决策不变。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from trimum_core import desktop_notifications as dn
from trimum_core import security_rule as sr
from trimum_core.desktop_notifications import (
    APP_NAME,
    HINT_APPROVAL_ID,
    build_approval_notification,
    notify_approval_pending,
)
from trimum_core.security_rule import SecurityRule


class FakeTransport:
    """记录调用参数、返回可配置结果、可模拟抛错的传输替身。"""

    def __init__(self, result=True, exc=None):
        self.result = result
        self.exc = exc
        self.calls = []

    def __call__(self, *args):
        self.calls.append(args)
        if self.exc is not None:
            raise self.exc
        return self.result


class FakeApprovalStore:
    """最小 ApprovalStore 替身：记录 request kwargs，返回固定 id。"""

    def __init__(self, approval_id="appr-42"):
        self.approval_id = approval_id
        self.requests = []

    def request(self, **kwargs):
        self.requests.append(kwargs)
        return SimpleNamespace(id=self.approval_id)


@pytest.fixture(autouse=True)
def _clean_switch_env(monkeypatch):
    monkeypatch.delenv(dn.ENV_SWITCH, raising=False)
    monkeypatch.delenv(dn.ENV_EXPIRE_MS, raising=False)
    dn._reset_switch_cache()
    yield
    dn._reset_switch_cache()


class TestPayloadRedaction:
    def test_control_chars_and_newlines_stripped(self):
        evil_tool = "shell\r\n\x00echo\x0bSECRET=abc123"
        evil_risk = "high\n\x1b[31m"
        payload = build_approval_notification("appr-1", evil_tool, evil_risk)
        body = payload["body"]
        assert "\n" not in body
        assert "\r" not in body
        assert "\x00" not in body
        assert "\x1b" not in body
        for ch in body:
            assert ch >= " " and ch != "\x7f"
        assert "tool:" in body
        assert "risk:" in body
        assert "SECRET" not in body
        assert "abc123" not in body

    def test_long_fields_truncated(self):
        long_path = "/very/long/" + "abcdef/" * 40 + "tail-marker"
        payload = build_approval_notification("appr-1", long_path, "high")
        body = payload["body"]
        assert "tail-marker" not in body
        assert "tool: unknown" in body  # 路径形态（含 /）一律 unknown
        # 长纯 token 截断到 MAX_FIELD_LEN
        long_token = "a" * (dn.MAX_FIELD_LEN + 20)
        payload = build_approval_notification("appr-1", long_token, "high")
        body = payload["body"]
        assert f"tool: {'a' * dn.MAX_FIELD_LEN}" in body
        assert "a" * (dn.MAX_FIELD_LEN + 1) not in body
        # “tool: ” + ≤80 + “; risk: ” + ≤80
        assert len(body) <= 6 + dn.MAX_FIELD_LEN + 8 + dn.MAX_FIELD_LEN

    def test_sensitive_raw_fields_never_in_payload(self):
        payload = build_approval_notification("appr-1", "shell", "high")
        for key in ("command", "cwd", "reason", "agent_id"):
            assert key not in payload
        assert "shell" not in str(payload["hints"])

    def test_approval_id_sanitized_in_hint(self):
        evil_id = "appr\n\x00evil" + "x" * 100
        payload = build_approval_notification(evil_id, "shell", "high")
        safe_id = payload["hints"][HINT_APPROVAL_ID]
        assert "\n" not in safe_id
        assert "\x00" not in safe_id
        assert len(safe_id) <= dn.MAX_ID_LEN
        assert safe_id.endswith("…")


class TestFieldTokenRedaction:
    """tool/risk 只保留首个白名单 token；密钥/路径/token 形态不得进正文。"""

    def _body(self, tool: str, risk: str) -> str:
        return build_approval_notification("appr-1", tool, risk)["body"]

    def test_shell_with_secret_only_first_token_in_body(self):
        body = self._body("shell SECRET=abc123", "high")
        assert body == "tool: shell; risk: high"
        assert "abc123" not in body

    def test_shell_with_path_only_first_token_in_body(self):
        body = self._body("shell /etc/shadow", "high")
        assert body == "tool: shell; risk: high"
        assert "/etc/shadow" not in body

    def test_risk_with_token_only_first_token_in_body(self):
        body = self._body("shell", "high token=xyz789")
        assert body == "tool: shell; risk: high"
        assert "xyz789" not in body

    def test_secret_assignment_token_is_unknown(self):
        body = self._body("SECRET=abc", "high")
        assert "tool: unknown" in body
        assert "abc" not in body

    def test_plain_fields_unchanged(self):
        assert self._body("shell", "high") == "tool: shell; risk: high"

    def test_sanitize_field_edge_cases(self):
        assert dn._sanitize_field(None) == "unknown"
        assert dn._sanitize_field("") == "unknown"
        assert dn._sanitize_field("   ") == "unknown"
        assert dn._sanitize_field("a/b") == "unknown"
        assert dn._sanitize_field("password") == "unknown"
        assert dn._sanitize_field("a" * 100) == "a" * dn.MAX_FIELD_LEN
        assert dn._sanitize_field("shell-agent_2.0") == "shell-agent_2.0"


class TestActions:
    def test_actions_only_default(self):
        payload = build_approval_notification("appr-1", "shell", "high")
        actions = payload["actions"]
        assert actions[0] == "default"
        assert len(actions) % 2 == 0  # id/label 成对
        ids = actions[::2]
        for banned in ("approve", "reject", "deny", "allow", "cancel"):
            assert banned not in ids
        assert len(ids) == 1  # 只允许 default（打开详情）


class TestTransportPaths:
    def test_fake_transport_success(self):
        fake = FakeTransport(result=True)
        assert notify_approval_pending("appr-1", "shell", "high", transport=fake) is True
        app_name, replaces_id, icon, summary, body, actions, hints, expire = fake.calls[0]
        assert app_name == APP_NAME == "Trimum"
        assert replaces_id == 0
        assert icon == ""
        assert "appr" not in summary  # 正文/摘要只含 tool 与 risk 脱敏文本
        assert actions[0] == "default"
        assert hints["category"] == "security"
        assert 0 < expire <= dn.MAX_EXPIRE_MS

    def test_fake_transport_false(self):
        fake = FakeTransport(result=False)
        assert notify_approval_pending("appr-1", "shell", "high", transport=fake) is False

    def test_fake_transport_raises_returns_false(self):
        fake = FakeTransport(exc=RuntimeError("bus error"))
        assert notify_approval_pending("appr-1", "shell", "high", transport=fake) is False

    def test_no_session_bus_returns_false(self, monkeypatch):
        pytest.importorskip("gi.repository.Gio")
        monkeypatch.setenv(
            "DBUS_SESSION_BUS_ADDRESS",
            "unix:path=/nonexistent/trimum-dn-test.sock",
        )
        dn._reset_switch_cache()
        # 无会话总线：默认传输静默失败，绝不抛错
        assert notify_approval_pending("appr-1", "shell", "high") is False


class TestSwitch:
    def test_off_sends_nothing(self, monkeypatch):
        monkeypatch.setenv(dn.ENV_SWITCH, "0")
        dn._reset_switch_cache()
        fake = FakeTransport()
        assert notify_approval_pending("appr-1", "shell", "high", transport=fake) is False
        assert fake.calls == []

    def test_bad_value_treated_as_on(self, monkeypatch):
        monkeypatch.setenv(dn.ENV_SWITCH, "garbage")
        dn._reset_switch_cache()
        fake = FakeTransport(result=True)
        assert notify_approval_pending("appr-1", "shell", "high", transport=fake) is True
        assert len(fake.calls) == 1

    def test_switch_read_only_once(self, monkeypatch):
        fake1 = FakeTransport(result=True)
        assert notify_approval_pending("a", "shell", "high", transport=fake1) is True
        monkeypatch.setenv(dn.ENV_SWITCH, "0")
        fake2 = FakeTransport(result=True)
        # 只读一次：首读之后的环境变量变化不生效
        assert notify_approval_pending("b", "shell", "high", transport=fake2) is True
        assert len(fake2.calls) == 1

    def test_expire_resolution(self, monkeypatch):
        fake = FakeTransport(result=True)
        notify_approval_pending("a", "shell", "high", transport=fake, expire_timeout_ms=1234)
        assert fake.calls[0][7] == 1234  # 显式参数最优先

        monkeypatch.setenv(dn.ENV_EXPIRE_MS, "5000")
        fake = FakeTransport(result=True)
        notify_approval_pending("a", "shell", "high", transport=fake)
        assert fake.calls[0][7] == 5000  # env 覆盖

        monkeypatch.setenv(dn.ENV_EXPIRE_MS, "not-a-number")
        fake = FakeTransport(result=True)
        notify_approval_pending("a", "shell", "high", transport=fake)
        assert fake.calls[0][7] == dn.DEFAULT_EXPIRE_MS  # 坏值静默走默认

        monkeypatch.setenv(dn.ENV_EXPIRE_MS, str(dn.MAX_EXPIRE_MS + 1))
        fake = FakeTransport(result=True)
        notify_approval_pending("a", "shell", "high", transport=fake)
        assert fake.calls[0][7] == dn.DEFAULT_EXPIRE_MS  # 超界静默走默认

        monkeypatch.setenv(dn.ENV_EXPIRE_MS, "-1")
        fake = FakeTransport(result=True)
        notify_approval_pending("a", "shell", "high", transport=fake)
        assert fake.calls[0][7] == dn.DEFAULT_EXPIRE_MS  # 负值静默走默认

    def test_config_missing_falls_back_to_default(self, monkeypatch):
        # 无显式参数、无 env、配置缺失 ⇒ 静默走默认
        monkeypatch.setattr(dn, "_config_expire_ms", lambda: None)
        fake = FakeTransport(result=True)
        notify_approval_pending("a", "shell", "high", transport=fake)
        assert fake.calls[0][7] == dn.DEFAULT_EXPIRE_MS


class TestSecurityRuleHook:
    def test_returns_id_and_notification_gets_masked_args_only(self, monkeypatch):
        store = FakeApprovalStore()
        rule = SecurityRule(approval_store=store, enforce_resource_limits=False)
        seen = []

        def fake_notify(approval_id, tool, risk_level, **kwargs):
            seen.append((approval_id, tool, risk_level))
            return True

        monkeypatch.setattr(sr, "notify_approval_pending", fake_notify)
        aid = rule._request_approval(
            agent_id="agent-X",
            command="CMD_MARKER rm -rf /",
            cwd="/etc/CWD_MARKER",
            risk_level="high",
            reason="REASON_MARKER secret-prompt",
        )
        assert aid == "appr-42"
        # 通知层只收到 id + tool + risk；command/cwd/reason/agent_id 原文不进通知
        assert seen == [("appr-42", "shell", "high")]
        # ApprovalStore 语义不变：request kwargs 与改造前逐字段一致
        assert store.requests == [
            {
                "agent_id": "agent-X",
                "tool": "shell",
                "command": "CMD_MARKER rm -rf /",
                "cwd": "/etc/CWD_MARKER",
                "risk_level": "high",
                "reason": "REASON_MARKER secret-prompt",
            }
        ]

    def test_notification_failure_still_returns_id(self, monkeypatch):
        store = FakeApprovalStore()
        rule = SecurityRule(approval_store=store, enforce_resource_limits=False)

        def boom(*args, **kwargs):
            raise RuntimeError("session bus down")

        monkeypatch.setattr(sr, "notify_approval_pending", boom)
        assert (
            rule._request_approval(
                agent_id="a", command="c", cwd="/", risk_level="high", reason="r"
            )
            == "appr-42"
        )
        assert len(store.requests) == 1

    def test_no_store_still_returns_none(self):
        rule = SecurityRule(enforce_resource_limits=False)
        assert (
            rule._request_approval(
                agent_id="a", command="c", cwd="/", risk_level="high", reason="r"
            )
            is None
        )

    @pytest.mark.asyncio
    async def test_confirm_decision_unchanged_when_notification_fails(self, monkeypatch):
        """端到端：通知层抛错时 confirm 决策与 approval_id 元数据不变。"""

        class AnomalyMonitor:
            async def check_command(self, agent_id, command, sandbox="default"):
                return "anomaly"

        store = FakeApprovalStore()
        rule = SecurityRule(
            behavior_monitor=AnomalyMonitor(),
            approval_store=store,
            enforce_resource_limits=False,
        )

        def boom(*args, **kwargs):
            raise RuntimeError("session bus down")

        monkeypatch.setattr(sr, "notify_approval_pending", boom)
        result = await rule.can_execute("agent-X", "echo hello")
        assert result.action == "confirm"
        assert result.requires_confirmation is True
        assert result.metadata.get("approval_id") == "appr-42"


class TestExpireZeroFallback:
    """expire=0（freedesktop 语义=永不过期）不许透传，回退默认。"""

    def test_explicit_zero_falls_back_to_default(self):
        fake = FakeTransport(result=True)
        notify_approval_pending("a", "shell", "high", transport=fake, expire_timeout_ms=0)
        expire = fake.calls[0][7]
        assert expire == dn.DEFAULT_EXPIRE_MS
        assert expire > 0

    def test_env_zero_falls_back_to_default(self, monkeypatch):
        monkeypatch.setenv(dn.ENV_EXPIRE_MS, "0")
        fake = FakeTransport(result=True)
        notify_approval_pending("a", "shell", "high", transport=fake)
        expire = fake.calls[0][7]
        assert expire == dn.DEFAULT_EXPIRE_MS
        assert expire > 0


class TestExpirePresentBadValue:
    """最高优先级已出现候选决定结果：已出现 0/坏值直接回退默认，不落下一级。"""

    def test_explicit_zero_ignores_env(self, monkeypatch):
        monkeypatch.setenv(dn.ENV_EXPIRE_MS, "5000")
        fake = FakeTransport(result=True)
        notify_approval_pending("a", "shell", "high", transport=fake, expire_timeout_ms=0)
        assert fake.calls[0][7] == dn.DEFAULT_EXPIRE_MS

    def test_env_zero_ignores_config(self, monkeypatch):
        monkeypatch.setenv(dn.ENV_EXPIRE_MS, "0")
        monkeypatch.setattr(dn, "_config_expire_ms", lambda: 4321)
        fake = FakeTransport(result=True)
        notify_approval_pending("a", "shell", "high", transport=fake)
        assert fake.calls[0][7] == dn.DEFAULT_EXPIRE_MS

    def test_config_zero_falls_back_to_default(self, monkeypatch):
        monkeypatch.setattr(dn, "_config_expire_ms", lambda: 0)
        fake = FakeTransport(result=True)
        notify_approval_pending("a", "shell", "high", transport=fake)
        assert fake.calls[0][7] == dn.DEFAULT_EXPIRE_MS

    def test_explicit_negative_ignores_env(self, monkeypatch):
        monkeypatch.setenv(dn.ENV_EXPIRE_MS, "5000")
        fake = FakeTransport(result=True)
        notify_approval_pending("a", "shell", "high", transport=fake, expire_timeout_ms=-1)
        assert fake.calls[0][7] == dn.DEFAULT_EXPIRE_MS


class TestExpireNonIntegerFallback:
    """非整数数值（float / bool）不许截断取整，一律回退默认。"""

    def test_explicit_float_not_truncated(self):
        fake = FakeTransport(result=True)
        notify_approval_pending("a", "shell", "high", transport=fake, expire_timeout_ms=1.5)
        expire = fake.calls[0][7]
        assert expire == dn.DEFAULT_EXPIRE_MS

    def test_config_float_falls_back_to_default(self, monkeypatch):
        monkeypatch.delenv(dn.ENV_EXPIRE_MS, raising=False)
        monkeypatch.setattr(dn, "_config_expire_ms", lambda: 1.5)
        fake = FakeTransport(result=True)
        notify_approval_pending("a", "shell", "high", transport=fake)
        expire = fake.calls[0][7]
        assert expire == dn.DEFAULT_EXPIRE_MS

    def test_explicit_bool_falls_back_to_default(self):
        fake = FakeTransport(result=True)
        notify_approval_pending("a", "shell", "high", transport=fake, expire_timeout_ms=True)
        expire = fake.calls[0][7]
        assert expire == dn.DEFAULT_EXPIRE_MS


class TestDefaultTransport:
    """默认 Gio 传输：注入假 gi 模块（.venv 无 gi 也必须跑），断言 Notify 参数构造。"""

    @staticmethod
    def _install_fake_gi(monkeypatch):
        import sys
        import types

        variant_calls: list = []
        call_sync_calls: list = []

        def fake_variant(signature, value=None):
            variant_calls.append((signature, value))
            return SimpleNamespace(signature=signature, value=value)

        class FakeGLib:
            Variant = staticmethod(fake_variant)

        class FakeConnection:
            def call_sync(self, *args):
                call_sync_calls.append(args)

        class FakeGio:
            BusType = SimpleNamespace(SESSION="session")
            DBusCallFlags = SimpleNamespace(NONE=0)

            @staticmethod
            def bus_get_sync(bus_type, cancellable):
                return FakeConnection()

        gi_mod = types.ModuleType("gi")
        gi_repo_mod = types.ModuleType("gi.repository")
        gi_repo_mod.GLib = FakeGLib
        gi_repo_mod.Gio = FakeGio
        gi_mod.repository = gi_repo_mod
        monkeypatch.setitem(sys.modules, "gi", gi_mod)
        monkeypatch.setitem(sys.modules, "gi.repository", gi_repo_mod)
        return variant_calls, call_sync_calls

    def test_default_transport_notify_params_and_timeout(self, monkeypatch):
        variant_calls, call_sync_calls = self._install_fake_gi(monkeypatch)
        hints = {"category": "security", dn.HINT_APPROVAL_ID: "appr-1"}
        ok = dn._default_transport(
            APP_NAME,
            0,
            "",
            "summary",
            "body",
            ["default", "打开详情"],
            hints,
            dn.DEFAULT_EXPIRE_MS,
        )
        assert ok is True
        # 参数元组签名必须是 (susssasa{sv}i)
        outer = next(value for sig, value in variant_calls if sig == "(susssasa{sv}i)")
        assert isinstance(outer, tuple)
        assert outer[0] == APP_NAME
        assert outer[7] == dn.DEFAULT_EXPIRE_MS
        # hints 每项都包成 GLib.Variant("s", ...)
        hint_variants = outer[6]
        assert set(hint_variants) == set(hints)
        for key, value in hint_variants.items():
            assert value.signature == "s"
            assert value.value == str(hints[key])
        # call_sync：方法 Notify、超时有界（非 -1）
        bus_name, _bus_path, _iface, method, _params, _reply, _flags, timeout, _cancel = (
            call_sync_calls[0]
        )
        assert bus_name == dn.NOTIFICATIONS_BUS_NAME
        assert method == "Notify"
        assert timeout == 2000
        assert timeout != -1
