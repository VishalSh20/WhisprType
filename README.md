# 🎙 WhisperType

A lightweight Linux push-to-talk transcription tool. Hold a hotkey → speak → release → your words appear (AI-formatted) in whatever input is focused.

Whisper runs locally (no audio leaves your machine). GPT-4o-mini polishes the text. A floating pill widget shows you the current state at a glance.

---

## Tech stack

| Layer | Library / Tool | Role |
|---|---|---|
| Speech-to-text | [OpenAI Whisper](https://github.com/openai/whisper) (local) | Offline transcription — tiny through large models |
| Text formatting | [OpenAI GPT-4o-mini](https://platform.openai.com/docs/models) | Grammar, punctuation, and capitalisation cleanup |
| Audio capture | [sounddevice](https://python-sounddevice.readthedocs.io/) + PortAudio | Real-time microphone input |
| Audio I/O | [SciPy](https://scipy.org/) / [NumPy](https://numpy.org/) | WAV encoding and array handling |
| Global hotkeys | [evdev](https://python-evdev.readthedocs.io/) | Kernel-level key capture (no root, needs `input` group) |
| Overlay widget | GTK 3 + [gtk-layer-shell](https://github.com/wmww/gtk-layer-shell) via [PyGObject](https://pygobject.readthedocs.io/) + [PyCairo](https://pycairo.readthedocs.io/) | Floating pill on the Wayland overlay layer |
| Clipboard / paste | `wl-copy` + `wtype` (Wayland) or `xclip` + `xdotool` (X11) | Copy-paste into the focused window |
| Notifications | `notify-send` (libnotify) | Desktop bubbles at each stage |
| Config | [python-dotenv](https://github.com/theskumar/python-dotenv) | `.env` file loading |
| Package manager | [uv](https://docs.astral.sh/uv/) | Fast Python dependency management |
| Runtime | Python ≥ 3.10 | |

---

## Floating pill widget

WhisperType includes a small floating overlay pill (powered by GTK 3 + gtk-layer-shell) anchored to the bottom-right corner of your screen. It sits on the Wayland overlay layer so it's always visible without interfering with your windows.

| State | Appearance | Meaning |
|---|---|---|
| 🎤 Idle | Dark semi-transparent | Waiting for hotkey |
| ● Recording | Pulsing red (breathing glow) | Capturing audio |
| ⏳ Processing | Amber with cycling dots | Transcribing / formatting |
| ✓ Done | Green flash | Text pasted successfully |
| ✗ Error | Dim red | Something went wrong |

The pill resets to idle automatically after 2 seconds. Right-click it to quit the app.

---

## How it works

```
Hold hotkey
     │
     ▼
  Audio capture  (sounddevice / PortAudio)
     │
  Release key
     │
     ▼
  Whisper base   →  raw transcript         🔔 "Transcribing…"
     │
     ▼
  GPT-4o-mini    →  polished text
     │
     ▼
  wl-copy        →  clipboard
     │
     ▼
  wtype          →  Ctrl+V into focused window   🔔 "Pasted ✅"
```

---

## Quick start

```bash
# 1. Run setup (installs uv, system deps, optional systemd service)
bash setup.sh

# 2. Add your key
echo 'OPENAI_API_KEY=sk-...' >> .env

# 3. Launch
uv run python main.py
```

---

## CLI options

```
uv run python main.py [OPTIONS]

Options:
  --hotkey COMBO   Key combo to hold for recording (default: ctrl+`)
  --model  MODEL   Whisper model: tiny|base|small|medium|large (default: base)
  --no-notify      Disable desktop notifications
```

### Hotkey examples

```bash
uv run python main.py --hotkey "ctrl+\`"         # default
uv run python main.py --hotkey "alt+space"
uv run python main.py --hotkey "ctrl+shift+r"
uv run python main.py --hotkey "super+r"
uv run python main.py --hotkey "ctrl+alt+f9"
```

Set a permanent default in `.env`:
```
WHISPER_HOTKEY=alt+space
```

### Modifier names

| What you type | Key |
|---|---|
| `ctrl` | Left Ctrl |
| `alt` | Left Alt |
| `shift` | Left Shift |
| `super` / `win` / `cmd` | Super / Windows key |

### Special key names

`space`, `tab`, `enter`, `esc`, `f1`–`f20`, or any single character (`r`, `` ` ``, `1`, …)

---

## Notifications

`notify-send` (libnotify) sends a desktop bubble at each stage:

| Event | Message |
|---|---|
| App ready | *"WhisperType ready — Hold [ctrl+`] to record."* |
| Key held | *"⏺ Recording — Speak now…"* |
| Key released | *"⏳ Transcribing… Xs of audio"* |
| Done | *"✅ Pasted — [preview of text]"* |
| Too short / empty | *"Skipped"* |

Disable with `--no-notify`.

Install libnotify if missing:
```bash
sudo pacman -S libnotify
```

---

## Configuration (`.env`)

| Variable | Default | Description |
|---|---|---|
| `OPENAI_API_KEY` | *(required)* | Your OpenAI key |
| `WHISPER_MODEL` | `base` | Model size |
| `WHISPER_HOTKEY` | `ctrl+\`` | Default hotkey (overridden by `--hotkey`) |
| `FORMAT_PROMPT` | built-in | Custom GPT system prompt |

---

## Whisper model sizes

| Model | VRAM / RAM | Speed | Notes |
|---|---|---|---|
| `tiny` | ~390 MB | fastest | great for quick notes |
| `base` | ~740 MB | fast | **recommended default** |
| `small` | ~2.3 GB | moderate | noticeably better accuracy |
| `medium` | ~5 GB | slow | near-human accuracy |

Switch at runtime: `uv run python main.py --model small`

---

## uv cheat sheet

```bash
uv sync                    # install / update dependencies
uv add some-package        # add a new dependency
uv run python main.py      # run in the managed venv
```

---

## Running as a background daemon

```bash
# Installed by setup.sh (if you opted in)
systemctl --user start   whisper-type
systemctl --user stop    whisper-type
systemctl --user restart whisper-type
systemctl --user status  whisper-type

# Live logs
journalctl --user -u whisper-type -f
```

---

## Wayland notes

- The app uses `evdev` for global hotkeys — your user must be in the `input` group:
  ```bash
  sudo usermod -aG input $USER   # then log out and back in
  ```
- Paste uses `wtype`: `sudo pacman -S wtype`
- Clipboard uses `wl-copy` from `wl-clipboard`: `sudo pacman -S wl-clipboard`
