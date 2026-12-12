"""Trimum desktop control center (G2 slice 2).

* :mod:`desktop.app.client` — GTK-free asynchronous Bridge client with an
  injectable transport (default: Gio D-Bus session calls, lazy ``gi`` import).
* :mod:`desktop.app.main` — GTK4/Libadwaita control-center window; requires
  PyGObject (Gtk 4 / Adw 1) and is only importable where it is installed.

Importing this package pulls in neither PyGObject nor ``trimum_core``.
"""

__all__ = ["client"]
