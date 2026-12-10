#!/usr/bin/env python3
"""Real session-bus smoke check for the Desktop Bridge (G1 slice 1).

This is an operator/verifier script, *not* a pytest module (the file name
deliberately does not start with ``test_`` so pytest never collects it):

* no PyGObject -> prints ``SKIP`` and exits 77
* no usable session bus -> prints ``SKIP`` and exits 77
* bus name has no owner even after one activation attempt -> ``FAIL``, exit 1
* ``GetStatus`` and ``GetCapabilities`` return valid JSON with a ``backend``
  field -> exit 0

Exception details are sanitized (exception type only) so paths or bus
internals never leak into the output.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

# Make the package root importable no matter where we are executed from:
# the script lives in desktop/bridge/, the importable root is two levels up
# (repo root in development, /opt/trimum in deployment).
_ROOT = str(Path(__file__).resolve().parents[2])
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

try:
    from gi.repository import Gio, GLib
except ImportError:
    print("SKIP: PyGObject not available")
    sys.exit(77)

import desktop.bridge.contract as contract


def _name_has_owner(connection, name: str) -> bool:
    reply = connection.call_sync(
        "org.freedesktop.DBus",
        "/org/freedesktop/DBus",
        "org.freedesktop.DBus",
        "NameHasOwner",
        GLib.Variant("(s)", (name,)),
        None,
        Gio.DBusCallFlags.NONE,
        -1,
        None,
    )
    return bool(reply.unpack()[0])


def _make_proxy() -> "Gio.DBusProxy":
    return Gio.DBusProxy.new_for_bus_sync(
        Gio.BusType.SESSION,
        Gio.DBusProxyFlags.NONE,
        None,
        contract.BUS_NAME,
        contract.OBJECT_PATH,
        contract.INTERFACE,
        None,
    )


def _main() -> int:
    try:
        connection = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    except Exception:
        print("SKIP: no usable session bus")
        return 77

    if not _name_has_owner(connection, contract.BUS_NAME):
        # One activation attempt: a proxy for the well-known name triggers
        # D-Bus activation; Ping blocks until the service answers.
        peer = Gio.DBusProxy.new_for_bus_sync(
            Gio.BusType.SESSION,
            Gio.DBusProxyFlags.NONE,
            None,
            contract.BUS_NAME,
            contract.OBJECT_PATH,
            "org.freedesktop.DBus.Peer",
            None,
        )
        try:
            peer.call_sync("Ping", GLib.Variant("()", ()), Gio.DBusCallFlags.NONE, -1, None)
        except Exception:
            pass
        if not _name_has_owner(connection, contract.BUS_NAME):
            print("FAIL: bus name has no owner after the activation attempt")
            return 1

    try:
        proxy = _make_proxy()
        status_raw = proxy.call_sync("GetStatus", GLib.Variant("()", ()), Gio.DBusCallFlags.NONE, -1, None).unpack()[0]
        caps_raw = proxy.call_sync("GetCapabilities", GLib.Variant("()", ()), Gio.DBusCallFlags.NONE, -1, None).unpack()[0]
        status = json.loads(status_raw)
        caps = json.loads(caps_raw)
        if not isinstance(status, dict) or "backend" not in status:
            print("FAIL: GetStatus payload missing 'backend'")
            return 1
        if not isinstance(caps, dict) or "backend" not in caps:
            print("FAIL: GetCapabilities payload missing 'backend'")
            return 1
        print(
            "OK: GetStatus/GetCapabilities returned valid JSON "
            f"(backend={status['backend']})"
        )
        return 0
    except Exception as error:
        print("FAIL: " + type(error).__name__)
        return 1


if __name__ == "__main__":
    sys.exit(_main())
