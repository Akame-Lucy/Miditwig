#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Akame Lucy
# Miditwig installer from a source checkout. Run as your normal user (sudo is asked for only to grant
# keystroke access). Distro packages and the Flatpak don't need this script.
#   ./install.sh              desktop (KDE Plasma, GNOME, …): editor + engine that starts at login
#   ./install.sh --headless   dedicated machine without a screen: engine only, starts at boot
#   ./install.sh --uninstall  remove Miditwig (your mappings in ~/.config/miditwig stay)
set -euo pipefail
SRC="$(cd "$(dirname "$0")" && pwd)"
ID=io.github.akame_lucy.Miditwig
DEST="$HOME/.local/share/miditwig"
CONF="${XDG_CONFIG_HOME:-$HOME/.config}"
UNIT="$CONF/systemd/user/miditwig.service"
AUTOSTART="$CONF/autostart/$ID.engine.desktop"
MODE="${1:-desktop}"
UPDATING="${MIDITWIG_UPDATE:-}"  # set by `miditwig update`: replace the program, keep the user's choices
RT="${XDG_RUNTIME_DIR:-/tmp/miditwig-$(id -u)}"  # the engine's runtime folder, same fallback as engine.RUNTIME
say() { printf '\033[1m▸\033[0m %s\n' "$*"; }

if [ "$(id -u)" = 0 ]; then echo "Run as your normal user, not root." >&2; exit 1; fi

if [ "$MODE" = "--uninstall" ]; then
  systemctl --user disable --now miditwig 2>/dev/null || true
  [ -d "$RT" ] && touch "$RT/miditwig.stop"  # stops a running engine
  rm -rf "$DEST" "$UNIT" "$AUTOSTART" ~/.local/bin/miditwig ~/.local/bin/miditwigd ~/.local/share/man/man1/miditwig.1 \
    ~/.local/share/applications/$ID.desktop ~/.local/share/metainfo/$ID.metainfo.xml \
    ~/.local/share/icons/hicolor/scalable/apps/$ID.svg ~/.local/share/icons/hicolor/symbolic/apps/$ID-symbolic.svg
  systemctl --user daemon-reload 2>/dev/null || true
  say "Miditwig removed. Mappings kept in $CONF/miditwig."
  [ -f /etc/udev/rules.d/60-miditwig.rules ] && say "Optional: sudo rm /etc/udev/rules.d/60-miditwig.rules /etc/modules-load.d/miditwig.conf"
  exit 0
fi

pkg_hint() {
  if command -v dnf >/dev/null; then echo "sudo dnf install $1"
  elif command -v apt >/dev/null; then echo "sudo apt install $1"
  elif command -v pacman >/dev/null; then echo "sudo pacman -S $1"
  elif command -v zypper >/dev/null; then echo "sudo zypper install $1"
  else echo "install $1 with your package manager"; fi
}

command -v python3 >/dev/null || { echo "python3 is missing: $(pkg_hint python3)" >&2; exit 1; }
command -v aseqdump >/dev/null || { echo "aseqdump is missing: $(pkg_hint alsa-utils)" >&2; exit 1; }

say "Installing to $DEST"
mkdir -p "$DEST" ~/.local/bin
rm -rf "$DEST/miditwig.new"
cp -r "$SRC/miditwig" "$DEST/miditwig.new"  # copy first, swap after: a failed copy leaves the old version working
find "$DEST/miditwig.new" -name __pycache__ -prune -exec rm -rf {} +
rm -rf "$DEST/miditwig" && mv "$DEST/miditwig.new" "$DEST/miditwig"
install -Dm644 "$SRC/data/miditwig.1" ~/.local/share/man/man1/miditwig.1

cat > ~/.local/bin/miditwigd <<EOF
#!/bin/sh
exec python3 "$DEST/miditwig/engine.py" "\$@"
EOF
chmod +x ~/.local/bin/miditwigd

PY=python3  # headless boxes get the miditwig command too, for update/status/start/stop over ssh
if [ "$MODE" != "--headless" ]; then
  if ! python3 -c "import PySide6.QtWidgets" 2>/dev/null; then
    if [ -x "$DEST/venv/bin/python" ] && "$DEST/venv/bin/python" -c "import PySide6.QtWidgets" 2>/dev/null; then
      PY="$DEST/venv/bin/python"
    else
      rm -rf "$DEST/venv"
      say "The editor needs PySide6 (Qt 6). Best: $(pkg_hint 'python3-pyside6   (Arch: pyside6)')"
      read -rp "Or install PySide6 into a private venv now (~120 MB download)? [y/N] " a || a=n
      if [ "${a,,}" = y ]; then
        if python3 -m venv "$DEST/venv" && "$DEST/venv/bin/pip" install -q PySide6-Essentials; then
          PY="$DEST/venv/bin/python"
        else
          rm -rf "$DEST/venv"
          echo "venv install failed ($(pkg_hint python3-venv)); the engine still works, the editor needs PySide6." >&2
        fi
      fi
    fi
  fi
  install -Dm644 "$SRC/miditwig/assets/miditwig.svg" ~/.local/share/icons/hicolor/scalable/apps/$ID.svg
  install -Dm644 "$SRC/miditwig/assets/miditwig-symbolic.svg" ~/.local/share/icons/hicolor/symbolic/apps/$ID-symbolic.svg
  install -Dm644 "$SRC/data/$ID.metainfo.xml" ~/.local/share/metainfo/$ID.metainfo.xml
  mkdir -p ~/.local/share/applications
  sed "s|^Exec=miditwig|Exec=$HOME/.local/bin/miditwig|" "$SRC/data/$ID.desktop" > ~/.local/share/applications/$ID.desktop
  command -v update-desktop-database >/dev/null && update-desktop-database -q ~/.local/share/applications || true
  # the engine starts with the desktop session (KDE, GNOME and others honour XDG autostart);
  # an update keeps the user's choice from Setup → Start at login
  if [ -z "$UPDATING" ]; then
    mkdir -p "$(dirname "$AUTOSTART")"
    printf '[Desktop Entry]\nType=Application\nName=Miditwig engine\nNoDisplay=true\nIcon=%s\nExec="%s"\n' \
      "$ID" "$HOME/.local/bin/miditwigd" > "$AUTOSTART"
  fi
fi

cat > ~/.local/bin/miditwig <<EOF
#!/bin/sh
# not "python -m miditwig": that would import a miditwig/ folder from the current directory first
exec "$PY" -c 'import sys; sys.path = [sys.argv.pop(1)] + [p for p in sys.path if p]; from miditwig.cli import main; sys.exit(main())' "$DEST" "\$@"
EOF
chmod +x ~/.local/bin/miditwig

if [ "$MODE" = "--headless" ]; then
  mkdir -p "$(dirname "$UNIT")" "$CONF/miditwig"  # the README's scp step copies config.json there
  sed "s|^ExecStart=.*|ExecStart=$HOME/.local/bin/miditwigd|" "$SRC/data/miditwig.service" > "$UNIT"
  systemctl --user daemon-reload
  [ -n "$UPDATING" ] || systemctl --user enable miditwig >/dev/null 2>&1
fi

# Keystrokes need write access to /dev/uinput. A headless box has no logged-in seat, so the
# seat-based "uaccess" grant never applies there: it gets a dedicated group, linger and audio access.
if [ -z "$UPDATING" ] && { [ "$MODE" = "--headless" ] || [ ! -w /dev/uinput ]; }; then
  say "Granting device access (needs sudo once):"
  RULE=$(grep -v '^#' "$SRC/data/60-miditwig.rules")
  if [ "$MODE" = "--headless" ]; then
    sudo groupadd -f miditwig
    sudo usermod -aG miditwig,audio "$USER"
    RULE="$RULE, GROUP=\"miditwig\", MODE=\"0660\""
    sudo loginctl enable-linger "$USER"
    say "Added $USER to groups miditwig + audio; reboot once for that to apply."
  fi
  echo "$RULE" | sudo tee /etc/udev/rules.d/60-miditwig.rules >/dev/null
  sudo install -Dm644 "$SRC/data/miditwig-modules.conf" /etc/modules-load.d/miditwig.conf
  sudo modprobe uinput
  sudo udevadm control --reload
  sudo udevadm trigger --subsystem-match=misc --sysname-match=uinput
fi

# (re)start the engine: ask the old one to stop and wait until it lets go of its lock
RUNNING=
if [ -d "$RT" ]; then
  flock -s -n "$RT/miditwig.lock" true || RUNNING=1  # shared: a probe by the editor or Amaterasu is no engine
  touch "$RT/miditwig.stop"
  flock -w 5 "$RT/miditwig.lock" true || true
  rm -f "$RT/miditwig.stop"
fi
if [ -z "$UPDATING" ] || [ -n "$RUNNING" ]; then  # an update leaves a stopped engine stopped
  if [ "$MODE" = "--headless" ]; then
    systemctl --user restart miditwig
  else
    (setsid "$HOME/.local/bin/miditwigd" >/dev/null 2>&1 &)
  fi
fi
sleep 1
"$HOME/.local/bin/miditwigd" --check || true
[ "$MODE" != "--headless" ] && say "Done. Open Miditwig from your app menu, or run: miditwig"
say "Commands: miditwig help"
exit 0
