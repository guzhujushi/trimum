"""G3 step ②: context preview, per-field explicit consent, share payload (pure logic).

Builds directly on the frozen :mod:`desktop.context` contract (G3 step ①): a
:class:`~desktop.context.ContextSnapshot` is rendered as reviewable rows, the
user explicitly confirms individual fields by name, and only confirmed,
non-``UNKNOWN`` fields may ever reach the share payload.

This is a pure-logic layer (the UI wiring is a separate slice): no ``gi`` /
``Gtk`` import, no D-Bus surface, and no clipboard / file-content /
window-title access — the module has no such inputs at all.  Default stance
is zero confirmation: a fresh preview shares nothing, and
:func:`clear_preview` wipes every context field to ``UNKNOWN`` with
``consent="denied"``.  A cleared value is ``UNKNOWN`` and therefore can never
be re-confirmed, so clearing is not reversible via :func:`confirm_field`.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, replace
from typing import Any, Callable, Dict, FrozenSet, List, Tuple

from .context import UNKNOWN, ContextSnapshot, is_expired

__all__ = [
    "ContextPreview",
    "make_preview",
    "preview_rows",
    "confirm_field",
    "clear_preview",
    "build_share_payload",
]

#: The four confirmable context fields, in fixed preview/payload order.
_PREVIEW_FIELDS = ("app_id", "workspace", "file_uri", "project_root")

_CONSENT_PENDING = "pending"
_CONSENT_DENIED = "denied"
_CONSENT_GRANTED = "granted"
_CONSENT_EXPIRED = "expired"


@dataclass(frozen=True)
class ContextPreview:
    """Immutable review state over one :class:`ContextSnapshot`.

    ``confirmed_fields`` starts empty (zero-confirmation default): nothing is
    shared until the user explicitly confirms individual fields.
    """

    snapshot: ContextSnapshot
    confirmed_fields: FrozenSet[str] = frozenset()


def _is_known_value(value: Any) -> bool:
    """True for a real field value (non-empty ``str`` and not ``UNKNOWN``)."""
    return isinstance(value, str) and bool(value) and value != UNKNOWN


def make_preview(snapshot: ContextSnapshot) -> ContextPreview:
    """Wrap ``snapshot`` in a fresh preview with zero confirmed fields."""
    return ContextPreview(snapshot=snapshot, confirmed_fields=frozenset())


def preview_rows(preview: ContextPreview) -> List[Tuple[str, str, bool]]:
    """Return ``(field, display_value, confirmed)`` rows in fixed order.

    Order is always ``app_id, workspace, file_uri, project_root``.  A missing
    value displays as ``"unknown"`` and is never reported as confirmed.
    """
    rows: List[Tuple[str, str, bool]] = []
    for field_name in _PREVIEW_FIELDS:
        value = getattr(preview.snapshot, field_name)
        confirmed = field_name in preview.confirmed_fields and _is_known_value(value)
        rows.append((field_name, value if _is_known_value(value) else UNKNOWN, confirmed))
    return rows


def confirm_field(preview: ContextPreview, field: str) -> ContextPreview:
    """Return a new preview with ``field`` confirmed; else ``preview`` itself.

    Only the four context fields can be confirmed, and only while their value
    is known (non-empty, non-``UNKNOWN``).  Any other input — bad name,
    ``UNKNOWN`` value — returns ``preview`` unchanged without raising, and
    re-confirming an already confirmed field is idempotent.
    """
    if field not in _PREVIEW_FIELDS:
        return preview
    if not _is_known_value(getattr(preview.snapshot, field)):
        return preview
    if field in preview.confirmed_fields:
        return preview
    return ContextPreview(
        snapshot=preview.snapshot,
        confirmed_fields=preview.confirmed_fields | {field},
    )


def clear_preview(preview: ContextPreview) -> ContextPreview:
    """Return a new preview with every context field wiped to ``UNKNOWN``.

    The confirmed set is emptied and the snapshot's ``consent`` becomes
    ``"denied"``.  Because the four values are now ``UNKNOWN``,
    :func:`confirm_field` refuses them: clearing cannot be reverted by
    confirming.  Timestamps and provenance fields are left untouched.
    """
    cleared_snapshot = replace(
        preview.snapshot,
        app_id=UNKNOWN,
        workspace=UNKNOWN,
        file_uri=UNKNOWN,
        project_root=UNKNOWN,
        consent=_CONSENT_DENIED,
    )
    return ContextPreview(snapshot=cleared_snapshot, confirmed_fields=frozenset())


def build_share_payload(
    preview: ContextPreview, *, clock: Callable[[], float] = time.time
) -> Dict[str, Any]:
    """Build the share payload for ``preview``; nothing shared by default.

    An expired snapshot yields exactly ``{"consent": "expired"}`` regardless
    of confirmations; a denied snapshot (e.g. after :func:`clear_preview`)
    yields ``{"consent": "denied"}``.  Otherwise the payload contains only
    the confirmed, non-``UNKNOWN`` context fields plus
    ``consent="granted"``; with zero confirmation it is
    ``{"consent": "pending"}`` and carries no context field at all.
    """
    if is_expired(preview.snapshot, clock=clock):
        return {"consent": _CONSENT_EXPIRED}
    if preview.snapshot.consent == _CONSENT_DENIED:
        return {"consent": _CONSENT_DENIED}
    payload: Dict[str, Any] = {"consent": _CONSENT_PENDING}
    for field_name in _PREVIEW_FIELDS:
        if field_name not in preview.confirmed_fields:
            continue
        value = getattr(preview.snapshot, field_name)
        if _is_known_value(value):
            payload[field_name] = value
    if len(payload) > 1:
        payload["consent"] = _CONSENT_GRANTED
    return payload
