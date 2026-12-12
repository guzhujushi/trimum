"""tests for the one-shot approval request channel (A2).

全部用 `tmp_path` + `monkeypatch` 隔离，绝不许碰真 `~/.trimum`。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from trimum_core.approvals import (  # noqa: E402
    ApprovalChallenges,
    ApprovalStore,
    load_allow_rules,
    DEFAULT_TTL_SECONDS,
    STATUS_APPROVED,
    STATUS_CONSUMED,
    STATUS_DENIED,
    STATUS_EXPIRED,
    STATUS_PENDING,
    DIR_ENV,
    TTL_ENV,
)


def _make_home(tmp_path: Path, monkeypatch) -> Path:
    home = tmp_path / "home"
    monkeypatch.setenv("TRIMUM_HOME", str(home))
    return home


def test_request_writes_file_and_defaults(tmp_path, monkeypatch):
    home = _make_home(tmp_path, monkeypatch)
    store = ApprovalStore()
    assert store.directory == home / "approvals"

    rec = store.request(agent_id="a1", command="rm -rf x")
    path = store.directory / f"{rec.id}.json"
    assert path.is_file()
    on_disk = json.loads(path.read_text(encoding="utf-8"))
    assert on_disk["status"] == STATUS_PENDING
    assert on_disk["agent_id"] == "a1"
    assert rec.expires_at - rec.created_at == DEFAULT_TTL_SECONDS == 300.0


def test_env_dir_override(tmp_path, monkeypatch):
    home = _make_home(tmp_path, monkeypatch)  # 设成别处，验证 env 目录优先
    override = tmp_path / "elsewhere" / "approvals"
    monkeypatch.setenv(DIR_ENV, str(override))
    store = ApprovalStore()
    assert store.directory == override
    rec = store.request(command="ls")
    assert (override / f"{rec.id}.json").is_file()
    assert not (home / "approvals").exists()


def test_ttl_priority(tmp_path, monkeypatch):
    _make_home(tmp_path, monkeypatch)
    store = ApprovalStore()

    # 1) 显式参数最高
    assert store._parse_ttl(7.5) == 7.5
    # 2) env 次之（显式 None 时）
    monkeypatch.setenv(TTL_ENV, "120")
    assert store._parse_ttl(None) == 120.0
    assert store._parse_ttl(5) == 5.0  # 显式仍压 env
    # 3) 配置 `approvals.ttl_seconds`（config 文件不存在 ⇒ 落到默认）
    monkeypatch.delenv(TTL_ENV, raising=False)
    assert store._parse_ttl(None) == 300.0
    # 4) 非法值一律回 300
    for bad in ("abc", 0, -5):
        assert store._parse_ttl(bad) == DEFAULT_TTL_SECONDS
    monkeypatch.setenv(TTL_ENV, "xyz")
    assert store._parse_ttl(None) == DEFAULT_TTL_SECONDS


def test_decide_approve_then_consume_once(tmp_path, monkeypatch):
    store = ApprovalStore(tmp_path / "s")
    rec = store.request(command="chmod 777")
    assert store.decide(rec.id, approved=True).status == STATUS_APPROVED

    first = store.consume(rec.id)
    assert first.status == STATUS_CONSUMED
    assert first.used_at > 0

    second = store.consume(rec.id)
    assert second.status == STATUS_CONSUMED  # 不得再放行成 approved


def test_decide_deny(tmp_path, monkeypatch):
    store = ApprovalStore(tmp_path / "s")
    rec = store.request(command="kill -9 1")
    assert store.decide(rec.id, approved=False).status == STATUS_DENIED
    # fail-closed：终态不可翻回 approved
    assert store.decide(rec.id, approved=True).status == STATUS_DENIED


def test_expired_is_fail_closed(tmp_path, monkeypatch):
    now = [1000.0]
    store = ApprovalStore(tmp_path / "s", clock=lambda: now[0])
    rec = store.request(command="reboot", ttl=10.0)
    now[0] = 2000.0  # 让记录过期

    assert store.get(rec.id).status == STATUS_EXPIRED
    assert store.decide(rec.id, approved=True).status == STATUS_EXPIRED
    consumed = store.consume(rec.id)
    assert consumed.status == STATUS_EXPIRED
    assert consumed.status != STATUS_APPROVED


def test_list_pending_skips_broken_files(tmp_path, monkeypatch):
    store = ApprovalStore(tmp_path / "s")
    good = store.request(command="ls")
    (store.directory / "broken.json").write_text("{not json", encoding="utf-8")

    pending = store.list_pending()
    assert [r.id for r in pending] == [good.id]


def test_missing_request_returns_none(tmp_path, monkeypatch):
    store = ApprovalStore(tmp_path / "s")
    assert store.get("nope") is None
    assert store.decide("nope", approved=True) is None
    assert store.consume("nope") is None


def test_load_allow_rules_missing_and_broken(monkeypatch):
    # 无配置（Config 文件不存在）⇒ []
    class NoConfig:
        def get(self, key, default=None):
            return default

    assert load_allow_rules(NoConfig()) == []

    # approvals.allow 不是 list（字符串）⇒ []
    class BadTypeConfig:
        def get(self, key, default=None):
            assert key == "approvals.allow"
            return "not-a-list"

    assert load_allow_rules(BadTypeConfig()) == []

    # 列表里混入非 dict 元素 ⇒ 只留 dict
    class MixedConfig:
        def get(self, key, default=None):
            assert key == "approvals.allow"
            return [{"tool": "shell"}, "str", 3, None, {"tool": "shell", "cwd": "/srv"}]

    rules = load_allow_rules(MixedConfig())
    assert rules == [{"tool": "shell"}, {"tool": "shell", "cwd": "/srv"}]

    # 坏配置（get 抛异常）⇒ []（不许抛）
    class ExplodingConfig:
        def get(self, key, default=None):
            raise RuntimeError("bad config")

    assert load_allow_rules(ExplodingConfig()) == []

    # 缺省参数 + 无真实配置文件 ⇒ []（惰性导入的是 trimum_core.config.Config，patch 掉避免碰 ~/.trimum）
    import trimum_core.config as config_module

    monkeypatch.setattr(config_module, "Config", NoConfig)
    assert load_allow_rules() == []


def test_preauthorized_matching(tmp_path):
    class Cfg:
        def __init__(self, allow):
            self._allow = allow

        def get(self, key, default=None):
            assert key == "approvals.allow"
            return self._allow

    # tool 精确命中 + cwd 前缀命中 / 不命中
    store = ApprovalStore(tmp_path / "s", config=Cfg([{"tool": "shell", "cwd": "/srv/repo"}]))
    assert store.preauthorized(tool="shell", cwd="/srv/repo/sub") is True
    assert store.preauthorized(tool="git", cwd="/srv/repo/sub") is False
    assert store.preauthorized(tool="shell", cwd="/var") is False

    # 空串 = 任意：单独一条 {"tool": "", "cwd": ""} 命中任意
    any_store = ApprovalStore(tmp_path / "s_any", config=Cfg([{"tool": "", "cwd": ""}]))
    assert any_store.preauthorized(tool="anything", cwd="/wherever") is True

    # 只有 tool 规则（空 cwd = 任意目录）
    store2 = ApprovalStore(tmp_path / "s2", config=Cfg([{"tool": "shell"}]))
    assert store2.preauthorized(tool="shell", cwd="/any/dir") is True
    assert store2.preauthorized(tool="shell", cwd="") is True
    assert store2.preauthorized(tool="git", cwd="/any/dir") is False

    # 没有任何规则 ⇒ False
    store3 = ApprovalStore(tmp_path / "s3", config=Cfg([]))
    assert store3.preauthorized(tool="shell", cwd="/any/dir") is False
    assert store3.preauthorized() is False


def test_preauthorized_bad_config_is_false(tmp_path):
    class ExplodingConfig:
        def get(self, key, default=None):
            raise RuntimeError("bad config")

    store = ApprovalStore(tmp_path / "s", config=ExplodingConfig())
    # 异常一律 False（fail-closed，不许抛）
    assert store.preauthorized(tool="shell", cwd="/x") is False

    # 返回坏结构（dict 而非 list）⇒ False
    class BadStructConfig:
        def get(self, key, default=None):
            return {"tool": "shell"}

    store2 = ApprovalStore(tmp_path / "s", config=BadStructConfig())
    assert store2.preauthorized(tool="shell", cwd="/x") is False

    # 规则里 cwd 不是字符串 ⇒ startswith 抛异常 ⇒ False
    class WeirdRuleConfig:
        def get(self, key, default=None):
            return [{"tool": "shell", "cwd": None}]

    store3 = ApprovalStore(tmp_path / "s", config=WeirdRuleConfig())
    assert store3.preauthorized(tool="shell", cwd="/x") is False


def test_claim_once_first_true_then_false_and_persists(tmp_path):
    store = ApprovalStore(directory=tmp_path / "approvals")
    assert store.claim_once("run-1:wf:n1") is True
    assert store.claim_once("run-1:wf:n1") is False
    fresh = ApprovalStore(directory=tmp_path / "approvals")
    assert fresh.claim_once("run-1:wf:n1") is False  # 真落盘，新实例也领不到


def test_claim_once_fail_closed_on_bad_directory(tmp_path):
    blk = tmp_path / "blocked"
    blk.write_text("x", encoding="utf-8")
    assert ApprovalStore(directory=blk).claim_once("k") is False  # 目录是文件 ⇒ 不抛
    assert ApprovalStore(directory=tmp_path / "approvals").claim_once("") is False  # 空 key 不许领


def test_claim_once_does_not_pollute_pending_listing(tmp_path):
    store = ApprovalStore(directory=tmp_path / "approvals")
    assert store.claim_once("k") is True
    assert store.list_pending() == []
    assert [p for p in store.directory.glob("*.json")] == []  # 非递归：令牌在 claims/ 子目录


# ---------------------------------------------------------------------------
# ApprovalChallenges（G1 第二片）：一次性 / TTL / 覆盖 / discard / 并发
# ---------------------------------------------------------------------------


def test_challenges_issue_and_verify_once():
    c = ApprovalChallenges(clock=lambda: 1000.0)
    token = c.issue("a1")
    assert isinstance(token, str) and len(token) >= 32
    assert c.verify_and_consume("a1", token) is True
    # 一次性：第二次（即便 token 相同）必 False
    assert c.verify_and_consume("a1", token) is False


def test_challenges_wrong_id_does_not_consume():
    c = ApprovalChallenges(clock=lambda: 1000.0)
    token = c.issue("a1")
    # 错 id 不消费 a1
    assert c.verify_and_consume("a2", token) is False
    # 但错 token 会消费（一次性 fail-closed）：之后连正确 token 也不放行
    assert c.verify_and_consume("a1", "wrong-token") is False
    assert c.verify_and_consume("a1", token) is False


def test_challenges_ttl_expires():
    now = [1000.0]
    c = ApprovalChallenges(ttl_seconds=30.0, clock=lambda: now[0])
    token = c.issue("a1")
    now[0] = 1029.0
    assert c.verify_and_consume("a1", token) is True
    now[0] = 1030.0
    token = c.issue("a1")
    now[0] = 1030.0 + 30.5  # 过 TTL（严格大于 30.0）
    assert c.verify_and_consume("a1", token) is False


def test_challenges_reissue_overwrites_old():
    c = ApprovalChallenges(clock=lambda: 1000.0)
    old = c.issue("a1")
    new = c.issue("a1")
    assert old != new
    # 旧挑战已被覆盖：验证旧 token 失败（并消费掉该 id）
    assert c.verify_and_consume("a1", old) is False
    assert c.verify_and_consume("a1", new) is False


def test_challenges_discard_idempotent():
    c = ApprovalChallenges(clock=lambda: 1000.0)
    token = c.issue("a1")
    c.discard("a1")
    assert c.verify_and_consume("a1", token) is False
    c.discard("a1")  # 重复 discard 不抛
    c.discard("missing")  # 不存在不抛
    c.discard("")  # 空 id 不抛


def test_challenges_bad_inputs_never_raise():
    c = ApprovalChallenges(clock=lambda: 1000.0)
    assert c.issue("") == ""
    assert c.issue(123) == ""  # 类型错不抛
    assert c.verify_and_consume("", "x") is False
    assert c.verify_and_consume("a1", "") is False
    assert c.verify_and_consume(None, "x") is False
    assert c.verify_and_consume("a1", 5) is False


def test_challenges_ttl_resolution(tmp_path, monkeypatch):
    _make_home(tmp_path, monkeypatch)  # 隔离配置：无 desktop.bridge 键
    assert ApprovalChallenges(ttl_seconds=7.5).ttl_seconds == 7.5  # 显式最高
    assert ApprovalChallenges(ttl_seconds="abc").ttl_seconds == 120.0  # 坏值静默
    assert ApprovalChallenges(ttl_seconds=-1).ttl_seconds == 120.0  # 非正静默
    assert ApprovalChallenges().ttl_seconds == 120.0  # 配置缺失静默走默认


def test_challenges_concurrent_single_winner():
    import threading

    c = ApprovalChallenges(clock=lambda: 1000.0)
    token = c.issue("a1")
    results = []
    barrier = threading.Barrier(8)

    def worker():
        barrier.wait()
        results.append(c.verify_and_consume("a1", token))

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count(True) == 1  # 8 个线程各拿一次，只有一个真
