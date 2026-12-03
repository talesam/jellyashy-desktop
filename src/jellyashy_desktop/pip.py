"""The floating window (picture in picture): the video above the other windows.

A Wayland window cannot ask to stay above the others (GNOME offers no way);
an X11 window can, with _NET_WM_STATE_ABOVE. So the floating window opens
on the X11 display (XWayland on a Wayland session), in this same process:
the video widget moves into it and back, and the video goes on without
reloading. Without an X11 display it opens beside the main window, as a
normal one.
"""

from __future__ import annotations

import ctypes
import warnings
from typing import ClassVar

import gi
from gi.repository import Adw, Gdk, Gio, GLib, GObject, Gtk

from . import APP_ID, APP_NAME
from .player import VideoView

try:
    gi.require_version("GdkX11", "4.0")
    from gi.repository import GdkX11
except (ImportError, ValueError):  # GTK built without X11
    GdkX11 = None

# Widths the window steps through with − and +, 16:9; it opens at the third.
SIZES = (320, 400, 480, 576, 704, 864)
_FIRST_SIZE = 2
# Away from the screen's bottom right corner.
_MARGIN = 32
_SEEK_S = 10
# The buttons go after the pointer has been still this long.
_CONTROLS_MS = 2500

_CSS = b"""
window.jellyashy-pip { background: black; }
.jellyashy-pip-controls { margin: 10px; padding: 4px; border-radius: 999px; background: rgba(0, 0, 0, 0.6); }
"""

_x11_display: Gdk.Display | None = None
_x11_tried = False
_styled: set[Gdk.Display] = set()


def _style(display: Gdk.Display) -> None:
    """The app's dark look and the window's own rules, once per display."""
    if display in _styled:
        return
    _styled.add(display)
    Adw.StyleManager.get_for_display(display).set_color_scheme(Adw.ColorScheme.FORCE_DARK)
    css = Gtk.CssProvider()
    css.load_from_bytes(GLib.Bytes.new(_CSS))
    Gtk.StyleContext.add_provider_for_display(display, css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)


def x11_display() -> Gdk.Display | None:
    """The X11 display, opened once with the app's identity; None without one."""
    global _x11_display, _x11_tried
    if _x11_tried:
        return _x11_display
    _x11_tried = True
    name = GLib.getenv("DISPLAY")
    if GdkX11 is None or not name:
        return None
    display = Gdk.Display.open(name)
    if not isinstance(display, GdkX11.X11Display):
        return None
    with warnings.catch_warnings():
        # GTK deprecated its X11 backend (4.18); this is the only way to stay above.
        warnings.simplefilter("ignore", DeprecationWarning)
        # The window's WM_CLASS: the docks find the app (StartupWMClass), not "python".
        GdkX11.X11Display.set_program_class(display, APP_ID)
    # The X11 display takes the desktop's icon theme (XSETTINGS), where some of
    # these icons were missing: the app's own look instead.
    Gtk.Settings.get_for_display(display).set_property("gtk-icon-theme-name", "Adwaita")
    _x11_display = display
    return display


def activation_token(display: Gdk.Display) -> str | None:
    """A token that brings the app's Wayland window forward, even minimized,
    after a click or key in this X11 display's window; None on other displays.

    A Wayland window comes forward only with a token from a recent input.
    Mutter takes an X11 startup notification ID for one: its time is that of
    the last click or key here.
    """
    if GdkX11 is None or not isinstance(display, GdkX11.X11Display):
        return None
    app = Gio.AppInfo.create_from_commandline(APP_ID, APP_NAME, Gio.AppInfoCreateFlags.NONE)
    return display.get_app_launch_context().get_startup_notify_id(app, [])


class _ClientMessage(ctypes.Structure):
    """XClientMessageEvent, padded to the size of an XEvent."""

    _fields_: ClassVar = [
        ("type", ctypes.c_int), ("serial", ctypes.c_ulong), ("send_event", ctypes.c_int),
        ("display", ctypes.c_void_p), ("window", ctypes.c_ulong), ("message_type", ctypes.c_ulong),
        ("format", ctypes.c_int), ("data", ctypes.c_long * 5), ("pad", ctypes.c_long * 16),
    ]


_CLIENT_MESSAGE = 33
_NET_WM_STATE_ADD = 1
_SUBSTRUCTURE_MASK = (1 << 19) | (1 << 20)


def _place_above(xid: int, x: int, y: int) -> None:
    """Asks the window manager to keep the X11 window [xid] above the others, at (x, y)."""
    lib = ctypes.CDLL("libX11.so.6")
    lib.XOpenDisplay.restype = ctypes.c_void_p
    lib.XOpenDisplay.argtypes = [ctypes.c_char_p]
    lib.XInternAtom.restype = ctypes.c_ulong
    lib.XInternAtom.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
    lib.XDefaultRootWindow.restype = ctypes.c_ulong
    lib.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
    lib.XSendEvent.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_long, ctypes.c_void_p]
    lib.XMoveWindow.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_int]
    lib.XFlush.argtypes = [ctypes.c_void_p]
    lib.XCloseDisplay.argtypes = [ctypes.c_void_p]
    dpy = lib.XOpenDisplay(None)
    if not dpy:
        return
    message = _ClientMessage()
    message.type = _CLIENT_MESSAGE
    message.send_event = 1
    message.window = xid
    message.message_type = lib.XInternAtom(dpy, b"_NET_WM_STATE", 0)
    message.format = 32
    message.data[0] = _NET_WM_STATE_ADD
    message.data[1] = lib.XInternAtom(dpy, b"_NET_WM_STATE_ABOVE", 0)
    message.data[3] = 1  # asked by an application
    lib.XSendEvent(dpy, lib.XDefaultRootWindow(dpy), 0, _SUBSTRUCTURE_MASK, ctypes.byref(message))
    lib.XMoveWindow(dpy, xid, x, y)
    lib.XFlush(dpy)
    lib.XCloseDisplay(dpy)


def size_of(step: int) -> tuple[int, int]:
    """The window's size at [step] of SIZES (clamped), 16:9."""
    width = SIZES[min(len(SIZES) - 1, max(0, step))]
    return width, round(width * 9 / 16)


class PipWindow(Gtk.Window):
    """The video alone in a small window, with a few buttons over it."""

    __gtype_name__ = "JellyAshyPipWindow"

    __gsignals__: ClassVar[dict] = {
        # Back to the app's window (the button, Esc or closing the window).
        "back": (GObject.SignalFlags.RUN_FIRST, None, ()),
    }

    def __init__(self, video: VideoView, texts: dict[str, str], display: Gdk.Display | None):
        width, height = size_of(_FIRST_SIZE)
        super().__init__(title=f"{texts['title']} — JellyAshy", decorated=False,
                         default_width=width, default_height=height)
        if display is not None:
            self.set_display(display)
        _style(self.get_display())
        self.set_icon_name(APP_ID)
        self.add_css_class("jellyashy-pip")
        self._video = video
        self._texts = texts
        self._step = _FIRST_SIZE
        self._hide_source = 0

        # Dragging the video moves the window.
        self._handle = Gtk.WindowHandle(child=video)
        click = Gtk.GestureClick()
        click.connect("released", lambda _g, presses, _x, _y: presses == 1 and self._toggle_pause())
        self._handle.add_controller(click)

        self._play = self._button("media-playback-pause-symbolic", texts["pause"], self._toggle_pause)
        bar = Gtk.Box(spacing=2, halign=Gtk.Align.CENTER, valign=Gtk.Align.END,
                      css_classes=["jellyashy-pip-controls"])
        bar.append(self._button("media-seek-backward-symbolic", texts["back10"], lambda: self._seek(-_SEEK_S)))
        bar.append(self._play)
        bar.append(self._button("media-seek-forward-symbolic", texts["forward10"], lambda: self._seek(_SEEK_S)))
        bar.append(self._button("zoom-out-symbolic", texts["smaller"], lambda: self._resize(-1)))
        bar.append(self._button("zoom-in-symbolic", texts["bigger"], lambda: self._resize(1)))
        bar.append(self._button("view-fullscreen-symbolic", texts["back"], lambda: self.emit("back")))
        self._controls = Gtk.Revealer(child=bar, reveal_child=True, halign=Gtk.Align.CENTER, valign=Gtk.Align.END,
                                      transition_type=Gtk.RevealerTransitionType.CROSSFADE)

        overlay = Gtk.Overlay(child=self._handle)
        overlay.add_overlay(self._controls)
        motion = Gtk.EventControllerMotion()
        motion.connect("motion", lambda *_: self._show_controls())
        motion.connect("leave", lambda *_: self._hide_controls())
        overlay.add_controller(motion)
        self.set_child(overlay)

        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", self._on_key)
        self.add_controller(keys)
        self._state_handler = video.connect("state-changed", lambda _v, state: self._sync_play(state))
        self._sync_play(video.state)
        self.connect("map", lambda *_: GLib.idle_add(self._keep_above))
        self.connect("close-request", self._on_close_request)
        self._show_controls()

    def _button(self, icon: str, label: str, action) -> Gtk.Button:
        button = Gtk.Button(icon_name=icon, tooltip_text=label, css_classes=["circular", "flat"])
        button.update_property([Gtk.AccessibleProperty.LABEL], [label])
        button.connect("clicked", lambda *_: action())
        return button

    def release_video(self) -> None:
        """Gives the video widget back (before the window goes)."""
        self._video.disconnect(self._state_handler)
        self._handle.set_child(None)

    # ---- the player ------------------------------------------------------

    def _toggle_pause(self) -> None:
        if self._video.state == "paused":
            self._video.play()
        else:
            self._video.pause()
        self._show_controls()

    def _seek(self, delta: float) -> None:
        self._video.seek(self._video.status()["pos"] + delta)
        self._show_controls()

    def _sync_play(self, state: str) -> None:
        paused = state == "paused"
        label = self._texts["play"] if paused else self._texts["pause"]
        self._play.set_icon_name("media-playback-start-symbolic" if paused else "media-playback-pause-symbolic")
        self._play.set_tooltip_text(label)
        self._play.update_property([Gtk.AccessibleProperty.LABEL], [label])

    # ---- the window ------------------------------------------------------

    def _resize(self, delta: int) -> None:
        self._step = min(len(SIZES) - 1, max(0, self._step + delta))
        self.set_default_size(*size_of(self._step))
        self._show_controls()

    def _keep_above(self) -> bool:
        display = self.get_display()
        if GdkX11 is None or not isinstance(display, GdkX11.X11Display):
            return GLib.SOURCE_REMOVE
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            xid = GdkX11.X11Surface.get_xid(self.get_surface())
        monitors = display.get_monitors()
        area = monitors.get_item(0).get_geometry() if monitors.get_n_items() else None
        width, height = size_of(self._step)
        x = area.x + area.width - width - _MARGIN if area else 0
        y = area.y + area.height - height - _MARGIN if area else 0
        _place_above(xid, x, y)
        return GLib.SOURCE_REMOVE

    def _show_controls(self) -> None:
        self._controls.set_reveal_child(True)
        if self._hide_source:
            GLib.source_remove(self._hide_source)
        self._hide_source = GLib.timeout_add(_CONTROLS_MS, self._hide_controls)

    def _hide_controls(self) -> bool:
        if self._hide_source:
            GLib.source_remove(self._hide_source)
            self._hide_source = 0
        self._controls.set_reveal_child(False)
        return GLib.SOURCE_REMOVE

    def _on_key(self, _controller, keyval: int, _code: int, _state) -> bool:
        if keyval == Gdk.KEY_Escape:
            self.emit("back")
        elif keyval == Gdk.KEY_space:
            self._toggle_pause()
        elif keyval == Gdk.KEY_Left:
            self._seek(-_SEEK_S)
        elif keyval == Gdk.KEY_Right:
            self._seek(_SEEK_S)
        elif keyval in (Gdk.KEY_plus, Gdk.KEY_equal, Gdk.KEY_KP_Add):
            self._resize(1)
        elif keyval in (Gdk.KEY_minus, Gdk.KEY_KP_Subtract):
            self._resize(-1)
        else:
            return False
        return True

    def _on_close_request(self, _window) -> bool:
        # Closed by the window manager (Alt+F4): the video goes back to the app.
        if self._hide_source:
            GLib.source_remove(self._hide_source)
            self._hide_source = 0
        self.emit("back")
        return True
