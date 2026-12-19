#!/usr/bin/env bash
# Install SPIDEY for the current user. No root needed except for the apt line it prints.
# Safe to re-run: it updates links and files in place and never touches your config or history.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BIN_DIR="$HOME/.local/bin"
APP_DIR="$HOME/.local/share/applications"
ICON_DIR="$HOME/.local/share/icons/hicolor/scalable/apps"
EXT_DIR="$HOME/.local/share/gnome-shell/extensions/spidey@local"
CFG_DIR="$HOME/.config/ubuntu-sky"

say() { printf '\033[1m==> %s\033[0m\n' "$*"; }

say "Checking system packages"
missing=()
for pkg in python3-venv python3-gi gir1.2-gstreamer-1.0 gir1.2-gst-plugins-base-1.0 \
           gstreamer1.0-pipewire pipewire-pulse x11-utils xclip; do
    dpkg -s "$pkg" >/dev/null 2>&1 || missing+=("$pkg")
done
if ((${#missing[@]})); then
    echo "Missing packages: ${missing[*]}"
    echo "Install them with:  sudo apt install ${missing[*]}"
    echo "then run this script again."
    exit 1
fi

say "Creating the Python environment in $ROOT/.venv"
if [[ ! -x "$ROOT/.venv/bin/python" ]]; then
    python3 -m venv --system-site-packages "$ROOT/.venv"
fi
if [[ "${SPIDEY_SKIP_PIP:-0}" != "1" ]]; then
    "$ROOT/.venv/bin/pip" install --upgrade pip >/dev/null
    "$ROOT/.venv/bin/pip" install -r "$ROOT/requirements.txt"
fi

say "Installing the 'spidey' command"
mkdir -p "$BIN_DIR" "$CFG_DIR"
chmod +x "$ROOT/run.sh" "$ROOT/bin/spidey" "$ROOT/bin/spidey-browser-host"
ln -sfn "$ROOT/bin/spidey" "$BIN_DIR/spidey"
printf '%s\n' "$ROOT" > "$CFG_DIR/project_dir"
case ":$PATH:" in
    *":$BIN_DIR:"*) ;;
    *) echo "Note: $BIN_DIR is not on your PATH. Log out and back in, or add it to ~/.profile." ;;
esac

say "Adding SPIDEY to the applications menu"
mkdir -p "$APP_DIR" "$ICON_DIR"
cp "$ROOT/assets/spidey-icon.svg" "$ICON_DIR/spidey.svg"
python3 - "$ROOT/assets/spidey.desktop" "$APP_DIR/spidey.desktop" "$ROOT/run.sh" <<'PY'
import sys
src, dst, run_sh = sys.argv[1:4]
text = open(src, encoding="utf-8").read().replace("@RUN_SH@", run_sh.replace('"', '\\"'))
open(dst, "w", encoding="utf-8").write(text)
PY
command -v update-desktop-database >/dev/null && update-desktop-database "$APP_DIR" >/dev/null 2>&1 || true

say "Installing the GNOME top-bar extension"
mkdir -p "$EXT_DIR"
cp -r "$ROOT/gnome_extension/spidey@local/." "$EXT_DIR/"
if command -v gnome-extensions >/dev/null; then
    gnome-extensions enable spidey@local 2>/dev/null \
        || echo "Log out and back in, then run: gnome-extensions enable spidey@local"
fi

cat <<EOF

Done.
  1. Start SPIDEY:            spidey voice     (or from the applications menu)
  2. Add your Gemini API key: Settings -> Intelligence (stored in GNOME Keyring)
  3. Recommended session:     "Ubuntu on Xorg" (gear icon on the login screen).
                              Wayland works with limited input.
  Optional Chrome tab bridge: see chrome_extension/README.md, then run
     $ROOT/.venv/bin/python -m ubuntu_sky.browser_host --install <extension-id>
EOF
