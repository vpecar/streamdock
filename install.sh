#!/bin/sh
# Run Stream Dock straight from this checkout (for development; most people want the .deb).
# Installs the udev rule (needs sudo), a starter config and the user service.
# Safe to run again after updating the code.
set -e
dir=$(dirname "$(readlink -f "$0")")
cfg="${XDG_CONFIG_HOME:-$HOME/.config}"
py=$(command -v python3) || { echo "python3 not found"; exit 1; }

case "$dir" in
    *[!A-Za-z0-9/._+\ -]*) echo "Please move the repository to a path without special characters: $dir"; exit 1 ;;
esac
"$py" -c 'import sys; sys.exit(sys.version_info < (3, 11))' || {
    echo "Python 3.11 or newer is required ($py is older)"; exit 1; }
"$py" -c 'import PIL' 2>/dev/null || {
    echo "Pillow is missing for $py: install it with  sudo apt install python3-pil"; exit 1; }
command -v systemctl >/dev/null || { echo "systemd is required for the service"; exit 1; }

rule=/etc/udev/rules.d/60-streamdock.rules
if ! cmp -s "$dir/udev/60-streamdock.rules" "$rule"; then
    echo "Installing udev rule (sudo)..."
    sudo cp "$dir/udev/60-streamdock.rules" "$rule"
    sudo udevadm control --reload
    sudo udevadm trigger --subsystem-match=hidraw --action=add
fi

mkdir -p "$cfg/streamdock" "$cfg/systemd/user"
if [ ! -f "$cfg/streamdock/config.toml" ]; then
    (umask 077; cp "$dir/config.example.toml" "$cfg/streamdock/config.toml")
fi
cat > "$cfg/systemd/user/streamdock.service" <<UNIT
[Unit]
Description=Mirabox Stream Dock daemon

[Service]
Environment="STREAMDOCK_PYTHON=$py"
ExecStart="$dir/bin/streamdockctl" run
Restart=on-failure
RestartSec=3

[Install]
WantedBy=default.target
UNIT
mkdir -p "$HOME/.local/share/applications"
cat > "$HOME/.local/share/applications/streamdock-editor.desktop" <<ENTRY
[Desktop Entry]
Type=Application
Name=Stream Dock
Comment=Set up the keys of the Mirabox Stream Dock
Exec="$dir/bin/streamdockctl" gui --exit-when-closed
Icon=$dir/assets/streamdock.png
Terminal=false
Categories=Settings;HardwareSettings;
ENTRY
systemctl --user daemon-reload
systemctl --user enable streamdock.service
systemctl --user restart streamdock.service

echo "Done. Open 'Stream Dock' from the applications menu, or run:  $dir/bin/streamdockctl gui"
