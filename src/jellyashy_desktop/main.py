"""Entry point."""

from __future__ import annotations

import sys

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("WebKit", "6.0")


def main() -> int:
    from gi.repository import GLib

    from . import APP_ID
    from .application import JellyAshyApplication

    # The name X11 windows carry (the floating window's WM_CLASS), not "__main__.py".
    GLib.set_prgname(APP_ID)
    return JellyAshyApplication().run(sys.argv)
