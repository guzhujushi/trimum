"""GNOME Shell SearchProvider2 — 本地检索逻辑与最小 D-Bus 导出（G3 步骤③）。

检索对象：Skill / Workflow / 会话 / 任务 / 结果，纯本地目录检索；
无网络、无模型、无其他 provider 依赖——空/空白 query 恒返回空结果，
空闲调用（``LaunchSearch``）是 no-op，空闲不触发任何后台检索。

模块顶层禁止 ``import gi``；仅 ``register_search_provider`` 内 lazy import，
gi 不可用时抛 ``RuntimeError("gi unavailable")``（fail-closed）。
"""

from __future__ import annotations

from dataclasses import dataclass

__all__ = [
    "BUS_NAME",
    "INTERFACE_NAME",
    "KIND_ORDER",
    "OBJECT_PATH",
    "SearchEntry",
    "SearchIndex",
    "SearchProviderLogic",
    "SearchProviderRegistration",
    "register_search_provider",
]

INTERFACE_NAME = "org.gnome.Shell.SearchProvider2"
BUS_NAME = "io.github.guzhujushi.Trimum.SearchProvider"
OBJECT_PATH = "/io/github/guzhujushi/Trimum/SearchProvider"

KIND_ORDER = ("skill", "workflow", "session", "task", "result")
_KIND_RANK = {kind: rank for rank, kind in enumerate(KIND_ORDER)}
_DEFAULT_LIMIT = 10
_MAX_LIMIT = 50


@dataclass(frozen=True)
class SearchEntry:
    """单条本地检索目标；``kind`` 只认 :data:`KIND_ORDER`。"""

    entry_id: str
    kind: str
    title: str
    subtitle: str

    def __post_init__(self) -> None:
        if self.kind not in _KIND_RANK:
            raise ValueError(f"invalid SearchEntry kind: {self.kind!r}")


def _clean_limit(limit: object) -> int:
    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        return _DEFAULT_LIMIT
    return min(limit, _MAX_LIMIT)


def _clean_terms(terms: object) -> list[str]:
    if not isinstance(terms, list):
        return []
    return [term for term in terms if isinstance(term, str) and term.strip()]


def _index_entries(index: object) -> list[SearchEntry]:
    entries = getattr(index, "_entries", None)
    if not isinstance(entries, list):
        return []
    return [entry for entry in entries if isinstance(entry, SearchEntry)]


class SearchIndex:
    """对 :class:`SearchEntry` 的本地索引（title / subtitle / entry_id，大小写不敏感子串）。"""

    def __init__(self, entries=()) -> None:
        self._entries: list[SearchEntry] = []
        for entry in entries:
            self.add(entry)

    def add(self, entry: SearchEntry) -> None:
        if not isinstance(entry, SearchEntry):
            raise TypeError("SearchIndex.add expects a SearchEntry")
        self._entries.append(entry)

    def search(self, query: object, *, limit: object = _DEFAULT_LIMIT) -> list[SearchEntry]:
        if not isinstance(query, str):
            return []
        needle = query.strip().lower()
        if not needle:
            return []
        matches = [
            entry
            for entry in self._entries
            if needle in entry.entry_id.lower()
            or needle in entry.title.lower()
            or needle in entry.subtitle.lower()
        ]
        matches.sort(key=lambda e: (_KIND_RANK[e.kind], e.title.lower(), e.entry_id))
        return matches[: _clean_limit(limit)]


class SearchProviderLogic:
    """``org.gnome.Shell.SearchProvider2`` 方法的纯逻辑实现（无总线依赖，纯本地）。"""

    def __init__(self, index: object) -> None:
        self._index = index

    def get_initial_result_set(self, terms: object) -> list[str]:
        parts = _clean_terms(terms)
        if not parts:
            return []
        return [entry.entry_id for entry in self._index.search(" ".join(parts))]

    def get_subsearch_result_set(self, previous: object, terms: object) -> list[str]:
        parts = _clean_terms(terms)
        if not parts:
            return []
        if not isinstance(previous, list):
            previous = []
        allowed = {item for item in previous if isinstance(item, str)}
        return [
            entry.entry_id
            for entry in self._index.search(" ".join(parts))
            if entry.entry_id in allowed
        ]

    def _lookup(self, entry_id: object) -> SearchEntry | None:
        if not isinstance(entry_id, str) or not entry_id:
            return None
        for entry in reversed(_index_entries(self._index)):
            if entry.entry_id == entry_id:
                return entry
        return None

    def get_result_metas(self, ids: object) -> list[dict]:
        if not isinstance(ids, list):
            return []
        metas: list[dict] = []
        for item in ids:
            entry = self._lookup(item)
            if entry is None:
                continue
            metas.append({"id": item, "name": entry.title, "description": entry.subtitle})
        return metas

    def activate_result(self, entry_id: object, terms: object) -> str | None:
        # 只把 entry_id 交回调用方供 Shell 侧自行打开；不执行任务、不审批、不提交。
        entry = self._lookup(entry_id)
        return entry.entry_id if entry is not None else None


class SearchProviderRegistration:
    """会话总线导出的句柄；:meth:`unregister` 摘除（幂等）。"""

    def __init__(self, bus: object, registration_id: object) -> None:
        self._bus = bus
        self._registration_id = registration_id

    def unregister(self) -> None:
        if self._registration_id is None:
            return
        self._bus.unregister_object(self._registration_id)
        self._registration_id = None


_SEARCH_PROVIDER_XML = """<node>
  <interface name="org.gnome.Shell.SearchProvider2">
    <method name="GetInitialResultSet">
      <arg type="as" direction="in"/>
      <arg type="as" direction="out"/>
    </method>
    <method name="GetSubsearchResultSet">
      <arg type="as" direction="in"/>
      <arg type="as" direction="in"/>
      <arg type="as" direction="out"/>
    </method>
    <method name="GetResultMetas">
      <arg type="as" direction="in"/>
      <arg type="aa{sv}" direction="out"/>
    </method>
    <method name="ActivateResult">
      <arg type="s" direction="in"/>
      <arg type="as" direction="in"/>
      <arg type="u" direction="in"/>
    </method>
    <method name="LaunchSearch">
      <arg type="as" direction="in"/>
      <arg type="u" direction="in"/>
    </method>
  </interface>
</node>
"""


def register_search_provider(index: object, *, bus: object = None) -> SearchProviderRegistration:
    """在会话总线上导出 ``SearchProvider2`` 对象，返回注册句柄。

    ``bus`` 可注入 ``Gio.DBusConnection``（测试传 stub 即可，不依赖真机总线）；
    缺省取会话总线。gi 不可用时抛 ``RuntimeError("gi unavailable")``。
    """
    try:
        import gi

        gi.require_version("Gio", "2.0")
        from gi.repository import Gio, GLib
    except ImportError as exc:
        raise RuntimeError("gi unavailable") from exc

    logic = SearchProviderLogic(index)

    def _unpack(params: object) -> object:
        try:
            return params.unpack()
        except Exception:
            return None

    def _on_method_call(
        connection: object,
        sender: object,
        object_path: object,
        interface_name: object,
        method_name: object,
        parameters: object,
        invocation: object,
    ) -> None:
        # 真实 Gio method_call_closure 七参签名；按 method_name 分发到现有 logic。
        value = _unpack(parameters)
        args = value if isinstance(value, (tuple, list)) else []
        if method_name == "GetInitialResultSet":
            ids = logic.get_initial_result_set(args[0] if args else [])
            invocation.return_value(GLib.Variant("(as)", (ids,)))
        elif method_name == "GetSubsearchResultSet":
            previous = args[0] if len(args) > 0 else []
            terms = args[1] if len(args) > 1 else []
            ids = logic.get_subsearch_result_set(previous, terms)
            invocation.return_value(GLib.Variant("(as)", (ids,)))
        elif method_name == "GetResultMetas":
            payload = [
                {key: GLib.Variant("s", meta[key]) for key in ("id", "name", "description")}
                for meta in logic.get_result_metas(args[0] if args else [])
            ]
            invocation.return_value(GLib.Variant("(aa{sv})", (payload,)))
        elif method_name in ("ActivateResult", "LaunchSearch"):
            # 只应答：不执行、不审批、不提交（LaunchSearch 刻意 no-op）。
            invocation.return_value(None)
        # 未知 method：直接 return。接口 XML 只声明上面五个方法，真实总线
        # 会先按 XML 以 UnknownMethod 拒绝未声明方法，回调不会收到，
        # 此分支纯防御，正常不可达。

    if bus is None:
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)

    try:
        bus.call_sync(
            "org.freedesktop.DBus",
            "/org/freedesktop/DBus",
            "org.freedesktop.DBus",
            "RequestName",
            GLib.Variant("(su)", (BUS_NAME, int(Gio.BusNameOwnerFlags.ALLOW_REPLACEMENT))),
            None,
            Gio.DBusCallFlags.NONE,
            -1,
            None,
        )
    except GLib.Error:
        # 名字已被其他实例持有：本连接导出仍有效，继续导出而不是 fail-closed。
        pass

    node = Gio.DBusNodeInfo.new_for_xml(_SEARCH_PROVIDER_XML)
    interface_info = next(
        (info for info in node.interfaces if info.name == INTERFACE_NAME), None
    )
    if interface_info is None:
        raise RuntimeError("SearchProvider2 interface missing from node XML")

    registration_id = bus.register_object(
        OBJECT_PATH, interface_info, _on_method_call, None, None
    )
    return SearchProviderRegistration(bus, registration_id)
