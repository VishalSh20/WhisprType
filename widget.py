"""
widget.py – floating pill overlay for WhisperType (Wayland-native).

Uses GTK3 + gtk-layer-shell to render a small rounded pill anchored to the
bottom-right corner on the *overlay* layer so it floats above everything
without window-manager management.

States
------
idle        dark semi-transparent  – waiting for hotkey
recording   pulsing red            – capturing audio
processing  amber + cycling dots   – transcribing / formatting
done        green flash            – briefly shown after a successful paste
error       dim red                – something went wrong
"""

import os
import sys
import threading
from typing import Callable

import cairo
import gi

gi.require_version("Gdk", "3.0")
gi.require_version("Gtk", "3.0")
gi.require_version("GtkLayerShell", "0.1")
from gi.repository import Gdk, GLib, Gtk, GtkLayerShell  # noqa: E402


# ── CSS theme ─────────────────────────────────────────────────────────────────

_CSS = b"""
window {
    background-color: transparent;
}

#whispr-pill {
    font-family: "Inter", "Cantarell", "Noto Sans", sans-serif;
    font-size: 13px;
    font-weight: 600;
    padding: 7px 18px;
    border-radius: 20px;
    min-height: 16px;
    border: 1px solid rgba(255, 255, 255, 0.08);
    transition: 300ms ease;
}

#whispr-pill.idle {
    background-color: rgba(30, 30, 40, 0.75);
    color: rgba(180, 180, 195, 0.90);
    border-color: rgba(255, 255, 255, 0.06);
}

#whispr-pill.recording {
    background-color: rgba(185, 28, 28, 0.92);
    color: #fecaca;
    border-color: rgba(252, 165, 165, 0.30);
}

#whispr-pill.recording-dim {
    background-color: rgba(127, 29, 29, 0.78);
    color: #fca5a5;
    border-color: rgba(252, 165, 165, 0.12);
}

#whispr-pill.processing {
    background-color: rgba(146, 64, 14, 0.88);
    color: #fde68a;
    border-color: rgba(253, 232, 138, 0.20);
}

#whispr-pill.done {
    background-color: rgba(6, 95, 70, 0.90);
    color: #a7f3d0;
    border-color: rgba(167, 243, 208, 0.25);
}

#whispr-pill.error {
    background-color: rgba(75, 55, 55, 0.82);
    color: #fca5a5;
    border-color: rgba(252, 165, 165, 0.15);
}
"""

_ICONS = {
    "idle":       "🎤",
    "recording":  "●",
    "processing": "⏳",
    "done":       "✓",
    "error":      "✗",
}

_DEFAULTS = {
    "idle":       "Ready",
    "recording":  "Recording",
    "processing": "Transcribing",
    "done":       "Pasted",
    "error":      "Error",
}

_ALL_CLASSES = {"idle", "recording", "recording-dim", "processing", "done", "error"}


# ── Widget class ──────────────────────────────────────────────────────────────

class TrayWidget:
    """
    Floating pill overlay that reflects WhisperType recording state.

    Usage
    -----
    widget = TrayWidget(on_quit=lambda: ...)
    widget.start()          # non-blocking, runs GTK in a daemon thread
    widget.set_state("recording", "Speak now…")
    widget.set_state("done",      "Pasted ✓")
    widget.stop()
    """

    _DONE_RESET_SECS = 2.0

    def __init__(self, on_quit: Callable | None = None):
        self._on_quit = on_quit
        self._window: Gtk.Window | None = None
        self._label: Gtk.Label | None = None
        self._thread: threading.Thread | None = None

        # GLib source IDs for running animations / timers
        self._pulse_id: int = 0
        self._dots_id: int = 0
        self._reset_id: int = 0

        self._current_state: str = "idle"
        self._pulse_on: bool = True
        self._dot_count: int = 0
        self._dots_base: str = ""

    # ── Public API ────────────────────────────────────────────────────────────

    def set_state(self, state: str, tooltip: str = ""):
        """Update widget appearance. Thread-safe (marshalled via GLib)."""
        GLib.idle_add(self._apply_state, state, tooltip)

    def start(self):
        """Spawn the floating pill in a background daemon thread."""
        self._thread = threading.Thread(target=self._run_gtk, daemon=True)
        self._thread.start()

    def stop(self):
        """Cleanly tear down the GTK window."""
        GLib.idle_add(self._shutdown)

    # ── GTK initialisation ────────────────────────────────────────────────────

    def _run_gtk(self):
        Gtk.init(None)
        self._install_css()
        self._build_window()
        Gtk.main()

    def _install_css(self):
        provider = Gtk.CssProvider()
        provider.load_from_data(_CSS)
        Gtk.StyleContext.add_provider_for_screen(
            Gdk.Screen.get_default(),
            provider,
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
        )

    def _build_window(self):
        win = Gtk.Window()
        win.set_decorated(False)
        win.set_resizable(False)
        win.set_app_paintable(True)

        # ── RGBA visual for transparency ──
        screen = win.get_screen()
        visual = screen.get_rgba_visual()
        if visual:
            win.set_visual(visual)

        # Clear the window background to fully transparent
        win.connect("draw", self._on_draw)

        # ── Layer-shell: overlay, bottom-right, no keyboard grab ──
        GtkLayerShell.init_for_window(win)
        GtkLayerShell.set_layer(win, GtkLayerShell.Layer.OVERLAY)
        GtkLayerShell.set_namespace(win, "whispertype")

        GtkLayerShell.set_anchor(win, GtkLayerShell.Edge.BOTTOM, True)
        GtkLayerShell.set_anchor(win, GtkLayerShell.Edge.RIGHT, True)
        GtkLayerShell.set_margin(win, GtkLayerShell.Edge.BOTTOM, 24)
        GtkLayerShell.set_margin(win, GtkLayerShell.Edge.RIGHT, 24)

        GtkLayerShell.set_keyboard_mode(
            win, GtkLayerShell.KeyboardMode.NONE
        )

        # ── Pill label ──
        self._label = Gtk.Label(label=f"{_ICONS['idle']} {_DEFAULTS['idle']}")
        self._label.set_name("whispr-pill")
        self._label.get_style_context().add_class("idle")

        # ── EventBox for right-click menu ──
        ebox = Gtk.EventBox()
        ebox.add(self._label)
        ebox.connect("button-press-event", self._on_click)

        win.add(ebox)
        win.connect("destroy", Gtk.main_quit)
        win.show_all()
        self._window = win

    # ── Transparent background ────────────────────────────────────────────────

    @staticmethod
    def _on_draw(_widget, cr):
        cr.set_source_rgba(0, 0, 0, 0)
        cr.set_operator(cairo.OPERATOR_SOURCE)
        cr.paint()
        return False  # propagate to child widgets

    # ── State management ──────────────────────────────────────────────────────

    def _apply_state(self, state: str, tooltip: str):
        """Apply visual state — called on the GTK thread."""
        if self._label is None:
            return False  # widget not ready yet

        self._cancel_animations()
        self._current_state = state

        # Swap CSS class
        ctx = self._label.get_style_context()
        for cls in _ALL_CLASSES:
            ctx.remove_class(cls)
        ctx.add_class(state)

        icon = _ICONS.get(state, "")
        text = tooltip or _DEFAULTS.get(state, state.capitalize())

        if state == "recording":
            self._label.set_text(f"{icon} {text}")
            self._pulse_on = True
            self._pulse_id = GLib.timeout_add(600, self._pulse_tick)

        elif state == "processing":
            # Strip trailing ellipsis so dots animation looks clean
            self._dots_base = text.rstrip("….")
            self._dot_count = 0
            self._label.set_text(f"{icon} {self._dots_base}")
            self._dots_id = GLib.timeout_add(400, self._dots_tick)

        elif state in ("done", "error"):
            self._label.set_text(f"{icon} {text}")
            self._reset_id = GLib.timeout_add(
                int(self._DONE_RESET_SECS * 1000),
                self._reset_to_idle,
            )

        else:  # idle
            self._label.set_text(f"{icon} {text}")

        return False  # remove from idle_add queue

    # ── Animations ────────────────────────────────────────────────────────────

    def _pulse_tick(self) -> bool:
        """Toggle .recording ↔ .recording-dim for a breathing glow."""
        if self._current_state != "recording":
            return False

        ctx = self._label.get_style_context()
        if self._pulse_on:
            ctx.remove_class("recording")
            ctx.add_class("recording-dim")
        else:
            ctx.remove_class("recording-dim")
            ctx.add_class("recording")
        self._pulse_on = not self._pulse_on
        return True  # keep repeating

    def _dots_tick(self) -> bool:
        """Cycle trailing dots: ('', '.', '..', '...')."""
        if self._current_state != "processing":
            return False

        self._dot_count = (self._dot_count + 1) % 4
        dots = "." * self._dot_count
        self._label.set_text(f"{_ICONS['processing']} {self._dots_base}{dots}")
        return True

    def _reset_to_idle(self) -> bool:
        self._apply_state("idle", "Ready")
        return False  # one-shot

    def _cancel_animations(self):
        for attr in ("_pulse_id", "_dots_id", "_reset_id"):
            src = getattr(self, attr)
            if src:
                GLib.source_remove(src)
                setattr(self, attr, 0)

    # ── Events ────────────────────────────────────────────────────────────────

    def _on_click(self, _widget, event):
        """Right-click opens context menu."""
        if event.button != 3:
            return

        menu = Gtk.Menu()

        title = Gtk.MenuItem(label="WhisperType")
        title.set_sensitive(False)
        menu.append(title)

        menu.append(Gtk.SeparatorMenuItem())

        quit_item = Gtk.MenuItem(label="Quit")
        quit_item.connect("activate", lambda _: self._quit())
        menu.append(quit_item)

        menu.show_all()
        menu.popup_at_pointer(event)

    def _quit(self):
        self._cancel_animations()
        if self._on_quit:
            self._on_quit()
        self._shutdown()

    def _shutdown(self):
        self._cancel_animations()
        if self._window:
            self._window.destroy()
        return False