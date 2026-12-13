"""G4 Tracker 只读检索（Tracker 3.7.1 只读适配，SPARQL 模板）。

定位：G4 步骤①。本机无 LocalSearch3，只走 Tracker3；本模块只做
「拼只读 SPARQL + 对返回行做二次过滤」，真实 tracker3 调用**不在本片接线**：
SPARQL 模板对齐本机 Tracker 3.7.1 的 v3 本体（``nfo:FileDataObject`` /
``nfo:fileName`` / ``nie:url`` / ``nie:title``，前缀均为
``http://tracker.api.gnome.org/ontology/v3/...``）；
调用方注入 ``runner(sparql: str, timeout: float) -> Iterable[Mapping]``
（每行含 ``url`` 或 ``uri``，可选 ``title``）。

硬约束：
- 顶层不 import gi / 子进程模块 / 任何网络模块；不新增任何 Bridge D-Bus
  方法（冻结契约不变）。
- 查询为单条只读 SELECT（模板骨架无写动词）、参数转义、限定根目录、
  限制结果数与超时。
- ``roots`` 必须由调用方显式给出，无默认宽根（fail-closed）。
- ``TrackerSearchResult.coverage`` 恒为 ``tracker_index_only``：结果只覆盖
  Tracker 已索引的文件，未索引 / 索引未覆盖必须以此明示，不得声称搜了
  全部文件。
"""

from __future__ import annotations

import math
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urlsplit

__all__ = [
    "TrackerHit",
    "TrackerSearchResult",
    "TrackerSearcher",
    "build_sparql",
]

_VALID_STATUSES = ("ok", "unavailable", "timeout", "invalid_query")
_COVERAGE = "tracker_index_only"
_DEFAULT_LIMIT = 20
_MAX_LIMIT = 50
_DEFAULT_TIMEOUT = 5.0
_MAX_TIMEOUT = 30.0

_SENSITIVE_SEGMENTS = frozenset({".ssh", ".gnupg", ".aws"})
_SENSITIVE_BASENAMES = ("id_rsa", "id_ed25519")


@dataclass(frozen=True)
class TrackerHit:
    """单条命中。``uri`` 保留 runner 返回的原始 file URI（不做归一化）。"""

    uri: str
    title: str = ""


@dataclass(frozen=True)
class TrackerSearchResult:
    """检索结果。

    ``coverage`` 恒为 ``tracker_index_only``（只覆盖 Tracker 已索引的文件，
    未索引 / 索引未覆盖不代表零结果）；``status`` 只认
    ok/unavailable/timeout/invalid_query，非法构造抛 ValueError。
    """

    hits: tuple[TrackerHit, ...] = ()
    status: str = "unavailable"
    coverage: str = _COVERAGE

    def __post_init__(self) -> None:
        if self.status not in _VALID_STATUSES:
            raise ValueError(
                f"status must be one of {_VALID_STATUSES}, got {self.status!r}"
            )
        if self.coverage != _COVERAGE:
            raise ValueError(
                f"coverage must be {_COVERAGE!r}, got {self.coverage!r}"
            )
        if not isinstance(self.hits, tuple):
            try:
                hits = tuple(self.hits)
            except TypeError as exc:
                raise ValueError("hits must be a tuple of TrackerHit") from exc
            object.__setattr__(self, "hits", hits)
        for hit in self.hits:
            if not isinstance(hit, TrackerHit):
                raise ValueError("hits must contain only TrackerHit")


def _sparql_escape(text: str) -> str:
    """SPARQL 双引号字符串字面量转义：反斜杠 / 双引号 / 换行 / 回车 / 制表。

    反斜杠必须最先转义，保证 query 内的 ``"`` 永远无法闭合字面量注入。
    """
    parts: list[str] = []
    for ch in text:
        if ch == "\\":
            parts.append("\\\\")
        elif ch == '"':
            parts.append('\\"')
        elif ch == "\n":
            parts.append("\\n")
        elif ch == "\r":
            parts.append("\\r")
        elif ch == "\t":
            parts.append("\\t")
        else:
            parts.append(ch)
    return "".join(parts)


def _normalize_limit(limit: object) -> int:
    """limit 非正 / 非 int / bool 回退 20，上限 50。"""
    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        return _DEFAULT_LIMIT
    return min(limit, _MAX_LIMIT)


def build_sparql(
    query: object,
    roots: object,
    *,
    limit: object = _DEFAULT_LIMIT,
) -> str | None:
    """拼单条只读 SPARQL SELECT；参数非法时返回 None。

    - ``query`` 非 str / 空白 → None；
    - ``roots`` 为空 / 含非 str / 含非绝对路径 / 含 NUL → None（无默认宽根）；
    - ``limit`` 非正 / 非 int / bool 回退 20，上限 50。

    模板骨架只含 SELECT / WHERE / FILTER / OPTIONAL 等只读结构；query 与每个
    root 的 ``file://`` URI 都以双引号字符串字面量内嵌并转义（反斜杠、
    双引号、换行 / 回车 / 制表）。本体用 Tracker3 v3（``nfo:FileDataObject``
    + ``nfo:fileName`` + ``nie:url`` / ``nie:title``，前缀
    ``http://tracker.api.gnome.org/ontology/v3/...``），已对本机真实
    Tracker 3.7.1 索引只读验证被接受。root 过滤用 ``STRSTARTS(STR(?url),
    "file://<root>/")`` 或等于 ``"file://<root>"``，多 root 用 ``||`` 连接；
    文件名 / 标题匹配用
    ``CONTAINS(LCASE(COALESCE(STR(?x), "")), LCASE("<query>"))``——
    OPTIONAL 未绑定时 COALESCE 到空串，FILTER 不误杀、不报错。
    """
    if not isinstance(query, str) or not query.strip():
        return None
    if isinstance(roots, (str, bytes)) or roots is None:
        return None
    try:
        root_list = list(roots)
    except TypeError:
        return None
    if not root_list:
        return None
    clean_roots: list[str] = []
    for root in root_list:
        if not isinstance(root, str):
            return None
        if "\x00" in root or not root.startswith("/"):
            return None
        clean_roots.append(root)

    norm_limit = _normalize_limit(limit)
    root_clauses: list[str] = []
    for root in clean_roots:
        exact = _sparql_escape(f"file://{root}")
        prefix = _sparql_escape(f"file://{root}/")
        root_clauses.append(
            f'(STRSTARTS(STR(?url), "{prefix}") || STR(?url) = "{exact}")'
        )
    root_filter = " || ".join(root_clauses)
    escaped_query = _sparql_escape(query)
    return (
        "PREFIX nie: <http://tracker.api.gnome.org/ontology/v3/nie#>\n"
        "PREFIX nfo: <http://tracker.api.gnome.org/ontology/v3/nfo#>\n"
        "SELECT ?url ?title\n"
        "WHERE {\n"
        "  ?doc a nfo:FileDataObject ;\n"
        "       nie:url ?url .\n"
        "  OPTIONAL { ?doc nfo:fileName ?filename . }\n"
        "  OPTIONAL { ?doc nie:title ?title . }\n"
        "  FILTER (\n"
        f"    ({root_filter})\n"
        f'    && (CONTAINS(LCASE(COALESCE(STR(?filename), "")), LCASE("{escaped_query}"))\n'
        f'        || CONTAINS(LCASE(COALESCE(STR(?title), "")), LCASE("{escaped_query}")))\n'
        "  )\n"
        "}\n"
        f"LIMIT {norm_limit}\n"
    )


def _file_uri_to_path(uri: str) -> str | None:
    """file:// URI → URL 解码后的绝对路径。

    只放行：scheme 为 file、host 为空或 localhost、无 userinfo、无
    query/fragment、解码后为绝对路径且不含 NUL；其余返回 None。
    """
    if not uri.startswith("file://"):
        return None
    parts = urlsplit(uri)
    if parts.scheme != "file":
        return None
    if parts.username or parts.password:
        return None
    if parts.netloc not in ("", "localhost"):
        return None
    if parts.query or parts.fragment:
        return None
    path = unquote(parts.path)
    if "\x00" in path or not path.startswith("/"):
        return None
    return path


def _normalize_path(path: str) -> str:
    """字符串级规范化（不解析符号链接）：折叠 ``.`` / ``..`` / 重复 ``/``。

    ``/data/../etc/passwd`` → ``/etc/passwd``：路径遍历（含 ``%2e%2e``
    编码形式）规范化后落 root 外即被 within-roots 丢弃，与路径是否存在
    无关。
    """
    return os.path.normpath(path)


def _is_within_roots(path: str, roots: tuple[str, ...]) -> bool:
    """路径是否落在某个 root 内：等于 root 本身或带 ``root/`` 前缀。

    用 ``root/`` 而非裸前缀比较，防止 ``/root2`` 被 ``/root`` 误判为内部。
    """
    for root in roots:
        if not isinstance(root, str):
            continue
        stripped = root.rstrip("/")
        if not stripped:
            return True
        if path == stripped or path.startswith(stripped + "/"):
            return True
    return False


def _is_sensitive_path(path: str) -> bool:
    """任一路径段为 .ssh/.gnupg/.aws，或 basename 以 .env 开头、或为
    id_rsa / id_ed25519 → 丢弃。"""
    segments = [seg for seg in path.split("/") if seg]
    if any(seg in _SENSITIVE_SEGMENTS for seg in segments):
        return True
    base = segments[-1] if segments else ""
    return base.startswith(".env") or base in _SENSITIVE_BASENAMES


def _symlink_escapes_roots(path: str, real_roots: tuple[str, ...]) -> bool:
    """整条路径（含中间目录）resolve 后落所有 root 之外 → 丢弃。

    覆盖中间组件：root 内任一目录链接指到 root 外（含悬空链接）即逃逸，
    最终组件是链接只是特例。root 解析口径自洽——``real_roots`` 同为
    resolve 结果，root 本身经符号链接时不误杀 root 内真实文件。不存在
    的路径走非严格 resolve（只解析已存在前缀），不因不存在而放行遍历。

    调用方须对「规范化前原始路径」与「规范化路径」**分别**调用本函数、
    任一逃逸即丢弃：normpath 的词汇折叠会把 ``root/dirlink/../x`` 变成
    ``root/x``、链接组件消失，只查规范化路径会漏掉「符号链接 + ``..``」
    组合逃逸。
    """
    real = str(Path(path).resolve())
    return not _is_within_roots(real, real_roots)


class TrackerSearcher:
    """只读检索入口。

    ``runner`` 为注入的 ``callable(sparql: str, timeout: float) ->
    Iterable[Mapping]``（每行含 url/uri 与可选 title）或 None（无 runner 时
    检索恒返回 unavailable，不调用任何东西）。真实 tracker3 接线不在本片。

    ``timeout`` 非正 / 非数 / bool 回退 5.0，上限 30.0。
    """

    def __init__(
        self,
        runner: object,
        roots: object,
        *,
        timeout: object = _DEFAULT_TIMEOUT,
    ) -> None:
        self._runner = runner if callable(runner) else None
        if isinstance(roots, (str, bytes)) or roots is None:
            self._roots: tuple[str, ...] = ()
        else:
            try:
                self._roots = tuple(roots)
            except TypeError:
                self._roots = ()
        clean_roots: list[str] = []
        for root in self._roots:
            if isinstance(root, str) and root.startswith("/") and "\x00" not in root:
                clean_roots.append(os.path.normpath(root))
        # 字符串级判断用规范化 root；符号链接判断用 resolve 后的 root，
        # 两者口径自洽（root 经符号链接时不误杀 root 内真实文件）。
        self._norm_roots: tuple[str, ...] = tuple(clean_roots)
        self._real_roots: tuple[str, ...] = tuple(
            str(Path(root).resolve()) for root in clean_roots
        )
        self._timeout = self._normalize_timeout(timeout)

    @staticmethod
    def _normalize_timeout(timeout: object) -> float:
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
            return _DEFAULT_TIMEOUT
        if not math.isfinite(timeout) or timeout <= 0:
            return _DEFAULT_TIMEOUT
        return min(float(timeout), _MAX_TIMEOUT)

    def search(
        self, query: object, *, limit: object = _DEFAULT_LIMIT
    ) -> TrackerSearchResult:
        """执行一次只读检索；不向调用方抛异常。

        build_sparql 为 None → invalid_query；runner 为 None → unavailable
        （两者都不调用 runner）；runner 抛 TimeoutError → timeout，其他异常
        → unavailable；成功 → ok。
        """
        sparql = build_sparql(query, self._roots, limit=limit)
        if sparql is None:
            return TrackerSearchResult(status="invalid_query")
        if self._runner is None:
            return TrackerSearchResult(status="unavailable")
        norm_limit = _normalize_limit(limit)
        hits: list[TrackerHit] = []
        seen_paths: set[str] = set()
        try:
            for row in self._runner(sparql, self._timeout):
                hit = self._row_to_hit(row, seen_paths)
                if hit is None:
                    continue
                hits.append(hit)
                if len(hits) >= norm_limit:
                    break
        except TimeoutError:
            return TrackerSearchResult(status="timeout")
        except Exception:
            return TrackerSearchResult(status="unavailable")
        return TrackerSearchResult(hits=tuple(hits), status="ok")

    def _row_to_hit(
        self, row: object, seen_paths: set[str]
    ) -> TrackerHit | None:
        """对单行做不信任的二次过滤；通过返回 TrackerHit，否则 None。"""
        if not isinstance(row, Mapping):
            return None
        raw_uri = row.get("url")
        if raw_uri is None:
            raw_uri = row.get("uri")
        if not isinstance(raw_uri, str) or not raw_uri:
            return None
        path = _file_uri_to_path(raw_uri)
        if path is None:
            return None
        norm = _normalize_path(path)
        if not _is_within_roots(norm, self._norm_roots):
            return None
        if _is_sensitive_path(norm):
            return None
        if norm in seen_paths:
            return None
        # 符号链接双查：原始路径（normpath 之前）与规范化路径分别 resolve，
        # 任一落所有 root 外（resolve 口径）即丢弃。normpath 的词汇折叠会
        # 让 root/dirlink/../x 变成 root/x、链接组件消失，只查规范化路径
        # 会漏掉「符号链接 + ..」组合逃逸；纯遍历 / 敏感段仍按上面
        # norm 口径丢弃，未因此放宽。
        if _symlink_escapes_roots(path, self._real_roots):
            return None
        if path != norm and _symlink_escapes_roots(norm, self._real_roots):
            return None
        seen_paths.add(norm)
        title = row.get("title")
        if not isinstance(title, str):
            title = ""
        return TrackerHit(uri=raw_uri, title=title)
