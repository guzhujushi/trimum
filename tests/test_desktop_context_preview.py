"""Tests for desktop/context_preview.py — G3 step ② preview / explicit consent."""

from __future__ import annotations

import inspect
import time
from dataclasses import fields

import desktop.context_preview as context_preview
from desktop.context import UNKNOWN, ContextSnapshot, capture_context
from desktop.context_preview import (
    ContextPreview,
    build_share_payload,
    clear_preview,
    confirm_field,
    make_preview,
    preview_rows,
)

_FIELD_ORDER = ("app_id", "workspace", "file_uri", "project_root")


def _snap(**overrides) -> ContextSnapshot:
    base = dict(
        source="test-provider",
        captured_at=1000.0,
        expires_at=1300.0,
        scope="foreground",
        trust_level="untrusted",
        consent="pending",
        app_id="org.example.App",
        workspace="/home/user/proj",
        file_uri="file:///home/user/proj/main.py",
        project_root="/home/user/proj",
    )
    base.update(overrides)
    return ContextSnapshot(**base)


def _clock(now: float):
    return lambda: now


def test_public_api_is_exactly_the_six_names():
    assert context_preview.__all__ == [
        "ContextPreview",
        "make_preview",
        "preview_rows",
        "confirm_field",
        "clear_preview",
        "build_share_payload",
    ]


def test_context_preview_dataclass_shape():
    assert [f.name for f in fields(ContextPreview)] == ["snapshot", "confirmed_fields"]
    assert fields(ContextPreview)[1].default == frozenset()


def test_module_imports_no_gi_or_gtk():
    lines = inspect.getsource(context_preview).splitlines()
    import_lines = [line for line in lines if line.strip().startswith(("import ", "from "))]
    joined = "\n".join(import_lines)
    assert "gi" not in joined
    assert "Gtk" not in joined


def test_public_api_has_no_clipboard_title_content_inputs():
    for name in context_preview.__all__:
        if name == "ContextPreview":
            continue
        params = inspect.signature(getattr(context_preview, name)).parameters
        for banned in ("clipboard", "window_title", "file_content", "title", "content"):
            assert banned not in params, (name, banned)


def test_make_preview_starts_with_zero_confirmation():
    snap = _snap()
    p = make_preview(snap)
    assert isinstance(p, ContextPreview)
    assert p.snapshot is snap
    assert p.confirmed_fields == frozenset()


def test_default_payload_shares_no_context_field():
    p = make_preview(_snap())
    payload = build_share_payload(p, clock=_clock(1100.0))
    for field_name in _FIELD_ORDER:
        assert field_name not in payload
    assert payload == {"consent": "pending"}


def test_ticket_expected_assertions():
    now = time.time()
    snap = _snap(captured_at=now, expires_at=now + 300.0)
    p = make_preview(snap)
    assert "app_id" not in build_share_payload(p)
    p2 = confirm_field(p, "app_id")
    assert build_share_payload(p2)["app_id"] == snap.app_id and "workspace" not in build_share_payload(p2)


def test_confirm_returns_new_object_and_keeps_original():
    p = make_preview(_snap())
    p2 = confirm_field(p, "app_id")
    assert p2 is not p
    assert p.confirmed_fields == frozenset()
    assert p2.confirmed_fields == frozenset({"app_id"})
    assert p2.snapshot is p.snapshot


def test_confirm_only_accepts_four_fields():
    p = make_preview(_snap())
    bad_fields = (
        "source",
        "consent",
        "scope",
        "trust_level",
        "captured_at",
        "window_title",
        "clipboard",
        "file_content",
        "",
        "App_ID",
        "app-id",
        None,
    )
    for bad_field in bad_fields:
        assert confirm_field(p, bad_field) is p
    assert p.confirmed_fields == frozenset()


def test_confirm_refuses_unknown_value_without_raising():
    p = make_preview(
        _snap(app_id=UNKNOWN, workspace=UNKNOWN, file_uri=UNKNOWN, project_root=UNKNOWN)
    )
    for field_name in _FIELD_ORDER:
        assert confirm_field(p, field_name) is p
    assert p.confirmed_fields == frozenset()


def test_confirm_is_idempotent():
    p1 = confirm_field(make_preview(_snap()), "app_id")
    p2 = confirm_field(p1, "app_id")
    assert p2 is p1
    assert p2.confirmed_fields == frozenset({"app_id"})


def test_confirm_all_four_fields_shares_all():
    p = make_preview(_snap())
    for field_name in _FIELD_ORDER:
        p = confirm_field(p, field_name)
    snap = p.snapshot
    payload = build_share_payload(p, clock=_clock(1100.0))
    assert payload == {
        "app_id": snap.app_id,
        "workspace": snap.workspace,
        "file_uri": snap.file_uri,
        "project_root": snap.project_root,
        "consent": "granted",
    }


def test_partial_confirmation_shares_only_confirmed():
    snap = _snap()
    p = confirm_field(make_preview(snap), "file_uri")
    payload = build_share_payload(p, clock=_clock(1100.0))
    assert payload["file_uri"] == snap.file_uri
    assert payload["consent"] == "granted"
    for field_name in _FIELD_ORDER:
        if field_name != "file_uri":
            assert field_name not in payload


def test_preview_rows_fixed_order_values_and_flags():
    snap = _snap()
    p = make_preview(snap)
    rows = preview_rows(p)
    assert [row[0] for row in rows] == list(_FIELD_ORDER)
    assert rows[0][1] == snap.app_id
    assert rows[1][1] == snap.workspace
    assert rows[2][1] == snap.file_uri
    assert rows[3][1] == snap.project_root
    assert all(row[2] is False for row in rows)

    p2 = confirm_field(p, "workspace")
    rows2 = {row[0]: row for row in preview_rows(p2)}
    assert rows2["workspace"][2] is True
    assert rows2["app_id"][2] is False


def test_preview_rows_show_unknown_for_missing_values():
    p = make_preview(_snap(app_id=UNKNOWN, file_uri=UNKNOWN))
    rows = {row[0]: row for row in preview_rows(p)}
    assert rows["app_id"][1] == "unknown"
    assert rows["app_id"][2] is False
    assert rows["file_uri"][1] == "unknown"
    assert rows["file_uri"][2] is False
    assert rows["workspace"][1] == "/home/user/proj"


def test_clear_wipes_fields_sets_denied_and_payload_denied():
    snap = _snap()
    p = confirm_field(make_preview(snap), "app_id")
    cleared = clear_preview(p)
    assert cleared is not p
    assert cleared.confirmed_fields == frozenset()
    assert cleared.snapshot.app_id == UNKNOWN
    assert cleared.snapshot.workspace == UNKNOWN
    assert cleared.snapshot.file_uri == UNKNOWN
    assert cleared.snapshot.project_root == UNKNOWN
    assert cleared.snapshot.consent == "denied"
    payload = build_share_payload(cleared, clock=_clock(1100.0))
    for field_name in _FIELD_ORDER:
        assert field_name not in payload
    assert payload == {"consent": "denied"}
    # the original preview is untouched (frozen immutability)
    assert p.confirmed_fields == frozenset({"app_id"})
    assert p.snapshot.app_id == snap.app_id
    assert p.snapshot.consent == "pending"


def test_clear_then_confirm_is_rejected():
    cleared = clear_preview(confirm_field(make_preview(_snap()), "workspace"))
    for field_name in _FIELD_ORDER:
        assert confirm_field(cleared, field_name) is cleared
    payload = build_share_payload(cleared, clock=_clock(1100.0))
    assert payload == {"consent": "denied"}


def test_expired_snapshot_payload_is_expired_only():
    p = make_preview(_snap(captured_at=1000.0, expires_at=1100.0))
    assert build_share_payload(p, clock=_clock(1099.9)) == {"consent": "pending"}
    assert build_share_payload(p, clock=_clock(1100.0)) == {"consent": "expired"}
    assert build_share_payload(p, clock=_clock(1300.0)) == {"consent": "expired"}


def test_expired_confirm_is_ineffective():
    expired = _snap(captured_at=1000.0, expires_at=1100.0)
    p = make_preview(expired)
    p2 = confirm_field(p, "app_id")
    payload = build_share_payload(p2, clock=_clock(1100.0))
    assert payload == {"consent": "expired"}
    assert "app_id" not in payload
    # expiry wins over the denied consent produced by clear
    cleared = clear_preview(p)
    assert build_share_payload(cleared, clock=_clock(1100.0)) == {"consent": "expired"}


def test_preview_over_captured_snapshot_drops_untrusted_keys():
    snap = capture_context(
        lambda: {
            "app_id": "org.example.App",
            "workspace": "/srv/work",
            "window_title": "SECRET-TITLE",
            "clipboard": "SECRET-CLIP",
        },
        ttl_seconds=300.0,
    )
    p = make_preview(snap)
    p2 = confirm_field(p, "app_id")
    payload = build_share_payload(p2)
    assert payload["app_id"] == "org.example.App"
    assert payload["consent"] == "granted"
    for field_name in _FIELD_ORDER:
        if field_name != "app_id":
            assert field_name not in payload
