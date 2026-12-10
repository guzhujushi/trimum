"""Trimum desktop integration (GNOME-first).

This package is intentionally minimal at import time: ``import desktop`` must
not pull in PyGObject or ``trimum_core``.  Heavy or optional dependencies are
imported lazily inside the modules that actually need them, so the desktop
package stays installable/importable even when the Core is absent.
"""

__all__ = ["bridge"]
