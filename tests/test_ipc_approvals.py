"""tests/test_ipc_approvals.py — G1 第二片：approvals.* IPC 路由单测。

假 router 收集 `register_approval_routes` 注册的 handler 并直接调用（async 用
asyncio.run 驱动）。**不起真实 daemon、不碰真实 socket**；store 全部落在
`tmp_path`。

时钟口径：`ApprovalStore.get/decide/list_pending` 的过期判断用真实 wall clock
（`is_expired()` 默认 `time.time()`），所以 pending 记录的 fake clock 必须贴近
真实当前时间；要制造「已过期」记录则用独立的过去时钟 store 落盘。
"""

from __future__ import annotations

import asyncio
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from trimum_core.approvals import (  # noqa: E402
    ApprovalChallenges,
    ApprovalStore,
    STATUS_APPROVED,
    STATUS_DENIED,
    STATUS_EXPIRED,
    STATUS_PENDING,
)
from trimum_core.api_server import register_approval_routes  # noqa: E402


class FakeRouter:
    """收集 register 调用的假 router（与 RpcRouter 同签名子集）。"""

    def __init__(self):
        self.handlers: dict = {}

    def register(self, method, handler=None):
        if handler is not None:
            self.handlers[method] = handler
            return None

        def decorator(fn):
            self.handlers[method] = fn
            return fn

        return decorator


_UNSET = object()


def _make(tmp_path, now=None, authorizer=_UNSET):
    """直调 handler 的测试装置。

    ``authorizer`` 缺省（省略）⇒ 注入受信调用方（``lambda: True``，给测试装
    受信身份，**不是放宽断言**——断言保持原样）；传 ``None`` ⇒ 走默认
    ``approval_caller_authorized``（直调无 peer context ⇒ fail-closed）；
    传可调用 ⇒ 注入未授权等用例。
    """
    if now is None:
        now = [time.time()]  # 贴近真实时钟：wall-clock 过期判断才一致
    store = ApprovalStore(tmp_path / "approvals", clock=lambda: now[0])
    challenges = ApprovalChallenges(ttl_seconds=120.0, clock=lambda: now[0])
    router = FakeRouter()
    if authorizer is _UNSET:
        authorizer = lambda: True
    register_approval_routes(router, store, challenges, authorizer=authorizer)
    return router, store, challenges, now


def _call(router, method, params):
    return asyncio.run(router.handlers[method](params))


def _pending_record(store, **kwargs):
    defaults = dict(agent_id="a1", tool="shell", command="ls", cwd="/tmp",
                    risk_level="high", reason="demo", ttl=300.0)
    defaults.update(kwargs)
    return store.request(**defaults)


def _expired_record(directory):
    """用过去时钟落盘一条必然已过期（相对真实时钟）的 pending 记录。"""
    past = [1000.0]
    past_store = ApprovalStore(directory, clock=lambda: past[0])
    return past_store.request(agent_id="a1", tool="shell", command="ls",
                              cwd="/tmp", risk_level="high", reason="old", ttl=1.0)


# 1. list -------------------------------------------------------------------


def test_list_returns_only_pending(tmp_path):
    router, store, _, now = _make(tmp_path)
    good1 = _pending_record(store)
    good2 = _pending_record(store)
    _expired_record(tmp_path / "approvals")  # 已过期 ⇒ 不进 pending 列表
    decided = _pending_record(store)
    store.decide(decided.id, approved=True, decided_by="cli")

    result = _call(router, "approvals.list", {})
    ids = [record["id"] for record in result]
    assert sorted(ids) == sorted([good1.id, good2.id])
    assert all(record["status"] == STATUS_PENDING for record in result)


# 2. open -------------------------------------------------------------------


def test_open_success_returns_record_and_challenge(tmp_path):
    router, store, _, _ = _make(tmp_path)
    rec = _pending_record(store)

    result = _call(router, "approvals.open", {"approval_id": rec.id})
    assert result["ok"] is True
    assert result["approval"]["id"] == rec.id
    assert result["approval"]["status"] == STATUS_PENDING
    assert isinstance(result["challenge"], str) and len(result["challenge"]) >= 32


def test_open_not_found_paths(tmp_path):
    router, store, _, _ = _make(tmp_path)
    assert _call(router, "approvals.open", {"approval_id": "missing"}) == {
        "ok": False,
        "error": "not_found",
    }
    assert _call(router, "approvals.open", {}) == {"ok": False, "error": "not_found"}
    assert _call(router, "approvals.open", {"approval_id": ""}) == {
        "ok": False,
        "error": "not_found",
    }
    expired = _expired_record(tmp_path / "approvals")
    assert _call(router, "approvals.open", {"approval_id": expired.id}) == {
        "ok": False,
        "error": "not_found",
    }


# 3. resolve: success --------------------------------------------------------


def test_resolve_success_goes_through_store_decide(tmp_path):
    router, store, _, _ = _make(tmp_path)
    rec = _pending_record(store)
    challenge = _call(router, "approvals.open", {"approval_id": rec.id})["challenge"]

    calls = []
    original = store.decide

    def spy_decide(*args, **kwargs):
        calls.append((args, kwargs))
        return original(*args, **kwargs)

    store.decide = spy_decide

    result = _call(
        router,
        "approvals.resolve",
        {"approval_id": rec.id, "accepted": True, "challenge": challenge},
    )
    assert result["ok"] is True
    assert result["approval"]["status"] == STATUS_APPROVED
    assert result["approval"]["decided_by"] == "desktop-bridge"
    # 没有绕过 ApprovalStore：恰好 decide 一次，decided_by 正确
    assert len(calls) == 1
    assert calls[0][1].get("decided_by") == "desktop-bridge"
    assert store.get(rec.id).status == STATUS_APPROVED


def test_resolve_deny(tmp_path):
    router, store, _, _ = _make(tmp_path)
    rec = _pending_record(store)
    challenge = _call(router, "approvals.open", {"approval_id": rec.id})["challenge"]
    result = _call(
        router,
        "approvals.resolve",
        {"approval_id": rec.id, "accepted": False, "challenge": challenge},
    )
    assert result["ok"] is True
    assert result["approval"]["status"] == STATUS_DENIED


# 4. resolve: forbidden / conflict / invalid_argument -------------------------


def test_resolve_forbidden_bad_or_reused_challenge(tmp_path):
    router, store, _, _ = _make(tmp_path)
    rec = _pending_record(store)
    challenge = _call(router, "approvals.open", {"approval_id": rec.id})["challenge"]

    # 错 token ⇒ forbidden（且一次性消费掉该 id 的挑战）
    assert _call(
        router,
        "approvals.resolve",
        {"approval_id": rec.id, "accepted": True, "challenge": "wrong"},
    ) == {"ok": False, "error": "forbidden"}
    # 已消费 ⇒ 正确 token 也进不来
    assert _call(
        router,
        "approvals.resolve",
        {"approval_id": rec.id, "accepted": True, "challenge": challenge},
    ) == {"ok": False, "error": "forbidden"}
    # 记录仍未被裁决（fail-closed）
    assert store.get(rec.id).status == STATUS_PENDING


def test_resolve_conflict_when_not_pending(tmp_path):
    router, store, _, _ = _make(tmp_path)
    rec = _pending_record(store)
    challenge = _call(router, "approvals.open", {"approval_id": rec.id})["challenge"]
    # CLI 路径先裁决（bridge 不知情）
    store.decide(rec.id, approved=True, decided_by="cli")
    result = _call(
        router,
        "approvals.resolve",
        {"approval_id": rec.id, "accepted": True, "challenge": challenge},
    )
    assert result == {"ok": False, "error": "conflict", "status": STATUS_APPROVED}


def test_resolve_conflict_when_expired(tmp_path):
    router, store, challenges, _ = _make(tmp_path)
    expired = _expired_record(tmp_path / "approvals")  # 相对真实时钟已过期
    # open 不会为过期记录签发挑战 ⇒ 直接由挑战表签发（模拟 open 在先、过期在后）
    challenge = challenges.issue(expired.id)
    result = _call(
        router,
        "approvals.resolve",
        {"approval_id": expired.id, "accepted": True, "challenge": challenge},
    )
    # 挑战校验已过，记录非 pending（已过期落盘）⇒ conflict + 当前 status
    assert result == {"ok": False, "error": "conflict", "status": STATUS_EXPIRED}


def test_resolve_invalid_argument(tmp_path):
    router, store, _, _ = _make(tmp_path)
    rec = _pending_record(store)
    challenge = _call(router, "approvals.open", {"approval_id": rec.id})["challenge"]
    base = {"approval_id": rec.id, "challenge": challenge}
    assert _call(router, "approvals.resolve", {**base, "accepted": "yes"}) == {
        "ok": False,
        "error": "invalid_argument",
    }
    assert _call(router, "approvals.resolve", {**base, "accepted": None}) == {
        "ok": False,
        "error": "invalid_argument",
    }
    assert _call(router, "approvals.resolve", {**base, "challenge": 5}) == {
        "ok": False,
        "error": "invalid_argument",
    }
    assert _call(router, "approvals.resolve", {"accepted": True, "challenge": challenge}) == {
        "ok": False,
        "error": "invalid_argument",
    }
    # 参数校验不消费挑战、不改记录
    assert store.get(rec.id).status == STATUS_PENDING


# 5. challenge 一次性跨 open/resolve ------------------------------------------


def test_challenge_one_shot_across_open_resolve(tmp_path):
    router, store, _, _ = _make(tmp_path)
    rec = _pending_record(store)
    first = _call(router, "approvals.open", {"approval_id": rec.id})
    result = _call(
        router,
        "approvals.resolve",
        {"approval_id": rec.id, "accepted": True, "challenge": first["challenge"]},
    )
    assert result["ok"] is True
    # 用同一个 challenge 再 resolve ⇒ forbidden（已消费）
    assert _call(
        router,
        "approvals.resolve",
        {"approval_id": rec.id, "accepted": True, "challenge": first["challenge"]},
    ) == {"ok": False, "error": "forbidden"}
    # 记录保持已裁决（不会被第二次 resolve 翻转）
    assert store.get(rec.id).status == STATUS_APPROVED


# 6. 调用方身份校验（task-fix ④）：未授权 ⇒ forbidden 且无副作用 ----------------


def test_unauthorized_calls_return_forbidden(tmp_path):
    router, store, challenges, _ = _make(tmp_path, authorizer=lambda: False)
    rec = _pending_record(store)
    assert _call(router, "approvals.list", {}) == {"ok": False, "error": "forbidden"}
    assert _call(router, "approvals.open", {"approval_id": rec.id}) == {
        "ok": False,
        "error": "forbidden",
    }
    assert _call(
        router,
        "approvals.resolve",
        {"approval_id": rec.id, "accepted": True, "challenge": "x"},
    ) == {"ok": False, "error": "forbidden"}
    # open 没签发挑战、resolve 没消费挑战（内部状态取证），record 仍 pending
    assert rec.id not in challenges._entries
    assert store.get(rec.id).status == STATUS_PENDING


def test_default_authorizer_without_peer_context_forbidden(tmp_path):
    # 不注入 authorizer ⇒ 默认 approval_caller_authorized；直调无 peer
    # context ⇒ fail-closed（沙箱内 Agent 自批在此被拒）
    router, store, _, _ = _make(tmp_path, authorizer=None)
    rec = _pending_record(store)
    assert _call(router, "approvals.open", {"approval_id": rec.id}) == {
        "ok": False,
        "error": "forbidden",
    }
    assert _call(
        router,
        "approvals.resolve",
        {"approval_id": rec.id, "accepted": True, "challenge": "y"},
    ) == {"ok": False, "error": "forbidden"}
    assert store.get(rec.id).status == STATUS_PENDING


def test_unauthorized_resolve_does_not_consume_challenge(tmp_path):
    router, store, challenges, _ = _make(tmp_path, authorizer=lambda: False)
    rec = _pending_record(store)
    # 模拟此前受信 open 已签发的挑战
    challenge = challenges.issue(rec.id)
    assert _call(
        router,
        "approvals.resolve",
        {"approval_id": rec.id, "accepted": True, "challenge": challenge},
    ) == {"ok": False, "error": "forbidden"}
    # record 仍 pending；同一 challenge 在授权调用下仍可成功 resolve
    assert store.get(rec.id).status == STATUS_PENDING
    router_ok = FakeRouter()
    register_approval_routes(router_ok, store, challenges, authorizer=lambda: True)
    result = _call(
        router_ok,
        "approvals.resolve",
        {"approval_id": rec.id, "accepted": True, "challenge": challenge},
    )
    assert result["ok"] is True
    assert result["approval"]["status"] == STATUS_APPROVED
    assert store.get(rec.id).status == STATUS_APPROVED


# 7. approval_caller_authorized 单元（fake /proc）------------------------------------


def _make_fake_proc(tmp_path):
    proc = tmp_path / "proc"
    (proc / "7").mkdir(parents=True)
    (proc / "7" / "cgroup").write_text("0::/user.slice/user-1000.slice\n")
    (proc / "9").mkdir(parents=True)
    (proc / "9" / "cgroup").write_text(
        "0::/user.slice/user-1000.slice/trimum-agent/agent1\n"
    )
    return proc


def test_approval_caller_authorized_unit(tmp_path):
    from trimum_core.ipc_handler import PeerCredentials, approval_caller_authorized

    proc = _make_fake_proc(tmp_path)
    clean = PeerCredentials(pid=7, uid=1000, gid=1000)
    assert approval_caller_authorized(None, euid=1000, proc_root=proc) is False
    assert approval_caller_authorized(clean, euid=1000, proc_root=proc) is True
    assert (
        approval_caller_authorized(
            PeerCredentials(pid=7, uid=9999, gid=0), euid=1000, proc_root=proc
        )
        is False
    )  # uid 不符
    assert (
        approval_caller_authorized(
            PeerCredentials(pid=0, uid=1000, gid=0), euid=1000, proc_root=proc
        )
        is False
    )  # pid <= 0
    assert (
        approval_caller_authorized(
            PeerCredentials(pid=8, uid=1000, gid=0), euid=1000, proc_root=proc
        )
        is False
    )  # cgroup 读不到
    assert (
        approval_caller_authorized(
            PeerCredentials(pid=9, uid=1000, gid=0), euid=1000, proc_root=proc
        )
        is False
    )  # cgroup 含 delegated marker


def test_approval_caller_authorized_markers(monkeypatch, tmp_path):
    from trimum_core.ipc_handler import PeerCredentials, approval_caller_authorized

    proc = _make_fake_proc(tmp_path)
    clean = PeerCredentials(pid=7, uid=1000, gid=1000)
    # 显式 blocked_markers 覆盖默认
    assert (
        approval_caller_authorized(
            clean, euid=1000, proc_root=proc, blocked_markers=("user.slice",)
        )
        is False
    )
    # env marker：TRIMUM_DELEGATED_CGROUP_ROOT 非空 ⇒ 用其 strip 值
    monkeypatch.setenv("TRIMUM_DELEGATED_CGROUP_ROOT", "  my-agent  ")
    assert approval_caller_authorized(clean, euid=1000, proc_root=proc) is True
    (proc / "11").mkdir()
    (proc / "11" / "cgroup").write_text("0::/slice/my-agent/x\n")
    assert (
        approval_caller_authorized(
            PeerCredentials(pid=11, uid=1000, gid=0), euid=1000, proc_root=proc
        )
        is False
    )


# 8. peer_credentials_from_socket / contextvar ---------------------------------------


def test_peer_credentials_from_unix_socketpair():
    import socket as _socket

    from trimum_core.ipc_handler import peer_credentials_from_socket

    a, b = _socket.socketpair()
    try:
        peer = peer_credentials_from_socket(a)
        assert peer is not None
        assert peer.pid == os.getpid()
        assert peer.uid == os.geteuid()
        assert peer.gid == os.getgid()
    finally:
        a.close()
        b.close()


def test_peer_credentials_none_for_non_unix_and_contextvar_roundtrip():
    import socket as _socket

    from trimum_core.ipc_handler import (
        PeerCredentials,
        _current_peer,
        current_peer_credentials,
        peer_credentials_from_socket,
    )

    tcp = _socket.socket(_socket.AF_INET)
    try:
        assert peer_credentials_from_socket(tcp) is None
    finally:
        tcp.close()
    assert peer_credentials_from_socket(None) is None

    assert current_peer_credentials() is None
    token = _current_peer.set(PeerCredentials(pid=1, uid=2, gid=3))
    try:
        assert current_peer_credentials() == PeerCredentials(pid=1, uid=2, gid=3)
    finally:
        _current_peer.reset(token)
    assert current_peer_credentials() is None
