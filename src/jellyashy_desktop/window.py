"""The window: JellyAshy's web app in a WebKitGTK view, mpv behind it."""

from __future__ import annotations

import os
import socket
from pathlib import Path

from gi.repository import Adw, Gdk, GLib, Gtk, WebKit

from . import APP_NAME, APP_VERSION, bridge, pip
from .player import VideoView
from .remote import Remotes

WEB_DIR = Path(__file__).parent / "web"
# How often the page learns the position while a video is open.
_STATUS_MS = 250


def data_dir() -> Path:
    return Path(GLib.get_user_data_dir()) / "jellyashy"


def cache_dir() -> Path:
    return Path(GLib.get_user_cache_dir()) / "jellyashy"


def device_info() -> dict:
    """What the page asks of the device (androidInfo in the web app)."""
    return {
        "model": socket.gethostname()[:64] or "Linux",
        "tv": False,
        "mode": "tv",
        "uhd": True,
        "hevc": True,
        "ac3": True,
        "sdk": 0,
        "pip": True,
    }


def is_app_uri(uri: str) -> bool:
    """The app's own pages (everything else opens in the browser)."""
    return uri.startswith("file://") or uri.startswith("about:")


class JellyAshyWindow(Adw.ApplicationWindow):
    def __init__(self, app: Adw.Application):
        super().__init__(application=app, title=APP_NAME)
        self.set_default_size(1280, 720)
        # The page scales with the window's width, like a TV: narrower, its text can't be read.
        self.set_size_request(800, 450)
        self.add_css_class("jellyashy-window")
        self._status_source = 0
        self._inhibit = 0
        self._tracks_dirty = False

        user_agent = f"{APP_NAME}/{APP_VERSION} (Linux)"
        self.video = VideoView(user_agent)
        # TVs the videos can go to (Chromecast, DLNA): the page's TV button.
        self.remotes = Remotes(self._on_remote_event)
        self._casting = False
        self._pip: pip.PipWindow | None = None
        self._devices_source = 0
        self._remote_status_source = 0
        self.video.set_visible(False)
        self.video.connect("state-changed", self._on_state)
        self.video.connect("tracks-changed", self._on_tracks)
        self.video.connect("failed", self._on_failed)

        self.web = self._make_web(user_agent)

        overlay = Gtk.Overlay()
        overlay.add_css_class("jellyashy-backdrop")
        overlay.set_child(self.video)
        self._video_holder = overlay
        overlay.add_overlay(self.web)

        # No separate title bar: a transparent one floats over the page (the
        # page keeps its top line clear for it), to move the window and with
        # its buttons. It hides in full screen and while a video plays, and
        # comes back when the pointer goes up there.
        header = Adw.HeaderBar(show_title=False)
        header.add_css_class("jellyashy-titlebar")
        # Just the icon, like the window's own buttons beside it.
        full = Gtk.Button(icon_name="view-fullscreen-symbolic", tooltip_text="F / F11", css_classes=["flat"])
        full.connect("clicked", lambda *_: self._toggle_fullscreen())
        header.pack_end(full)
        # Its left end stays free: the page's back arrow sits there.
        self._titlebar = Gtk.Revealer(child=header, reveal_child=True, valign=Gtk.Align.START, margin_start=72,
                                      transition_type=Gtk.RevealerTransitionType.CROSSFADE)
        overlay.add_overlay(self._titlebar)
        self._titlebar_timer = 0
        motion = Gtk.EventControllerMotion()
        motion.connect("motion", self._on_motion)
        overlay.add_controller(motion)
        self.set_content(overlay)
        self.connect("notify::fullscreened", lambda *_: self._sync_titlebar())

        keys = Gtk.ShortcutController()
        keys.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        keys.add_shortcut(Gtk.Shortcut.new(
            Gtk.ShortcutTrigger.parse_string("F11"),
            Gtk.CallbackAction.new(lambda *_: self._toggle_fullscreen()),
        ))
        self.add_controller(keys)
        self.connect("close-request", self._on_close)

        self.web.load_uri((WEB_DIR / "index.html").as_uri())
        from . import devtools

        self._test_hook = devtools.install(self)

    # ---- the web view -----------------------------------------------------

    def _make_web(self, user_agent: str) -> WebKit.WebView:
        data_dir().mkdir(parents=True, exist_ok=True)
        cache_dir().mkdir(parents=True, exist_ok=True)
        # Its own place on disk: the sign-in (localStorage) survives restarts.
        session = WebKit.NetworkSession.new(str(data_dir()), str(cache_dir()))

        content = WebKit.UserContentManager()
        content.add_script(WebKit.UserScript.new(
            bridge.shim(device_info()),
            WebKit.UserContentInjectedFrames.TOP_FRAME,
            WebKit.UserScriptInjectionTime.START,
            None, None,
        ))
        content.register_script_message_handler(bridge.MESSAGE_HANDLER, None)
        content.connect(f"script-message-received::{bridge.MESSAGE_HANDLER}", self._on_message)

        web = WebKit.WebView(network_session=session, user_content_manager=content)
        settings = web.get_settings()
        settings.set_user_agent(f"{settings.get_user_agent()} {user_agent}")
        # The app is a local file that talks to any Jellyfin server (http or https).
        settings.set_allow_file_access_from_file_urls(True)
        settings.set_allow_universal_access_from_file_urls(True)
        settings.set_enable_developer_extras(bool(os.environ.get("JELLYASHY_DEVTOOLS")))
        settings.set_hardware_acceleration_policy(WebKit.HardwareAccelerationPolicy.ALWAYS)
        settings.set_enable_back_forward_navigation_gestures(False)
        # The wheel and the touchpad glide (the lists scroll natively).
        settings.set_enable_smooth_scrolling(True)
        # Transparent: the video shows through while one plays.
        web.set_background_color(Gdk.RGBA(red=0, green=0, blue=0, alpha=0))
        web.connect("decide-policy", self._on_policy)
        web.connect("create", self._on_create)
        web.connect("context-menu", lambda *_: not os.environ.get("JELLYASHY_DEVTOOLS"))
        web.connect("web-process-terminated", self._on_crash)
        web.set_hexpand(True)
        web.set_vexpand(True)
        return web

    def _on_policy(self, _web, decision, kind) -> bool:
        if kind != WebKit.PolicyDecisionType.NAVIGATION_ACTION:
            return False
        uri = decision.get_navigation_action().get_request().get_uri()
        if is_app_uri(uri):
            return False
        # The site, donations, help: in the browser.
        decision.ignore()
        self._open_external(uri)
        return True

    def _on_create(self, _web, action):
        uri = action.get_request().get_uri()
        if uri and not is_app_uri(uri):
            self._open_external(uri)
        return None

    def _open_external(self, uri: str) -> None:
        Gtk.UriLauncher.new(uri).launch(self, None, None, None)

    def _on_crash(self, _web, _reason) -> None:
        # The page's process died (out of memory): start it again.
        self._close_pip(show=False)
        self.video.stop()
        self.web.load_uri((WEB_DIR / "index.html").as_uri())

    def _run(self, script: str) -> None:
        self.web.evaluate_javascript(script, -1, None, None, None, None, None)

    # ---- the page's calls ---------------------------------------------------

    def _on_message(self, _content, value) -> None:
        command = bridge.parse_message(value.to_string())
        if command is None:
            return
        cmd, arg = command.cmd, command.arg
        if cmd == "load":
            load = bridge.parse_load(arg)
            if load is None:
                return
            if self.remotes.connected:
                # A TV plays it: the window only keeps the controls.
                meta = load.extra.get("cast") or {}
                self.video.stop()
                self.video.set_visible(False)
                self._casting = True
                self.remotes.load(load.url, str(meta.get("title") or ""), load.start, str(meta.get("image") or ""))
                self._start_remote_status()
                return
            if self._casting:
                self._casting = False
                self.remotes.stop()
            self.video.set_visible(True)
            self.video.load(load.url, load.start, load.user_agent)
            self._start_status()
        elif cmd == "stop":
            self._close_pip(show=False)
            if self._casting:
                self._casting = False
                self.remotes.stop()
                self._stop_remote_status()
            self.video.stop()
            self.video.set_visible(False)
            self._stop_status()
        elif cmd == "play":
            (self.remotes if self._casting else self.video).play()
        elif cmd == "pause":
            (self.remotes if self._casting else self.video).pause()
        elif cmd == "seek":
            (self.remotes if self._casting else self.video).seek(bridge.to_number(arg))
        elif cmd == "rate":
            self.video.set_rate(bridge.to_number(arg, 1.0))
        elif cmd == "audio":
            self.video.set_audio(str(arg))
        elif cmd == "aspect":
            self.video.set_aspect(str(arg))
        elif cmd == "exit":
            self.close()
        elif cmd == "fullscreen":
            self._toggle_fullscreen()
        elif cmd == "castscan":
            self.remotes.scan(bool(arg))
            if arg and not self._devices_source:
                self._push_devices()
                self._devices_source = GLib.timeout_add(1000, self._push_devices)
            elif not arg and self._devices_source:
                GLib.source_remove(self._devices_source)
                self._devices_source = 0
        elif cmd == "castconnect":
            self.remotes.connect(str(arg))
        elif cmd == "castoff":
            self.remotes.disconnect()
        elif cmd == "pip":
            texts = bridge.parse_pip(arg)
            if texts is not None:
                self._open_pip(texts)
        elif cmd == "pipoff":
            self._close_pip(show=True)

    # ---- the floating window ------------------------------------------------

    def _open_pip(self, texts: dict[str, str]) -> None:
        if self._pip is not None or self._casting or not self.video.active:
            return
        if self.is_fullscreen():
            self.unfullscreen()
        self._video_holder.set_child(None)
        self._pip = pip.PipWindow(self.video, texts, pip.x11_display())
        self._pip.connect("back", lambda *_: self._close_pip(show=True))
        self._pip.present()
        self._run(bridge.event_script({"type": "pip", "on": True}))

    def _close_pip(self, show: bool) -> None:
        window, self._pip = self._pip, None
        if window is None:
            return
        window.release_video()
        self._video_holder.set_child(self.video)
        token = pip.activation_token(window.get_display()) if show else None
        window.destroy()
        self._run(bridge.event_script({"type": "pip", "on": False}))
        if show:
            if token is not None:
                self.get_surface().set_startup_id(token)
            self.present()

    # ---- TVs ----------------------------------------------------------------

    def _on_remote_event(self, event: dict) -> bool:
        if event.get("type") == "cast":
            self._run(bridge.cast_script(self.remotes.info()))
            if event.get("state") == "none" and self._casting:
                self._casting = False
                self._stop_remote_status()
        elif event.get("type") == "state":
            self._set_inhibit(False)
        self._run(bridge.event_script(event))
        return False

    def _push_devices(self) -> bool:
        self._run(bridge.cast_script(self.remotes.info(), self.remotes.devices()))
        return GLib.SOURCE_CONTINUE

    def _start_remote_status(self) -> None:
        if not self._remote_status_source:
            self._remote_status_source = GLib.timeout_add(_STATUS_MS, self._push_remote_status)

    def _stop_remote_status(self) -> None:
        if self._remote_status_source:
            GLib.source_remove(self._remote_status_source)
            self._remote_status_source = 0

    def _push_remote_status(self) -> bool:
        if not self._casting:
            self._remote_status_source = 0
            return GLib.SOURCE_REMOVE
        self._run(bridge.status_script(self.remotes.status()))
        return GLib.SOURCE_CONTINUE

    # ---- the player's news to the page --------------------------------------

    def _on_state(self, _video, state: str) -> None:
        self._sync_titlebar()
        if state != "idle":
            self._run(bridge.event_script({"type": "state", "state": state}))
        self._set_inhibit(state in ("loading", "playing", "buffering"))

    def _on_tracks(self, _video) -> None:
        self._tracks_dirty = True

    def _on_failed(self, _video, message: str, detail: str) -> None:
        self._run(bridge.event_script({"type": "error", "message": message, "detail": detail}))

    def _start_status(self) -> None:
        if not self._status_source:
            self._status_source = GLib.timeout_add(_STATUS_MS, self._push_status)

    def _stop_status(self) -> None:
        if self._status_source:
            GLib.source_remove(self._status_source)
            self._status_source = 0

    def _push_status(self) -> bool:
        if not self.video.active:
            self._status_source = 0
            return GLib.SOURCE_REMOVE
        tracks = None
        if self._tracks_dirty:
            self._tracks_dirty = False
            tracks = self.video.tracks()
        self._run(bridge.status_script(self.video.status(), tracks))
        if tracks is not None:
            self._run(bridge.event_script({"type": "tracks"}))
        return GLib.SOURCE_CONTINUE

    def _set_inhibit(self, on: bool) -> None:
        """No screen saver or sleep while a video plays."""
        app = self.get_application()
        if on and not self._inhibit and app is not None:
            flags = Gtk.ApplicationInhibitFlags.IDLE | Gtk.ApplicationInhibitFlags.SUSPEND
            self._inhibit = app.inhibit(self, flags, APP_NAME)
        elif not on and self._inhibit and app is not None:
            app.uninhibit(self._inhibit)
            self._inhibit = 0

    # ---- the window ----------------------------------------------------------

    def _titlebar_wanted(self) -> bool:
        return not self.is_fullscreen() and not self.video.active

    def _sync_titlebar(self) -> None:
        self._titlebar.set_reveal_child(self._titlebar_wanted())

    def _on_motion(self, _controller, _x: float, y: float) -> None:
        if self._titlebar_wanted() or self.is_fullscreen():
            return
        # Over a video: the buttons show while the pointer is near the top.
        if y < 64:
            self._titlebar.set_reveal_child(True)
            if self._titlebar_timer:
                GLib.source_remove(self._titlebar_timer)
            self._titlebar_timer = GLib.timeout_add(2500, self._hide_titlebar)

    def _hide_titlebar(self) -> bool:
        self._titlebar_timer = 0
        self._sync_titlebar()
        return GLib.SOURCE_REMOVE

    def _toggle_fullscreen(self) -> bool:
        if self.is_fullscreen():
            self.unfullscreen()
        else:
            self.fullscreen()
        return True

    def _on_close(self, _window) -> bool:
        self._close_pip(show=False)
        self.remotes.shutdown()
        self._stop_status()
        self._set_inhibit(False)
        self.video.terminate()
        return False
