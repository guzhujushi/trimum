"""Desktop Bridge (D-Bus service) package.

Importing this package does not import PyGObject or ``trimum_core``:

* :mod:`desktop.bridge.contract`  -- frozen D-Bus contract (pure stdlib).
* :mod:`desktop.bridge.service`   -- Mock Core, handlers, optional Gio shell.

Use ``desktop.bridge.contract`` / ``desktop.bridge.service`` directly; the
submodules are not auto-imported here so package import stays side-effect free.
"""

__all__ = ["contract", "service"]
