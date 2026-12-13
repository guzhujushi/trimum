"""G3 步骤③ — ``desktop/search_provider.py``（SearchProvider2）测试。

纯 stdlib + pytest；从不连真 D-Bus：注册测试要么注入 stub 总线，
要么用 ``sys.modules['gi'] = None`` 验证 fail-closed。
"""

from __future__ import annotations

import dataclasses
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from desktop.search_provider import (  # noqa: E402
    BUS_NAME,
    INTERFACE_NAME,
    OBJECT_PATH,
    SearchEntry,
    SearchIndex,
    SearchProviderLogic,
    register_search_provider,
)


def _index() -> SearchIndex:
    return SearchIndex(
        [
            SearchEntry("t1", "task", "Fix bug", "run 1"),
            SearchEntry("s1", "skill", "Deploy", "deploy helper"),
            SearchEntry("w1", "workflow", "Nightly report", "daily report"),
        ]
    )


# --- SearchEntry -------------------------------------------------------------


def test_entry_kind_validation():
    for kind in ("skill", "workflow", "session", "task", "result"):
        SearchEntry("id", kind, "t", "s")
    with pytest.raises(ValueError):
        SearchEntry("id", "note", "t", "s")
    with pytest.raises(ValueError):
        SearchEntry("id", "SKILL", "t", "s")


def test_entry_is_frozen():
    entry = SearchEntry("id", "task", "t", "s")
    with pytest.raises(dataclasses.FrozenInstanceError):
        entry.title = "other"


# --- SearchIndex -------------------------------------------------------------


def test_search_empty_or_whitespace_query_returns_empty():
    idx = _index()
    assert idx.search("") == []
    assert idx.search("   ") == []
    assert idx.search(None) == []
    assert idx.search(["fix"]) == []


def test_search_case_insensitive_substring_all_fields():
    idx = _index()
    assert [e.entry_id for e in idx.search("FIX BUG")] == ["t1"]
    assert [e.entry_id for e in idx.search("RUN 1")] == ["t1"]
    assert [e.entry_id for e in idx.search("T1")] == ["t1"]
    assert [e.entry_id for e in idx.search("no-such-term")] == []


def test_search_order_kind_then_title_then_id():
    idx = SearchIndex(
        [
            SearchEntry("r1", "result", "Alpha", ""),
            SearchEntry("sk2", "skill", "Beta", ""),
            SearchEntry("sk1", "skill", "alpha", ""),
            SearchEntry("w1", "workflow", "Alpha", ""),
            SearchEntry("z9", "session", "Gamma", ""),
        ]
    )
    assert [e.entry_id for e in idx.search("a")] == ["sk1", "sk2", "w1", "z9", "r1"]
    tie = SearchIndex(
        [
            SearchEntry("z1", "skill", "Same", ""),
            SearchEntry("a1", "skill", "same", ""),
        ]
    )
    assert [e.entry_id for e in tie.search("same")] == ["a1", "z1"]


def test_search_limit_fallback_and_cap():
    ten = SearchIndex([SearchEntry(f"e{i:02d}", "task", f"Item {i}", "") for i in range(10)])
    assert len(ten.search("item")) == 10
    assert len(ten.search("item", limit=3)) == 3
    assert len(ten.search("item", limit=0)) == 10
    assert len(ten.search("item", limit=-5)) == 10
    assert len(ten.search("item", limit=99)) == 10
    sixty = SearchIndex(
        [SearchEntry(f"c{i:02d}", "task", f"Cap {i}", "") for i in range(60)]
    )
    assert len(sixty.search("cap", limit=999)) == 50
    assert len(sixty.search("cap", limit=7)) == 7


def test_add_rejects_non_entry():
    with pytest.raises(TypeError):
        _index().add("not-an-entry")


# --- SearchProviderLogic ------------------------------------------------------


def test_ticket_expected_assertions():
    idx = SearchIndex([SearchEntry("t1", "task", "Fix bug", "run 1")])
    assert SearchProviderLogic(idx).get_initial_result_set(["fix"]) == ["t1"]
    assert SearchProviderLogic(idx).get_initial_result_set([]) == []


def test_initial_result_set_term_handling():
    logic = SearchProviderLogic(_index())
    assert logic.get_initial_result_set("fix") == []
    assert logic.get_initial_result_set(None) == []
    assert logic.get_initial_result_set(["", "  "]) == []
    assert logic.get_initial_result_set(["fix", 7, "bug"]) == ["t1"]
    assert logic.get_initial_result_set(["deploy", "helper"]) == ["s1"]


def test_subsearch_result_set():
    logic = SearchProviderLogic(_index())
    previous = logic.get_initial_result_set(["e"])
    assert previous == ["s1", "w1"]
    assert logic.get_subsearch_result_set(previous, ["deploy"]) == ["s1"]
    assert logic.get_subsearch_result_set(["s1"], ["report"]) == []
    assert logic.get_subsearch_result_set(["s1"], []) == []
    assert logic.get_subsearch_result_set(["s1"], None) == []
    assert logic.get_subsearch_result_set("s1", ["a"]) == []


def test_result_metas():
    logic = SearchProviderLogic(_index())
    assert logic.get_result_metas(["t1", "nope", "s1"]) == [
        {"id": "t1", "name": "Fix bug", "description": "run 1"},
        {"id": "s1", "name": "Deploy", "description": "deploy helper"},
    ]
    assert logic.get_result_metas("t1") == []
    assert logic.get_result_metas(["t1", 7, None]) == [
        {"id": "t1", "name": "Fix bug", "description": "run 1"}
    ]


def test_activate_returns_id_only():
    logic = SearchProviderLogic(_index())
    assert logic.activate_result("t1", ["fix"]) == "t1"
    assert logic.activate_result("nope", ["fix"]) is None
    assert logic.activate_result("", ["fix"]) is None
    assert logic.activate_result(None, ["fix"]) is None


# --- register_search_provider --------------------------------------------------


def test_register_fail_closed_without_gi(monkeypatch):
    monkeypatch.setitem(sys.modules, "gi", None)
    with pytest.raises(RuntimeError, match="gi unavailable"):
        register_search_provider(_index())


def _install_fake_gi(monkeypatch):
    """向 ``sys.modules`` 注入假 ``gi`` / ``gi.repository``，只覆盖本模块用到的 gi 面。

    假 ``Variant`` 记录 format + value 且 unpack 返回 value；
    返回假 ``_Variant`` 类供测试构造参数 Variant。
    """
    import types

    class _Variant:
        def __init__(self_inner, format, value):
            self_inner.format = format
            self_inner.value = value

        def unpack(self_inner):
            return self_inner.value

        def __eq__(self_inner, other):
            return (
                isinstance(other, _Variant)
                and self_inner.format == other.format
                and self_inner.value == other.value
            )

        def __hash__(self_inner):
            return hash((self_inner.format, repr(self_inner.value)))

    class _DBusNodeInfo:
        @staticmethod
        def new_for_xml(xml):
            iface = types.SimpleNamespace(name="org.gnome.Shell.SearchProvider2")
            return types.SimpleNamespace(interfaces=[iface])

    class _GlibError(Exception):
        pass

    def _require_version(namespace, version):
        assert (namespace, version) == ("Gio", "2.0")

    def _no_real_bus(bus_type, cancellable):
        raise AssertionError("tests must inject bus; real bus_get_sync forbidden")

    gi_module = types.ModuleType("gi")
    gi_module.require_version = _require_version
    repository = types.ModuleType("gi.repository")
    repository.Gio = types.SimpleNamespace(
        Variant=_Variant,
        DBusNodeInfo=_DBusNodeInfo,
        BusNameOwnerFlags=types.SimpleNamespace(ALLOW_REPLACEMENT=2),
        DBusCallFlags=types.SimpleNamespace(NONE=0),
        BusType=types.SimpleNamespace(SESSION=2),
        bus_get_sync=_no_real_bus,
    )
    repository.GLib = types.SimpleNamespace(Variant=_Variant, Error=_GlibError)
    gi_module.repository = repository
    monkeypatch.setitem(sys.modules, "gi", gi_module)
    monkeypatch.setitem(sys.modules, "gi.repository", repository)
    return _Variant


class _Invocation:
    returned = None

    def return_value(self_inner, value):
        self_inner.returned = value


def test_register_with_stub_bus(monkeypatch):
    _Variant = _install_fake_gi(monkeypatch)
    calls: dict = {"unregistered": []}

    class _Bus:
        def call_sync(
            self_inner,
            bus_name,
            object_path,
            interface_name,
            method_name,
            parameters,
            reply_type,
            flags,
            timeout,
            cancellable,
        ):
            # 真实 call_sync 九参签名；逐项断言。
            assert bus_name == "org.freedesktop.DBus"
            assert object_path == "/org/freedesktop/DBus"
            assert interface_name == "org.freedesktop.DBus"
            assert method_name == "RequestName"
            assert parameters.format == "(su)"
            assert parameters.value[0] == BUS_NAME
            assert reply_type is None
            assert flags == 0
            assert timeout == -1
            assert cancellable is None
            return None

        def register_object(
            self_inner,
            object_path,
            interface_info,
            method_call_closure,
            get_property_closure,
            set_property_closure,
        ):
            # 真实 register_object 五参签名；保存七参 method_call_closure。
            assert object_path == OBJECT_PATH
            assert interface_info.name == INTERFACE_NAME
            assert get_property_closure is None
            assert set_property_closure is None
            calls["method_call_closure"] = method_call_closure
            return 42

        def unregister_object(self_inner, registration_id):
            calls["unregistered"].append(registration_id)

    reg = register_search_provider(_index(), bus=_Bus())
    closure = calls["method_call_closure"]

    def _call(method_name, params_format, params_value):
        invocation = _Invocation()
        closure(
            None,
            None,
            None,
            None,
            method_name,
            _Variant(params_format, params_value),
            invocation,
        )
        return invocation.returned

    initial = _call("GetInitialResultSet", "(as)", (["fix"],))
    assert initial.format == "(as)"
    assert initial.unpack() == (["t1"],)
    assert _call("GetInitialResultSet", "(as)", ([],)).unpack() == ([],)
    subsearch = _call("GetSubsearchResultSet", "(asas)", (["t1", "s1"], ["deploy"]))
    assert subsearch.format == "(as)"
    assert subsearch.unpack() == (["s1"],)
    metas = _call("GetResultMetas", "(as)", (["t1", "nope"],))
    assert metas.format == "(aa{sv})"
    assert metas.unpack() == (
        [
            {
                "id": _Variant("s", "t1"),
                "name": _Variant("s", "Fix bug"),
                "description": _Variant("s", "run 1"),
            }
        ],
    )
    assert _call("ActivateResult", "(sasu)", ("t1", ["fix"], 0)) is None
    assert _call("LaunchSearch", "(asu)", (["idle"], 0)) is None

    reg.unregister()
    assert calls["unregistered"] == [42]
    reg.unregister()
    assert calls["unregistered"] == [42]


# --- 模块纪律 ------------------------------------------------------------------


def test_module_has_no_network_llm_or_top_level_gi():
    source = (_ROOT / "desktop" / "search_provider.py").read_text(encoding="utf-8")
    top_level_imports = [
        line
        for line in source.splitlines()
        if line
        and not line.startswith((" ", "\t", "#"))
        and (line.startswith("import ") or line.startswith("from "))
    ]
    banned = {"gi", "urllib", "http", "socket", "subprocess", "requests", "shutil", "os"}
    for line in top_level_imports:
        module = line.split()[1].split(".")[0]
        assert module not in banned, line
