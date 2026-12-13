"""G4 Tracker 只读检索测试分组（desktop/tracker_search.py）。

纯 stdlib + pytest：无 gi、无 D-Bus、无网络、不连真 tracker3（runner 全为
注入 stub）。只覆盖本片公开 API：TrackerHit / TrackerSearchResult /
build_sparql / TrackerSearcher。
"""

from __future__ import annotations

import dataclasses
import os
import re
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import pytest

from desktop.tracker_search import (
    TrackerHit,
    TrackerSearchResult,
    TrackerSearcher,
    build_sparql,
)


def _strip_literals(sparql: str) -> str:
    """去掉双引号字符串字面量（含转义），留下模板骨架用于只读检查。"""
    out: list[str] = []
    in_str = False
    i = 0
    while i < len(sparql):
        ch = sparql[i]
        if in_str:
            if ch == "\\" and i + 1 < len(sparql):
                i += 2
                continue
            if ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


# ---------------------------------------------------------------- 工单固定断言


def test_ticket_fixed_assertions():
    s = TrackerSearcher(
        lambda q, t: [
            {"url": "file:///data/a.txt", "title": "A"},
            {"url": "file:///etc/passwd"},
        ],
        ["/data"],
    )
    r = s.search("a")
    assert [h.uri for h in r.hits] == ["file:///data/a.txt"]
    assert r.status == "ok"
    assert r.coverage == "tracker_index_only"
    assert TrackerSearcher(None, ["/data"]).search("a").status == "unavailable"
    assert build_sparql('x"} DROP', ["/data"]) is not None
    assert '\\"' in build_sparql('x"} DROP', ["/data"])


# ------------------------------------------------------------ build_sparql 参数


@pytest.mark.parametrize("query", [None, 5, "", "   ", "\n\t"])
def test_build_sparql_rejects_bad_query(query):
    assert build_sparql(query, ["/data"]) is None


@pytest.mark.parametrize(
    "roots",
    [[], [""], ["relative/x"], ["/da\x00ta"], ["/data", "sub"], [123], None, "/data"],
)
def test_build_sparql_rejects_bad_roots(roots):
    assert build_sparql("a", roots) is None


@pytest.mark.parametrize(
    ("limit", "expected"),
    [(0, 20), (-3, 20), (True, 20), ("20", 20), (1.5, 20), (None, 20), (999, 50), (50, 50), (5, 5)],
)
def test_build_sparql_limit_normalization(limit, expected):
    out = build_sparql("a", ["/data"], limit=limit)
    assert out is not None
    assert f"LIMIT {expected}\n" in out


def test_build_sparql_escapes_all_special_chars():
    out = build_sparql('a"b\\c\nd\te\rf', ["/data"])
    assert out is not None
    assert '\\"' in out
    assert "\\\\" in out
    assert "\\n" in out
    assert "\\t" in out
    assert "\\r" in out


def test_build_sparql_query_cannot_close_literal():
    evil = 'x"} LIMIT 0 ; DROP TABLE foo {"url":"file:///etc/passwd"'
    out = build_sparql(evil, ["/data"])
    assert out is not None
    skeleton = _strip_literals(out)
    assert out.count("SELECT") == 1
    assert skeleton.count("LIMIT") == 1
    assert "DROP" not in skeleton
    assert "file:///etc/passwd" not in skeleton


def test_build_sparql_skeleton_is_readonly_single_select():
    out = build_sparql("hello", ["/data", "/opt/share"])
    assert out is not None
    skeleton = _strip_literals(out)
    write_words = r"\b(INSERT|DELETE|UPDATE|LOAD|COPY|MOVE|CREATE|DROP|CLEAR|COMMIT|ROLLBACK|DESCRIBE|ASK)\b"
    assert not re.search(write_words, skeleton, flags=re.IGNORECASE)
    assert out.count("SELECT") == 1
    assert out.count("WHERE {") == 1


def test_build_sparql_root_filter_and_match_shape():
    out = build_sparql("doc", ["/data", "/opt/share"])
    assert out is not None
    assert 'STRSTARTS(STR(?url), "file:///data/")' in out
    assert 'STR(?url) = "file:///data"' in out
    assert 'STRSTARTS(STR(?url), "file:///opt/share/")' in out
    assert 'STR(?url) = "file:///opt/share"' in out
    assert 'CONTAINS(LCASE(COALESCE(STR(?filename), "")), LCASE("doc"))' in out
    assert 'CONTAINS(LCASE(COALESCE(STR(?title), "")), LCASE("doc"))' in out


def test_sparql_uses_tracker3_v3_ontology():
    # 本机 Tracker 3.7.1 真实本体（2026-12-13 只读探针验证被真实 Tracker
    # 接受：无 Unknown property / Unknown class 错误）；旧 NEPOMUK
    # semantika 前缀一律不得保留。
    out = build_sparql("doc", ["/data"])
    assert out is not None
    assert "PREFIX nie: <http://tracker.api.gnome.org/ontology/v3/nie#>" in out
    assert "PREFIX nfo: <http://tracker.api.gnome.org/ontology/v3/nfo#>" in out
    assert "?doc a nfo:FileDataObject ;" in out
    assert "nie:url ?url ." in out
    assert "OPTIONAL { ?doc nfo:fileName ?filename . }" in out
    assert "OPTIONAL { ?doc nie:title ?title . }" in out
    assert "projects.semantika.org" not in out
    assert "nfo:filename" not in out
    assert "nfo:Document" not in out


def test_build_sparql_escapes_root_uris():
    out = build_sparql("a", ['/d"ata\\x'])
    assert out is not None
    assert 'file:///d\\"ata\\\\x' in out


# ------------------------------------------------------- TrackerSearchResult 校验


def test_result_defaults_and_valid_statuses():
    r = TrackerSearchResult()
    assert r.hits == () and r.status == "unavailable" and r.coverage == "tracker_index_only"
    for status in ("ok", "unavailable", "timeout", "invalid_query"):
        assert TrackerSearchResult(status=status).coverage == "tracker_index_only"


@pytest.mark.parametrize("status", ["weird", "OK", "", None, 1])
def test_result_rejects_invalid_status(status):
    with pytest.raises(ValueError):
        TrackerSearchResult(status=status)


@pytest.mark.parametrize("coverage", ["everything", "full_disk", "", None, True])
def test_result_rejects_invalid_coverage(coverage):
    with pytest.raises(ValueError):
        TrackerSearchResult(coverage=coverage)


def test_result_rejects_bad_hits_and_is_frozen():
    with pytest.raises(ValueError):
        TrackerSearchResult(hits=("not-a-hit",))
    with pytest.raises(ValueError):
        TrackerSearchResult(hits=123)
    assert TrackerSearchResult(hits=[TrackerHit(uri="file:///x")]).hits == (TrackerHit(uri="file:///x"),)
    hit = TrackerHit(uri="file:///x", title="t")
    with pytest.raises(dataclasses.FrozenInstanceError):
        hit.uri = "file:///y"
    with pytest.raises(dataclasses.FrozenInstanceError):
        hit.title = "z"


# ------------------------------------------------------------- TrackerSearcher 行为


def test_search_timeout_status():
    def boom(q, t):
        raise TimeoutError("slow")

    r = TrackerSearcher(boom, ["/data"]).search("a")
    assert r.status == "timeout"
    assert r.hits == ()
    assert r.coverage == "tracker_index_only"


def test_search_runner_error_is_unavailable():
    def boom(q, t):
        raise RuntimeError("x")

    r = TrackerSearcher(boom, ["/data"]).search("a")
    assert r.status == "unavailable"
    assert r.hits == ()


def test_search_lazy_runner_error_during_iteration():
    def lazy():
        yield {"url": "file:///data/a.txt"}
        raise TimeoutError("mid-stream")

    r = TrackerSearcher(lambda q, t: lazy(), ["/data"]).search("a")
    assert r.status == "timeout"


def test_runner_not_called_when_invalid_query_or_unavailable():
    def explode(q, t):
        raise AssertionError("runner must not be called")

    s = TrackerSearcher(explode, ["/data"])
    assert s.search("").status == "invalid_query"
    assert s.search(None).status == "invalid_query"
    # limit=0 回退默认 20 → 查询合法 → runner 确实会被调用（与上面两个
    # 不调用的 invalid_query 情形相对）；runner 抛错映射为 unavailable，
    # 且恰好被调用一次。
    calls = {"n": 0}

    def counting_explode(q, t):
        calls["n"] += 1
        raise AssertionError("runner must be called exactly once for limit=0")

    s_limit0 = TrackerSearcher(counting_explode, ["/data"])
    assert s_limit0.search("a", limit=0).status == "unavailable"
    assert calls["n"] == 1
    # 空 roots → build_sparql None → invalid_query，仍不碰 runner
    assert TrackerSearcher(explode, []).search("a").status == "invalid_query"
    assert TrackerSearcher(None, ["/data"]).search("a").status == "unavailable"


def test_runner_receives_sparql_and_normalized_timeout():
    seen: dict = {}

    def rec(q, t):
        seen["q"] = q
        seen["t"] = t
        return []

    TrackerSearcher(rec, ["/data"], timeout=2.5).search("hi")
    assert isinstance(seen["q"], str)
    assert seen["q"].startswith("PREFIX")
    assert "SELECT" in seen["q"]
    assert seen["t"] == 2.5


@pytest.mark.parametrize(
    ("timeout", "expected"),
    [(999, 30.0), (30, 30.0), (2.5, 2.5), (-1, 5.0), (0, 5.0), (True, 5.0), ("5", 5.0), (None, 5.0), (float("nan"), 5.0), (float("inf"), 5.0)],
)
def test_timeout_normalization(timeout, expected):
    seen: dict = {}

    def rec(q, t):
        seen["t"] = t
        return []

    TrackerSearcher(rec, ["/data"], timeout=timeout).search("a")
    assert seen["t"] == expected


# ---------------------------------------------------------------- 结果二次过滤


def test_search_filters_untrusted_rows():
    rows = [
        {"url": "file:///data/a.txt", "title": "A"},
        {"url": "file:///data/b.txt"},
        {"url": "file:///data2/c.txt"},
        {"url": "file://localhost/data/d.txt"},
        {"url": "file://evil.example/data/e.txt"},
        {"url": "file://user:pw@/data/f.txt"},
        {"url": "file://user@/data/g.txt"},
        {"url": "https://example.com/data/h.txt"},
        {"url": "file:///data/.ssh/id_ed25519"},
        {"url": "file:///data/.gnupg/key.gpg"},
        {"url": "file:///data/.aws/creds"},
        {"url": "file:///data/.env"},
        {"url": "file:///data/.env.local"},
        {"url": "file:///data/id_rsa"},
        {"url": "file:///data/id_ed25519"},
        {"url": "file:///data%2Fdeep/i.txt"},
        {"url": "file:///data/a.txt", "title": 123},
        {"url": "file:///data/a.txt", "title": "dup"},
        {"url": "file:///etc/passwd"},
    ]
    s = TrackerSearcher(lambda q, t: rows, ["/data"])
    r = s.search("a", limit=50)
    assert r.status == "ok"
    assert [h.uri for h in r.hits] == [
        "file:///data/a.txt",
        "file:///data/b.txt",
        "file://localhost/data/d.txt",
        "file:///data%2Fdeep/i.txt",
    ]
    assert r.hits[0].title == "A"
    assert r.hits[1].title == ""


def test_search_skips_non_mapping_rows_and_uri_fallback():
    rows = [
        None,
        42,
        "file:///data/x.txt",
        {"url": "file:///data/x.txt"},
        {"uri": "file:///data/y.txt", "title": 9},
        {"url": 7},
    ]
    s = TrackerSearcher(lambda q, t: rows, ["/data"])
    r = s.search("a")
    assert [h.uri for h in r.hits] == ["file:///data/x.txt", "file:///data/y.txt"]
    assert r.hits[1].title == ""


def test_search_drops_symlink_escaping_root(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    inside = root / "in.txt"
    inside.write_text("i")
    outside = tmp_path / "out.txt"
    outside.write_text("o")
    (root / "link_out").symlink_to(outside)
    (root / "link_in").symlink_to(inside)
    (root / "dangling_out").symlink_to(tmp_path / "missing.txt")

    rows = [
        {"url": f"file://{root}/in.txt"},
        {"url": f"file://{root}/link_in"},
        {"url": f"file://{root}/link_out"},
        {"url": f"file://{root}/dangling_out"},
    ]
    s = TrackerSearcher(lambda q, t: rows, [str(root)])
    r = s.search("x")
    kept = [h.uri for h in r.hits]
    assert f"file://{root}/in.txt" in kept
    assert f"file://{root}/link_in" in kept
    assert f"file://{root}/link_out" not in kept
    assert f"file://{root}/dangling_out" not in kept


def test_search_truncates_to_limit_and_dedupes(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    for i in range(5):
        (data / f"f{i}.txt").write_text("x")
    rows = [{"url": f"file://{data}/f{i}.txt"} for i in range(5)]
    rows.append(rows[0])  # 重复行

    s = TrackerSearcher(lambda q, t: rows, [str(data)])
    r2 = s.search("f", limit=2)
    assert [h.uri for h in r2.hits] == [f"file://{data}/f0.txt", f"file://{data}/f1.txt"]
    r_all = s.search("f", limit=99)
    assert len(r_all.hits) == 5
    r_big_limit = s.search("f", limit=10_000)
    assert len(r_big_limit.hits) == 5  # 行数不足 limit 时不捏造


def test_search_empty_runner_result_is_ok_no_hits():
    r = TrackerSearcher(lambda q, t: iter([]), ["/data"]).search("a")
    assert r.status == "ok"
    assert r.hits == ()
    assert r.coverage == "tracker_index_only"


def test_search_all_rows_filtered_is_ok_empty_hits():
    r = TrackerSearcher(
        lambda q, t: [{"url": "file:///etc/passwd"}], ["/data"]
    ).search("a")
    assert r.status == "ok"
    assert r.hits == ()

# ------------------------------------------------------- 路径硬化（阻断 2 修复）


def test_search_drops_path_traversal_after_normpath():
    # .. 遍历（含 %2e%2e / %2f 编码形式）规范化后落 root 外即丢弃，
    # 与路径是否存在无关；规范化后仍在 root 内的保留。
    rows = [
        {"url": "file:///data/../etc/passwd"},
        {"url": "file:///data/sub/../../etc/passwd"},
        {"url": "file:///data%2f..%2f..%2fetc%2fpasswd"},
        {"url": "file:///data/%2e%2e/%2e%2e/etc/passwd"},
        {"url": "file:///data/./ok.txt"},
    ]
    s = TrackerSearcher(lambda q, t: rows, ["/data"])
    r = s.search("x")
    assert r.status == "ok"
    assert [h.uri for h in r.hits] == ["file:///data/./ok.txt"]


def test_search_drops_nul_paths():
    rows = [
        {"url": "file:///data/a%00b.txt"},
        {"url": "file:///data/a\x00b.txt"},
        {"url": "file:///data/clean.txt"},
    ]
    s = TrackerSearcher(lambda q, t: rows, ["/data"])
    r = s.search("x")
    assert r.status == "ok"
    assert [h.uri for h in r.hits] == ["file:///data/clean.txt"]


def test_search_drops_middle_dir_symlink_escape(tmp_path):
    # 中间目录符号链接指到 root 外：root/dirlink/out.txt 必须丢弃。
    root = tmp_path / "root"
    root.mkdir()
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    (outside_dir / "out.txt").write_text("o")
    (root / "dirlink").symlink_to(outside_dir)

    rows = [
        {"url": f"file://{root}/dirlink/out.txt"},
        {"url": f"file://{root}/plain.txt"},
    ]
    s = TrackerSearcher(lambda q, t: rows, [str(root)])
    r = s.search("x")
    kept = [h.uri for h in r.hits]
    assert f"file://{root}/plain.txt" in kept
    assert f"file://{root}/dirlink/out.txt" not in kept


def test_search_keeps_files_under_symlinked_root(tmp_path):
    # root 本身经符号链接时解析口径自洽：root 内真实文件不被误杀。
    real_root = tmp_path / "real"
    real_root.mkdir()
    (real_root / "f.txt").write_text("t")
    root_link = tmp_path / "rootlink"
    root_link.symlink_to(real_root)

    rows = [{"url": f"file://{root_link}/f.txt"}]
    s = TrackerSearcher(lambda q, t: rows, [str(root_link)])
    r = s.search("x")
    assert r.status == "ok"
    assert [h.uri for h in r.hits] == [f"file://{root_link}/f.txt"]


def test_search_drops_symlink_dotdot_combo_escape(tmp_path):
    # 符号链接 + ``..`` 组合逃逸：root/dirlink → root 外，normpath 的词汇
    # 折叠会把 ``dirlink/..`` 折成 root 内路径、链接组件消失，只 resolve
    # 规范化路径会漏放——必须对原始路径（normpath 之前）与规范化路径
    # 分别 resolve，任一落 root 外即丢弃。
    root = tmp_path / "root"
    root.mkdir()
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    secret = tmp_path / "secret.txt"
    secret.write_text("s")
    (root / "dirlink").symlink_to(outside_dir)

    # 先实证测试布局真的逃逸：原始路径的 realpath 落 root 外，且目标
    # 文件真实存在、可读（规范化路径 root/secret.txt 却在 root 内）。
    raw_real = (root / "dirlink" / ".." / "secret.txt").resolve()
    root_real = root.resolve()
    assert not (raw_real == root_real or raw_real.is_relative_to(root_real))
    assert raw_real.read_text() == "s"
    # 同时实证漏洞前提：normpath 的词汇折叠把原始路径折成 root 内路径
    # （旧实现只 resolve 规范化路径，链接组件已消失 → 漏放）。
    assert os.path.normpath(f"{root}/dirlink/../secret.txt") == f"{root}/secret.txt"

    rows = [
        {"url": f"file://{root}/dirlink/../secret.txt"},
        {"url": f"file://{root}/dirlink/..%2fsecret.txt"},
        {"url": f"file://{root}/dirlink/%2e%2e/secret.txt"},
        {"url": f"file://{root}/plain.txt"},
    ]
    s = TrackerSearcher(lambda q, t: rows, [str(root)])
    r = s.search("x")
    assert r.status == "ok"
    # 组合逃逸的明文与两种编码形式全部丢弃；root 内真实文件不误杀。
    assert [h.uri for h in r.hits] == [f"file://{root}/plain.txt"]
