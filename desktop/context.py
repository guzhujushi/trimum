"""G3 step ①: minimal foreground context contract + capture (pure Python).

This is a frozen *contract* layer only — no new D-Bus methods, and no
PyGObject at import time (same discipline as ``desktop/bridge/contract.py``):
``gi``/``Gtk`` must never be imported at module top level.  The desktop
package must stay importable without the Core and without a display.

Everything a ``provider`` returns is untrusted input.  Only the five
recognised keys (``app_id`` / ``workspace`` / ``file_uri`` / ``project_root``
/ ``source``) may flow into a :class:`ContextSnapshot`; anything else — most
importantly ``window_title`` / ``clipboard`` / ``file_content`` — is dropped
and never reaches the snapshot.  ``scope`` / ``trust_level`` / ``consent`` are
fixed contract fields a provider may not forge (ignored if supplied).

Default collection is deliberately minimal: the active app id plus the
workspace.  File content / clipboard / window title are *not* collected by
default and are shared only on explicit per-use confirmation (a later slice).
"""

from __future__ import annotations

import math
import re
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional

__all__ = [
    "UNKNOWN",
    "ContextSnapshot",
    "capture_context",
    "snapshot_to_dict",
    "is_expired",
]

#: Value used for every captured field that is missing, empty, or invalid.
UNKNOWN = "unknown"

# --- fixed, non-provider-trusted contract fields ---------------------------
_SCOPE_FOREGROUND = "foreground"
_TRUST_UNTRUSTED = "untrusted"
_CONSENT_PENDING = "pending"
_CONSENT_DENIED = "denied"

# --- source values ----------------------------------------------------------
_SOURCE_LOCKED = "locked"

_DEFAULT_TTL_SECONDS = 300.0
_MAX_APP_ID_LEN = 128

# app_id: ASCII letters / digits / dot / underscore / hyphen, 1..128 chars.
_APP_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,%d}$" % _MAX_APP_ID_LEN)

# The only provider keys that may reach the snapshot.  All others are dropped.
_RECOGNIZED_KEYS = ("app_id", "workspace", "file_uri", "project_root", "source")


@dataclass(frozen=True)
class ContextSnapshot:
    """Immutable, minimal foreground-context snapshot.

    Ten fixed fields, always all present.  ``scope`` / ``trust_level`` /
    ``consent`` are contract fields (not provider data).  There is *no*
    ``window_title`` / ``clipboard`` / ``content`` field by design.
    """

    source: str
    captured_at: float
    expires_at: float
    scope: str
    trust_level: str
    consent: str
    app_id: str
    workspace: str
    file_uri: str
    project_root: str


def _optional_str(value: Any) -> Optional[str]:
    """Return ``value`` if it is a non-empty ``str``, else ``None``."""
    if isinstance(value, str) and value:
        return value
    return None


def _field_or_unknown(value: Any) -> str:
    """Coerce a snapshot string field to its value, or ``UNKNOWN``."""
    if isinstance(value, str) and value:
        return value
    return UNKNOWN


def _coerce_ttl(value: Any) -> float:
    """Clamp a TTL to a finite positive number, else fall back to the default."""
    if isinstance(value, bool):
        return _DEFAULT_TTL_SECONDS
    if isinstance(value, (int, float)):
        number = float(value)
        if math.isfinite(number) and number > 0:
            return number
    return _DEFAULT_TTL_SECONDS


def _call_provider(provider: Any) -> Dict[str, Any]:
    """Invoke ``provider`` defensively; never raise, always return a dict.

    A missing ``provider``, an exception, or a non-dict result all collapse to
    an empty mapping so every captured field degrades to ``UNKNOWN``.
    """
    if provider is None:
        return {}
    try:
        result = provider()
    except Exception:
        return {}
    if not isinstance(result, dict):
        return {}
    return result


def _clean_app_id(raw: Dict[str, Any]) -> str:
    value = _optional_str(raw.get("app_id"))
    if value is None or not _APP_ID_RE.match(value):
        return UNKNOWN
    return value


def _clean_file_uri(raw: Dict[str, Any]) -> str:
    value = _optional_str(raw.get("file_uri"))
    if value is None or not value.startswith("file://"):
        return UNKNOWN
    return value


def _clean_abs_path(raw: Dict[str, Any], key: str) -> str:
    """Absolute path without ``..`` (mirrors contract ``metadata.workspace``)."""
    value = _optional_str(raw.get(key))
    if value is None or not value.startswith("/") or ".." in value:
        return UNKNOWN
    return value


def _clean_source(raw: Dict[str, Any]) -> str:
    value = _optional_str(raw.get("source"))
    if value is None:
        return UNKNOWN
    return value


def capture_context(
    provider: Any,
    *,
    clock: Callable[[], float] = time.time,
    ttl_seconds: float = _DEFAULT_TTL_SECONDS,
    session_locked: bool = False,
) -> ContextSnapshot:
    """Capture a minimal foreground-context snapshot from ``provider``.

    ``provider`` is a zero-argument callable returning a ``dict`` (or ``None``).
    Only the recognised keys are read; every other key is dropped.  A raising
    or non-dict provider degrades to an all-``UNKNOWN`` snapshot and never
    raises.  When ``session_locked`` is true no capture happens at all: the four
    data fields are ``UNKNOWN``, ``source`` is ``"locked"``, and ``consent`` is
    ``"denied"``.
    """
    ttl = _coerce_ttl(ttl_seconds)
    captured_at = float(clock())
    expires_at = captured_at + ttl

    if session_locked:
        return ContextSnapshot(
            source=_SOURCE_LOCKED,
            captured_at=captured_at,
            expires_at=expires_at,
            scope=_SCOPE_FOREGROUND,
            trust_level=_TRUST_UNTRUSTED,
            consent=_CONSENT_DENIED,
            app_id=UNKNOWN,
            workspace=UNKNOWN,
            file_uri=UNKNOWN,
            project_root=UNKNOWN,
        )

    raw = _call_provider(provider)
    return ContextSnapshot(
        source=_clean_source(raw),
        captured_at=captured_at,
        expires_at=expires_at,
        scope=_SCOPE_FOREGROUND,
        trust_level=_TRUST_UNTRUSTED,
        consent=_CONSENT_PENDING,
        app_id=_clean_app_id(raw),
        workspace=_clean_abs_path(raw, "workspace"),
        file_uri=_clean_file_uri(raw),
        project_root=_clean_abs_path(raw, "project_root"),
    )


def snapshot_to_dict(snap: ContextSnapshot) -> Dict[str, Any]:
    """Render a snapshot to a dict with all ten keys, never omitting one.

    String fields that are missing/empty become ``UNKNOWN``; the two float
    fields pass through unchanged.
    """
    return {
        "source": _field_or_unknown(snap.source),
        "captured_at": snap.captured_at,
        "expires_at": snap.expires_at,
        "scope": _field_or_unknown(snap.scope),
        "trust_level": _field_or_unknown(snap.trust_level),
        "consent": _field_or_unknown(snap.consent),
        "app_id": _field_or_unknown(snap.app_id),
        "workspace": _field_or_unknown(snap.workspace),
        "file_uri": _field_or_unknown(snap.file_uri),
        "project_root": _field_or_unknown(snap.project_root),
    }


def is_expired(snap: ContextSnapshot, *, clock: Callable[[], float] = time.time) -> bool:
    """Return ``True`` once ``clock()`` has reached ``snap.expires_at``.

    Boundary semantics match the bridge convention (``now >= expires_at``).
    """
    return float(clock()) >= snap.expires_at
