#!/usr/bin/env bash
# WhisperType – Arch Linux (Wayland) setup script
# Run once:  bash setup.sh

set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$DIR"

# ── Colour helpers ─────────────────────────────────────────────────────────────
RED='\033[0;31m'; YELLOW='\033[1;33m'; GREEN='\033[0;32m'
CYAN='\033[0;36m'; BOLD='\033[1m'; RESET='\033[0m'
info()    { echo -e "${CYAN}▶ $*${RESET}"; }
success() { echo -e "${GREEN}  ✅ $*${RESET}"; }
warn()    { echo -e "${YELLOW}  ⚠  $*${RESET}"; }
die()     { echo -e "${RED}  ✗  $*${RESET}" >&2; exit 1; }

echo ""
echo -e "${BOLD}=== WhisperType Setup (Arch / Wayland) ===${RESET}"
echo ""

# ── Sanity checks ─────────────────────────────────────────────────────────────
command -v pacman &>/dev/null || die "pacman not found — this script is for Arch Linux only."

if [[ -z "${WAYLAND_DISPLAY:-}" ]] && [[ "${XDG_SESSION_TYPE:-}" != "wayland" ]]; then
    warn "Wayland session not detected. This script targets Wayland compositors."
    read -rp "Continue anyway? [y/N] " ans
    [[ "${ans,,}" == "y" ]] || exit 0
fi

# ── 1. uv ─────────────────────────────────────────────────────────────────────
if ! command -v uv &>/dev/null; then
    info "Installing uv …"
    curl -LsSf https://astral.sh/uv/install.sh | sh
    export PATH="$HOME/.cargo/bin:$HOME/.local/bin:$PATH"
fi
success "uv $(uv --version)"

# ── 2. System packages (pacman) ───────────────────────────────────────────────
echo ""
info "Installing system packages via pacman …"
sudo pacman -S --noconfirm --needed \
    portaudio \
    python \
    ffmpeg \
    libnotify \
    gobject-introspection \
    cairo \
    pkgconf \
    gtk3 \
    gtk-layer-shell \
    wl-clipboard \
    wtype \
    libevdev
success "System packages installed."

# ── 3. input group (required for evdev hotkey capture) ────────────────────────
echo ""
if groups "$USER" | grep -qw input; then
    success "User '$USER' is already in the 'input' group."
else
    info "Adding '$USER' to the 'input' group (needed for global hotkeys) …"
    sudo usermod -aG input "$USER"
    warn "You must log out and back in for the group change to take effect."
fi

# ── 4. Python venv + dependencies via uv ──────────────────────────────────────
echo ""
info "Syncing Python dependencies with uv into .venv …"
uv sync
success "Python dependencies installed into .venv/"

# Install PyGObject and pycairo into the venv using the venv's pip,
# so they link against the system GI/cairo libs correctly.
info "Ensuring PyGObject + pycairo are built in the venv …"
uv pip install --quiet PyGObject pycairo
success "PyGObject + pycairo ready in .venv/"

# ── 5. .env file ──────────────────────────────────────────────────────────────
echo ""
if [[ ! -f ".env" ]]; then
    cat > .env <<'ENVEOF'
# WhisperType configuration
OPENAI_API_KEY=
WHISPER_MODEL=base
WHISPER_HOTKEY=ctrl+`
ENVEOF
    warn "Created .env — open it and add your OPENAI_API_KEY."
else
    success ".env already exists."
fi

# ── 6. Optional: systemd user service ─────────────────────────────────────────
SERVICE_DIR="$HOME/.config/systemd/user"
SERVICE_FILE="$SERVICE_DIR/whisper-type.service"

cat > /tmp/whisper-type.service <<EOF
[Unit]
Description=WhisperType voice transcription daemon
After=graphical-session.target

[Service]
Type=simple
WorkingDirectory=${DIR}
ExecStart=$(command -v uv) run --project ${DIR} python ${DIR}/main.py
Restart=on-failure
RestartSec=3
PassEnvironment=DISPLAY WAYLAND_DISPLAY XDG_SESSION_TYPE DBUS_SESSION_BUS_ADDRESS XDG_RUNTIME_DIR
EnvironmentFile=${DIR}/.env

[Install]
WantedBy=default.target
EOF

echo ""
if command -v systemctl &>/dev/null && systemctl --user show-environment &>/dev/null 2>&1; then
    read -rp "Install as a systemd user service (auto-start on login)? [y/N] " ans
    if [[ "${ans,,}" == "y" ]]; then
        mkdir -p "$SERVICE_DIR"
        cp /tmp/whisper-type.service "$SERVICE_FILE"
        systemctl --user daemon-reload
        systemctl --user enable --now whisper-type.service
        success "Service enabled."
        echo "     Status : systemctl --user status whisper-type"
        echo "     Logs   : journalctl --user -u whisper-type -f"
    else
        echo "  Skipped. Run manually with:  uv run python main.py"
    fi
else
    warn "systemd user session not available — skipping service installation."
    echo "  Run manually with:  uv run python main.py"
fi

rm -f /tmp/whisper-type.service

# ── Done ───────────────────────────────────────────────────────────────────────
echo ""
echo -e "${BOLD}=== Setup complete! ===${RESET}"
echo ""
echo "  1. Edit .env and add your OPENAI_API_KEY"
echo "  2. Run:  uv run python main.py"
echo "  3. Hold your hotkey to record, release to transcribe & paste."
echo ""
