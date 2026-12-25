#!/bin/sh
# Put the files every package shares below a folder: install-files.sh DESTDIR
# Used by build-deb.sh and arch/PKGBUILD. Needs python3 with Pillow (for the icon sizes).
set -e
umask 022
here=$(dirname "$(readlink -f "$0")")
root=$(dirname "$here")
dest=${1:?give a destination folder}

f() { install -D -m "${3:-644}" "$1" "$dest/$2"; }

for src in "$root"/streamdock/*.py "$root"/streamdock/gui.html "$root"/streamdock/logo.png; do
    f "$src" "usr/lib/streamdock/streamdock/$(basename "$src")"
done
f "$here/streamdockctl" usr/bin/streamdockctl 755
f "$root/udev/60-streamdock.rules" usr/lib/udev/rules.d/60-streamdock.rules
f "$here/streamdock.service" usr/lib/systemd/user/streamdock.service
f "$here/streamdock-editor.desktop" usr/share/applications/streamdock-editor.desktop
f "$root/config.example.toml" usr/share/streamdock/config.example.toml
f "$root/README.md" usr/share/doc/streamdock/README.md
f "$root/docs/PROTOCOL.md" usr/share/doc/streamdock/PROTOCOL.md

for size in 32 48 64 128 256 512; do
    icon="$dest/usr/share/icons/hicolor/${size}x${size}/apps/streamdock.png"
    install -d -m 755 "$(dirname "$icon")"
    python3 - "$root/assets/streamdock.png" "$icon" "$size" <<'PY'
import sys
from PIL import Image
src, dst, size = sys.argv[1], sys.argv[2], int(sys.argv[3])
Image.open(src).convert("RGBA").convert("RGBa").resize((size, size), Image.LANCZOS).convert("RGBA").save(dst, optimize=True)
PY
    chmod 644 "$icon"
done
