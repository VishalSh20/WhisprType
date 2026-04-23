#!/usr/bin/env python3
"""
WhisperType – voice-to-text with AI formatting, auto-paste on Linux.

Usage:
  uv run main.py                          # default hotkey: ctrl+`
  uv run main.py --hotkey "alt+space"
  uv run main.py --hotkey "ctrl+shift+r" --no-notify
  uv run main.py --model small

Setup (one-time):
  sudo usermod -aG input $USER   # then log out and back in
"""

import argparse
import asyncio
import os
import sys
import time
import threading
import tempfile
import subprocess
import signal
import logging
from pathlib import Path

import numpy as np
import sounddevice as sd
import scipy.io.wavfile as wav
import whisper
import evdev
from evdev import ecodes
from openai import OpenAI
from dotenv import load_dotenv

from widget import TrayWidget

# ── Config ────────────────────────────────────────────────────────────────────

load_dotenv(Path(__file__).parent / ".env")

OPENAI_API_KEY  = os.getenv("OPENAI_API_KEY", "")
WHISPER_MODEL   = os.getenv("WHISPER_MODEL", "base")
SAMPLE_RATE     = 16_000
CHANNELS        = 1
MIN_RECORD_SECS = 0.5
FORMAT_PROMPT   = os.getenv(
    "FORMAT_PROMPT",
    "You are a transcription editor. Fix grammar, punctuation, and capitalisation "
    "of the following speech transcript. Keep the meaning identical. "
    "Return ONLY the corrected text, no commentary.",
)

# ── Logging ───────────────────────────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-7s %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("whisper_type")

# ── Hotkey parser (evdev key codes) ──────────────────────────────────────────
#
# Each part of a combo maps to a frozenset of acceptable evdev key codes,
# so "ctrl" matches either LEFT or RIGHT ctrl, etc.

_EVDEV_MOD_MAP: dict[str, frozenset[int]] = {
    "ctrl":    frozenset({ecodes.KEY_LEFTCTRL,  ecodes.KEY_RIGHTCTRL}),
    "ctrl_l":  frozenset({ecodes.KEY_LEFTCTRL}),
    "ctrl_r":  frozenset({ecodes.KEY_RIGHTCTRL}),
    "alt":     frozenset({ecodes.KEY_LEFTALT,   ecodes.KEY_RIGHTALT}),
    "alt_l":   frozenset({ecodes.KEY_LEFTALT}),
    "alt_r":   frozenset({ecodes.KEY_RIGHTALT}),
    "shift":   frozenset({ecodes.KEY_LEFTSHIFT, ecodes.KEY_RIGHTSHIFT}),
    "shift_l": frozenset({ecodes.KEY_LEFTSHIFT}),
    "shift_r": frozenset({ecodes.KEY_RIGHTSHIFT}),
    "super":   frozenset({ecodes.KEY_LEFTMETA,  ecodes.KEY_RIGHTMETA}),
    "cmd":     frozenset({ecodes.KEY_LEFTMETA,  ecodes.KEY_RIGHTMETA}),
    "win":     frozenset({ecodes.KEY_LEFTMETA,  ecodes.KEY_RIGHTMETA}),
    "space":   frozenset({ecodes.KEY_SPACE}),
    "tab":     frozenset({ecodes.KEY_TAB}),
    "enter":   frozenset({ecodes.KEY_ENTER}),
    "esc":     frozenset({ecodes.KEY_ESC}),
    **{f"f{n}": frozenset({getattr(ecodes, f"KEY_F{n}")}) for n in range(1, 21)},
}

# Special characters that don't follow the KEY_<CHAR> naming scheme
_CHAR_OVERRIDES: dict[str, int] = {
    "`":  ecodes.KEY_GRAVE,
    "-":  ecodes.KEY_MINUS,
    "=":  ecodes.KEY_EQUAL,
    "[":  ecodes.KEY_LEFTBRACE,
    "]":  ecodes.KEY_RIGHTBRACE,
    "\\": ecodes.KEY_BACKSLASH,
    ";":  ecodes.KEY_SEMICOLON,
    "'":  ecodes.KEY_APOSTROPHE,
    ",":  ecodes.KEY_COMMA,
    ".":  ecodes.KEY_DOT,
    "/":  ecodes.KEY_SLASH,
}


def parse_hotkey(combo_str: str) -> list[frozenset[int]]:
    """
    Convert a human-readable combo string into a list of frozensets of
    evdev key codes.  Each frozenset holds the acceptable alternatives
    for that "slot" (e.g. left-ctrl OR right-ctrl).

    Examples
    --------
    "ctrl+`"        -> [{KEY_LEFTCTRL, KEY_RIGHTCTRL}, {KEY_GRAVE}]
    "alt+space"     -> [{KEY_LEFTALT,  KEY_RIGHTALT},  {KEY_SPACE}]
    "ctrl+shift+r"  -> [{KEY_LEFTCTRL, KEY_RIGHTCTRL},
                        {KEY_LEFTSHIFT, KEY_RIGHTSHIFT}, {KEY_R}]
    """
    result: list[frozenset[int]] = []
    for part in combo_str.lower().split("+"):
        part = part.strip()
        if not part:
            continue
        if part in _EVDEV_MOD_MAP:
            result.append(_EVDEV_MOD_MAP[part])
        elif len(part) == 1 and part in _CHAR_OVERRIDES:
            result.append(frozenset({_CHAR_OVERRIDES[part]}))
        elif len(part) == 1:
            key_name = f"KEY_{part.upper()}"
            code = getattr(ecodes, key_name, None)
            if code is None:
                raise SystemExit(
                    f"[WhisperType] Unknown key '{part}'. "
                    f"Check evdev ecodes for the correct name."
                )
            result.append(frozenset({code}))
        else:
            # Try KEY_<PART> for things like "grave", "minus", etc.
            key_name = f"KEY_{part.upper()}"
            code = getattr(ecodes, key_name, None)
            if code is None:
                raise SystemExit(
                    f"[WhisperType] Unknown key '{part}' in --hotkey.\n"
                    f"  Modifiers : ctrl, alt, shift, super/win/cmd\n"
                    f"  Special   : space, tab, enter, esc, f1-f20\n"
                    f"  Regular   : any single character or evdev suffix (grave, minus…)"
                )
            result.append(frozenset({code}))
    if not result:
        raise SystemExit("[WhisperType] --hotkey cannot be empty.")
    return result


# Reverse lookup: evdev key code → a short display name
def _code_to_name(code: int) -> str:
    """Return a short human-readable name for an evdev key code."""
    for name, val in vars(ecodes).items():
        if name.startswith("KEY_") and val == code:
            label = name[4:].lower()
            # Tidy up common modifiers
            label = label.replace("leftctrl",  "ctrl").replace("rightctrl",  "ctrl")
            label = label.replace("leftalt",   "alt" ).replace("rightalt",   "alt" )
            label = label.replace("leftshift", "shift").replace("rightshift", "shift")
            label = label.replace("leftmeta",  "super").replace("rightmeta",  "super")
            return label
    return str(code)


def hotkey_repr(combo: list[frozenset[int]]) -> str:
    """Pretty-print a key combo, e.g. 'ctrl + `'."""
    parts = [_code_to_name(min(slot)) for slot in combo]
    return " + ".join(parts)


# ── Desktop notifications ─────────────────────────────────────────────────────

def notify(title: str, body: str = "", urgency: str = "normal", enabled: bool = True):
    if not enabled:
        return
    try:
        subprocess.Popen(
            [
                "notify-send",
                "--app-name=WhisperType",
                f"--urgency={urgency}",
                "--icon=audio-input-microphone",
                "--expire-time=2500",
                title,
                body,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except FileNotFoundError:
        pass


# ── Display-server detection ──────────────────────────────────────────────────

def detect_display_server() -> str:
    if os.environ.get("WAYLAND_DISPLAY"):
        return "wayland"
    if "wayland" in os.environ.get("XDG_SESSION_TYPE", "").lower():
        return "wayland"
    return "x11"


# ── Clipboard + paste helpers ─────────────────────────────────────────────────

def copy_to_clipboard(text: str, display: str) -> bool:
    try:
        if display == "wayland":
            proc = subprocess.Popen(["wl-copy"], stdin=subprocess.PIPE)
        else:
            proc = subprocess.Popen(
                ["xclip", "-selection", "clipboard"], stdin=subprocess.PIPE
            )
        proc.communicate(text.encode())
        return proc.returncode == 0
    except FileNotFoundError as exc:
        log.error("Clipboard tool not found (%s). Install xclip or wl-clipboard.", exc)
        return False


def simulate_paste(display: str) -> bool:
    time.sleep(0.15)
    try:
        if display == "wayland":
            subprocess.run(
                ["wtype", "-M", "ctrl", "-k", "v", "-m", "ctrl"], check=True
            )
        else:
            subprocess.run(
                ["xdotool", "key", "--clearmodifiers", "ctrl+v"], check=True
            )
        return True
    except (FileNotFoundError, subprocess.CalledProcessError) as exc:
        log.error("Paste tool failed (%s). Install xdotool or wtype.", exc)
        return False


def paste_text(text: str, display: str):
    if not copy_to_clipboard(text, display):
        log.warning("Clipboard write failed — printing to stdout instead.")
        print(text)
        return
    if not simulate_paste(display):
        log.warning("Paste failed — text is in clipboard, paste manually with Ctrl+V.")


# ── OpenAI formatting ─────────────────────────────────────────────────────────

def format_with_openai(raw: str) -> str:
    if not OPENAI_API_KEY:
        return raw
    try:
        client = OpenAI(api_key=OPENAI_API_KEY)
        resp = client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[
                {"role": "system", "content": FORMAT_PROMPT},
                {"role": "user",   "content": raw},
            ],
            max_tokens=1024,
            temperature=0.2,
        )
        return resp.choices[0].message.content.strip()
    except Exception as exc:
        log.error("OpenAI error: %s — using raw transcript.", exc)
        return raw


# ── Whisper transcription ─────────────────────────────────────────────────────

def transcribe(audio_np: np.ndarray, model: whisper.Whisper) -> str:
    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as f:
        tmp = f.name
        wav.write(tmp, SAMPLE_RATE, audio_np.astype(np.float32))
    try:
        result = model.transcribe(tmp, fp16=False)
        return result["text"].strip()
    finally:
        os.unlink(tmp)


# ── Recorder ──────────────────────────────────────────────────────────────────

class Recorder:
    def __init__(
        self,
        whisper_model: whisper.Whisper,
        display: str,
        notify_enabled: bool,
        widget: TrayWidget | None = None,
    ):
        self._model          = whisper_model
        self._display        = display
        self._notify_enabled = notify_enabled
        self._widget         = widget
        self._lock           = threading.Lock()
        self._recording      = False
        self._chunks: list[np.ndarray] = []
        self._start_ts       = 0.0
        self._stream: sd.InputStream | None = None

    def _audio_cb(self, indata, frames, time_info, status):
        if status:
            log.debug("sounddevice: %s", status)
        with self._lock:
            if self._recording:
                self._chunks.append(indata.copy())

    def _set_state(self, state: str, tip: str = ""):
        if self._widget:
            self._widget.set_state(state, tip)

    def start(self):
        with self._lock:
            if self._recording:
                return
            self._recording = True
            self._chunks    = []
            self._start_ts  = time.monotonic()
        log.info("⏺  Recording …")
        self._set_state("recording", "Speak now…")
        notify(
            "⏺  Recording",
            "Speak now — release hotkey to stop.",
            urgency="low",
            enabled=self._notify_enabled,
        )

    def stop_and_process(self):
        with self._lock:
            if not self._recording:
                return
            self._recording = False
            duration        = time.monotonic() - self._start_ts
            chunks          = list(self._chunks)

        if duration < MIN_RECORD_SECS or not chunks:
            log.info("Recording too short (%.2fs) — skipped.", duration)
            self._set_state("error", "Too short — skipped")
            notify("Skipped", "Recording was too short.", urgency="low",
                   enabled=self._notify_enabled)
            return

        log.info("⏹  Stopped (%.1fs). Transcribing …", duration)
        self._set_state("processing", f"Transcribing {duration:.1f}s…")
        notify(
            "⏳  Transcribing…",
            f"{duration:.1f}s of audio captured",
            urgency="low",
            enabled=self._notify_enabled,
        )

        audio_np = np.concatenate(chunks, axis=0).flatten()
        raw      = transcribe(audio_np, self._model)

        if not raw:
            log.warning("Transcription returned empty string.")
            self._set_state("error", "Nothing detected")
            notify("Nothing detected", "No speech found.", enabled=self._notify_enabled)
            return

        log.info("📝 Raw     : %s", raw)
        formatted = format_with_openai(raw)
        log.info("✨ Formatted: %s", formatted)

        paste_text(formatted, self._display)

        preview = formatted if len(formatted) <= 72 else formatted[:69] + "…"
        self._set_state("done", preview)
        notify("✅  Pasted", preview, enabled=self._notify_enabled)

    def open_stream(self):
        self._stream = sd.InputStream(
            samplerate=SAMPLE_RATE,
            channels=CHANNELS,
            dtype="float32",
            callback=self._audio_cb,
        )
        self._stream.start()

    def close_stream(self):
        if self._stream:
            self._stream.stop()
            self._stream.close()


# ── Hotkey listener (evdev, no root needed) ───────────────────────────────────

def _find_keyboards() -> list[evdev.InputDevice]:
    """
    Return all input devices that expose EV_KEY events and look like keyboards
    (they have letter keys).  Skips power buttons, media remotes, etc.
    """
    keyboards = []
    for path in evdev.list_devices():
        try:
            dev = evdev.InputDevice(path)
            caps = dev.capabilities()
            key_caps: list[int] = caps.get(ecodes.EV_KEY, [])
            # Must have at least the letter 'a' to be a keyboard-like device
            if ecodes.KEY_A in key_caps:
                keyboards.append(dev)
        except Exception:
            pass
    return keyboards


class HotkeyListener:
    """
    Listen for a key combo using evdev (reads /dev/input/event* directly).
    No root required — user must be in the `input` group.

    combo is a list[frozenset[int]] as returned by parse_hotkey().
    Each frozenset holds acceptable key codes for that slot (left OR right).
    """

    def __init__(self, recorder: Recorder, combo: list[frozenset[int]]):
        self._recorder = recorder
        self._combo    = combo
        self._held: set[int] = set()
        self._active   = False
        self._lock     = threading.Lock()

    def _combo_active(self) -> bool:
        """True when every slot in the combo has at least one held key."""
        return all(slot & self._held for slot in self._combo)

    def _on_key_event(self, code: int, value: int):
        """value: 1 = press, 0 = release, 2 = repeat."""
        with self._lock:
            if value == 1:
                self._held.add(code)
                if self._combo_active() and not self._active:
                    self._active = True
                    self._recorder.start()
            elif value == 0:
                self._held.discard(code)
                if self._active and not self._combo_active():
                    self._active = False
                    threading.Thread(
                        target=self._recorder.stop_and_process, daemon=True
                    ).start()

    async def _read_device(self, device: evdev.InputDevice):
        try:
            async for event in device.async_read_loop():
                if event.type == ecodes.EV_KEY:
                    self._on_key_event(event.code, event.value)
        except OSError:
            # Device was unplugged or we lost access — ignore
            pass

    def run(self):
        keyboards = _find_keyboards()
        if not keyboards:
            raise SystemExit(
                "[WhisperType] No keyboard devices found.\n"
                "  Make sure you are in the 'input' group:\n"
                "    sudo usermod -aG input $USER\n"
                "  Then log out and back in."
            )
        log.info("Listening on %d keyboard device(s).", len(keyboards))
        for kb in keyboards:
            log.debug("  %s  (%s)", kb.path, kb.name)

        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(
                asyncio.gather(*[self._read_device(kb) for kb in keyboards])
            )
        finally:
            loop.close()


# ── CLI ───────────────────────────────────────────────────────────────────────

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="whisper-type",
        description=(
            "Hold a hotkey → speak → release → transcribed text pastes "
            "into the focused input."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
hotkey examples:
  ctrl+`              (default)
  alt+space
  ctrl+shift+r
  ctrl+alt+f9
  super+r

modifier names : ctrl  alt  shift  super / win / cmd
special names  : space  tab  enter  esc  f1-f20
single chars   : any single key like r, v, `, 1 …

The hotkey can also be set permanently via WHISPER_HOTKEY in .env
        """,
    )
    p.add_argument(
        "--hotkey",
        default=os.getenv("WHISPER_HOTKEY", "ctrl+`"),
        metavar="COMBO",
        help='Key combo to hold for recording (default: "ctrl+`").',
    )
    p.add_argument(
        "--no-notify",
        action="store_true",
        default=False,
        help="Disable desktop notifications.",
    )
    p.add_argument(
        "--model",
        default=WHISPER_MODEL,
        choices=["tiny", "base", "small", "medium", "large"],
        metavar="MODEL",
        help="Whisper model size: tiny | base | small | medium | large (default: %(default)s).",
    )
    return p


# ── Entry point ───────────────────────────────────────────────────────────────

def main():
    args           = build_parser().parse_args()
    combo          = parse_hotkey(args.hotkey)
    combo_str      = hotkey_repr(combo)
    notify_enabled = not args.no_notify
    global WHISPER_MODEL
    WHISPER_MODEL  = args.model

    if not OPENAI_API_KEY:
        log.warning("OPENAI_API_KEY is not set — transcripts won't be formatted.")

    display = detect_display_server()
    log.info("Display server : %s", display)

    log.info("Loading Whisper '%s' model (first run downloads it) …", WHISPER_MODEL)
    model = whisper.load_model(WHISPER_MODEL)
    log.info("Whisper model ready.")

    # ── Tray widget ───────────────────────────────────────────────────────────
    def _quit():
        log.info("Quit requested from tray.")
        recorder.close_stream()
        sys.exit(0)

    widget = TrayWidget(on_quit=_quit)
    widget.start()

    recorder = Recorder(model, display, notify_enabled, widget=widget)
    recorder.open_stream()

    def _shutdown(sig, frame):
        log.info("Shutting down …")
        recorder.close_stream()
        widget.stop()
        sys.exit(0)

    signal.signal(signal.SIGINT,  _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)

    print(f"\n🎙  WhisperType  (model: {WHISPER_MODEL}, display: {display})")
    print(f"    Hold  [{combo_str}]  to record, release to transcribe & paste.")
    print(f"    Notifications : {'on' if notify_enabled else 'off'}")
    print(f"    Tray icon     : on  (right-click → Quit to exit)")
    print(f"    Ctrl+C to quit.\n")

    notify(
        "WhisperType ready",
        f"Hold [{combo_str}] to record.",
        urgency="low",
        enabled=notify_enabled,
    )

    HotkeyListener(recorder, combo).run()


if __name__ == "__main__":
    main()