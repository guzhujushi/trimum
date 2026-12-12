"""G3 step ①: ``desktop/context.py`` minimal foreground-context contract tests.

Pure stdlib + pytest: no ``gi`` import (and no ``pytest.importorskip`` either,
so the suite-wide ``skipped`` count is untouched) and no real D-Bus bus /
display.  This is a contract-only slice — it exercises the Python API surface
exactly as frozen in the ticket.  The repo root is inserted into ``sys.path``
the same way the other suites insert ``src/`` (see ``tests/conftest.py``).
"""

from __future__ import annotations

import os
import sys
from dataclasses import fields
from typing import Any, Callable

import pytest

_ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import desktop.context as context
from desktop.context import (
    UNKNOWN,
    ContextSnapshot,
    capture_context,
    is_expired,
    snapshot_to_dict,
)

TEN_FIELDS = [
    "source",
    "captured_at",
    "expires_at",
    "scope",
    "trust_level",
    "consent",
    "app_id",
    "workspace",
    "file_uri",
    "project_root",
]

BASE_NOW = 1_700_000_000.0
FIXED_TTL = 300.0


class _Clock:
    """A mutable zero-arg clock for deterministic time assertions."""

    def __init__(self, value: float) -> None:
        self.value = value

    def __call__(self) -> float:
        return self.value


# --- contract surface -------------------------------------------------------

def test_expected_assertions_verbatim() -> None:
    # Copied verbatim from the ticket.
    snap = capture_context(lambda: {"app_id": "org.gnome.Nautilus", "window_title": "secret", "clipboard": "x"})
    assert snap.app_id == "org.gnome.Nautilus" and snap.workspace == UNKNOWN and not hasattr(snap, "window_title")
    assert capture_context(lambda: {"app_id": "a"}, session_locked=True).app_id == UNKNOWN


def test_snapshot_field_order_and_frozen() -> None:
    assert [f.name for f in fields(ContextSnapshot)] == TEN_FIELDS
    assert ContextSnapshot.__dataclass_params__.frozen is True


def test_public_api_is_exactly_the_five_names() -> None:
    assert set(context.__all__) == {
        "UNKNOWN",
        "ContextSnapshot",
        "capture_context",
        "snapshot_to_dict",
        "is_expired",
    }
    # No extra public (non-underscore) callables/constants beyond the API + stdlib names.
    module_names = set(dir(context))
    expected_extra = set(context.__all__) | {"annotations"}
    leaked = {
        n for n in module_names
        if not n.startswith("_")
        and n not in expected_extra
        and not n in {"math", "re", "time", "dataclass", "dataclasses", "Any", "Callable", "Dict", "Optional"}
    }
    assert leaked == set()


def test_module_does_not_import_gi() -> None:
    src = open(os.path.join(_ROOT, "desktop", "context.py"), encoding="utf-8").read()
    assert "import gi" not in src
    assert "import Gtk" not in src
    assert "window_title" not in ContextSnapshot.__dataclass_fields__
    assert "clipboard" not in ContextSnapshot.__dataclass_fields__
    assert "content" not in ContextSnapshot.__dataclass_fields__


# --- capture: valid / dropped / unknown -------------------------------------

def test_valid_all_fields_captured() -> None:
    payload = {
        "app_id": "org.gnome.Nautilus",
        "workspace": "/home/guzhujushi/trimum",
        "file_uri": "file:///home/guzhujushi/trimum/README.md",
        "project_root": "/home/guzhujushi/trimum",
        "source": "gnome-shell",
    }
    snap = capture_context(lambda: dict(payload), clock=_Clock(BASE_NOW), ttl_seconds=100.0)
    assert snap.app_id == "org.gnome.Nautilus"
    assert snap.workspace == "/home/guzhujushi/trimum"
    assert snap.file_uri == "file:///home/guzhujushi/trimum/README.md"
    assert snap.project_root == "/home/guzhujushi/trimum"
    assert snap.source == "gnome-shell"
    assert snap.captured_at == BASE_NOW
    assert snap.expires_at == BASE_NOW + 100.0


def test_unrecognized_keys_are_dropped() -> None:
    snap = capture_context(
        lambda: {
            "app_id": "a.b",
            "window_title": "secret",
            "clipboard": "x",
            "file_content": "top-secret",
        }
    )
    for forbidden in ("window_title", "clipboard", "file_content", "content", "title"):
        assert not hasattr(snap, forbidden)
    d = snapshot_to_dict(snap)
    for forbidden in ("window_title", "clipboard", "file_content", "content"):
        assert forbidden not in d


def test_missing_fields_default_to_unknown() -> None:
    snap = capture_context(lambda: {})
    assert snap.app_id == UNKNOWN
    assert snap.workspace == UNKNOWN
    assert snap.file_uri == UNKNOWN
    assert snap.project_root == UNKNOWN
    assert snap.source == UNKNOWN


def test_empty_and_nonstr_fields_are_unknown() -> None:
    snap = capture_context(
        lambda: {
            "app_id": "",
            "workspace": None,
            "file_uri": 123,
            "project_root": ["x"],
            "source": "",
        }
    )
    assert snap.app_id == UNKNOWN
    assert snap.workspace == UNKNOWN
    assert snap.file_uri == UNKNOWN
    assert snap.project_root == UNKNOWN
    assert snap.source == UNKNOWN


# --- fixed contract fields --------------------------------------------------

def test_fixed_contract_fields_have_defaults() -> None:
    snap = capture_context(lambda: {"app_id": "a"})
    assert snap.scope == "foreground"
    assert snap.trust_level == "untrusted"
    assert snap.consent == "pending"


def test_provider_cannot_forge_contract_fields() -> None:
    snap = capture_context(
        lambda: {
            "app_id": "a",
            "scope": "global",
            "trust_level": "trusted",
            "consent": "granted",
        }
    )
    # Provider-supplied scope/trust_level/consent are ignored; defaults hold.
    assert snap.scope == "foreground"
    assert snap.trust_level == "untrusted"
    assert snap.consent == "pending"


# --- session locked ---------------------------------------------------------

def test_session_locked_all_unknown_source_locked_consent_denied() -> None:
    snap = capture_context(
        lambda: {
            "app_id": "org.gnome.Nautilus",
            "workspace": "/home/x",
            "file_uri": "file:///home/x/y",
            "project_root": "/home/x",
            "source": "gnome-shell",
        },
        clock=_Clock(BASE_NOW),
        session_locked=True,
    )
    assert snap.app_id == UNKNOWN
    assert snap.workspace == UNKNOWN
    assert snap.file_uri == UNKNOWN
    assert snap.project_root == UNKNOWN
    assert snap.source == "locked"
    assert snap.consent == "denied"
    # scope / trust_level are not part of the lock override; they keep defaults.
    assert snap.scope == "foreground"
    assert snap.trust_level == "untrusted"


def test_session_locked_does_not_call_provider() -> None:
    def boom() -> None:
        raise AssertionError("provider must not be called while session_locked")

    snap = capture_context(boom, session_locked=True)
    assert snap.app_id == UNKNOWN
    assert snap.consent == "denied"


# --- TTL coercion -----------------------------------------------------------

def test_valid_ttl_is_respected() -> None:
    snap = capture_context(lambda: None, clock=_Clock(BASE_NOW), ttl_seconds=42.0)
    assert snap.expires_at == BASE_NOW + 42.0


def test_expires_at_equals_captured_plus_ttl() -> None:
    snap = capture_context(lambda: None, clock=_Clock(BASE_NOW), ttl_seconds=10.5)
    assert snap.captured_at == BASE_NOW
    assert snap.expires_at == BASE_NOW + 10.5


@pytest.mark.parametrize("bad", [0, 0.0, -1, -5.5, float("inf"), float("nan"), "300", None, True, [300]])
def test_bad_ttl_falls_back_to_default(bad: Any) -> None:
    snap = capture_context(lambda: None, clock=_Clock(BASE_NOW), ttl_seconds=bad)
    assert snap.expires_at == BASE_NOW + FIXED_TTL


def test_default_ttl_is_300_when_omitted() -> None:
    snap = capture_context(lambda: None, clock=_Clock(BASE_NOW))
    assert snap.expires_at == BASE_NOW + FIXED_TTL


# --- provider failure modes -------------------------------------------------

def test_provider_raising_degrades_to_unknown_without_raising() -> None:
    def boom() -> None:
        raise RuntimeError("collector crashed")

    snap = capture_context(boom)
    assert snap.app_id == UNKNOWN
    assert snap.workspace == UNKNOWN
    assert snap.file_uri == UNKNOWN
    assert snap.project_root == UNKNOWN
    assert snap.source == UNKNOWN
    assert snap.consent == "pending"  # fixed default still holds


def test_provider_non_dict_degrades_to_unknown() -> None:
    for bad in (None, "a string", ["list"], 42, 3.14):
        snap = capture_context(lambda b=bad: b)
        assert snap.app_id == UNKNOWN
        assert snap.workspace == UNKNOWN
        assert snap.file_uri == UNKNOWN
        assert snap.project_root == UNKNOWN
        assert snap.source == UNKNOWN


def test_provider_none_argument_degrades_to_unknown() -> None:
    snap = capture_context(None)
    assert snap.app_id == UNKNOWN
    assert snap.consent == "pending"


# --- per-field validation ---------------------------------------------------

def test_file_uri_only_accepts_file_scheme() -> None:
    assert capture_context(lambda: {"file_uri": "file:///home/x/y"}).file_uri == "file:///home/x/y"
    assert capture_context(lambda: {"file_uri": "https://example.com/x"}).file_uri == UNKNOWN
    assert capture_context(lambda: {"file_uri": "/home/x/y"}).file_uri == UNKNOWN
    assert capture_context(lambda: {"file_uri": "file:/home/x/y"}).file_uri == UNKNOWN
    assert capture_context(lambda: {"file_uri": ""}).file_uri == UNKNOWN


@pytest.mark.parametrize("value", ["/home/x", "/a/b/c"])
def test_workspace_and_project_root_accept_absolute_paths(value: str) -> None:
    snap = capture_context(lambda: {"workspace": value, "project_root": value})
    assert snap.workspace == value
    assert snap.project_root == value


@pytest.mark.parametrize(
    "value",
    [
        "relative/path",
        "/home/x/../../etc",
        "/a/..b/c",  # substring '..' is rejected, mirroring contract metadata.workspace
        "",
        None,
        123,
    ],
)
def test_workspace_and_project_root_reject_bad_paths(value: Any) -> None:
    snap = capture_context(lambda: {"workspace": value, "project_root": value})
    assert snap.workspace == UNKNOWN
    assert snap.project_root == UNKNOWN


def test_app_id_charset_and_length() -> None:
    assert capture_context(lambda: {"app_id": "org.gnome.Nautilus"}).app_id == "org.gnome.Nautilus"
    assert capture_context(lambda: {"app_id": "a.b_c-9"}).app_id == "a.b_c-9"
    assert capture_context(lambda: {"app_id": "a" * 128}).app_id == "a" * 128
    # invalid charset / too long / empty / non-str
    assert capture_context(lambda: {"app_id": "org gnome"}).app_id == UNKNOWN
    assert capture_context(lambda: {"app_id": "org/gnome"}).app_id == UNKNOWN
    assert capture_context(lambda: {"app_id": "org@gnome"}).app_id == UNKNOWN
    assert capture_context(lambda: {"app_id": "org+gnome"}).app_id == UNKNOWN
    assert capture_context(lambda: {"app_id": "a" * 129}).app_id == UNKNOWN
    assert capture_context(lambda: {"app_id": ""}).app_id == UNKNOWN
    assert capture_context(lambda: {"app_id": 123}).app_id == UNKNOWN


# --- snapshot_to_dict -------------------------------------------------------

def test_snapshot_to_dict_has_all_ten_keys_never_omits() -> None:
    snap = capture_context(lambda: {"app_id": "a", "workspace": "/x"})
    d = snapshot_to_dict(snap)
    assert set(d) == set(TEN_FIELDS)
    assert len(d) == len(TEN_FIELDS)
    assert d["app_id"] == "a"
    assert d["workspace"] == "/x"
    assert d["scope"] == "foreground"
    assert d["trust_level"] == "untrusted"
    assert d["consent"] == "pending"


def test_snapshot_to_dict_coerces_missing_to_unknown() -> None:
    snap = ContextSnapshot(
        source="",
        captured_at=1.0,
        expires_at=2.0,
        scope="",
        trust_level="",
        consent="",
        app_id="",
        workspace="",
        file_uri="",
        project_root="",
    )
    d = snapshot_to_dict(snap)
    assert d["source"] == UNKNOWN
    assert d["scope"] == UNKNOWN
    assert d["trust_level"] == UNKNOWN
    assert d["consent"] == UNKNOWN
    assert d["app_id"] == UNKNOWN
    assert d["workspace"] == UNKNOWN
    assert d["file_uri"] == UNKNOWN
    assert d["project_root"] == UNKNOWN
    # floats pass through unchanged
    assert d["captured_at"] == 1.0
    assert d["expires_at"] == 2.0


# --- is_expired -------------------------------------------------------------

def test_is_expired_boundary_semantics() -> None:
    snap = capture_context(lambda: None, clock=_Clock(BASE_NOW), ttl_seconds=100.0)
    assert snap.expires_at == BASE_NOW + 100.0
    assert is_expired(snap, clock=_Clock(BASE_NOW + 99.0)) is False
    assert is_expired(snap, clock=_Clock(BASE_NOW + 100.0)) is True  # now >= expires_at
    assert is_expired(snap, clock=_Clock(BASE_NOW + 101.0)) is True


def test_is_expired_default_clock_is_not_expired_right_away() -> None:
    snap = capture_context(lambda: None, ttl_seconds=FIXED_TTL)
    # With the wall clock, a fresh 300s snapshot is not expired.
    assert is_expired(snap) is False
