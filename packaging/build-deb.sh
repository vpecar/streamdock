#!/bin/sh
# Build dist/streamdock_<version>_all.deb. Needs dpkg-deb and python3 with Pillow.
set -e
umask 022
here=$(dirname "$(readlink -f "$0")")
root=$(dirname "$here")
version=$(sed -n 's/^__version__ = "\(.*\)"/\1/p' "$root/streamdock/__init__.py")
[ -n "$version" ] || { echo "cannot read the version"; exit 1; }
pkg=streamdock
maintainer=${STREAMDOCK_MAINTAINER:-vpecar <vpecar@users.noreply.github.com>}
out="$root/dist"
stage=$(mktemp -d)
trap 'rm -rf "$stage"' EXIT

d() { install -d -m 755 "$stage/$1"; }
f() { install -D -m "${3:-644}" "$1" "$stage/$2"; }

for src in "$root"/streamdock/*.py "$root"/streamdock/gui.html "$root"/streamdock/logo.png; do
    f "$src" "usr/lib/streamdock/streamdock/$(basename "$src")"
done
f "$here/streamdockctl" usr/bin/streamdockctl 755
f "$root/udev/60-streamdock.rules" usr/lib/udev/rules.d/60-streamdock.rules
f "$here/streamdock.service" usr/lib/systemd/user/streamdock.service
f "$here/streamdock-editor.desktop" usr/share/applications/streamdock-editor.desktop
f "$root/config.example.toml" usr/share/streamdock/config.example.toml
f "$root/README.md" "usr/share/doc/$pkg/README.md"
f "$root/docs/PROTOCOL.md" "usr/share/doc/$pkg/PROTOCOL.md"
f "$root/LICENSE" "usr/share/doc/$pkg/copyright"
d "usr/share/doc/$pkg"
printf '%s (%s) unstable; urgency=low\n\n  * Release %s.\n\n -- %s  %s\n' \
    "$pkg" "$version" "$version" "$maintainer" "$(date -R)" | gzip -9n > "$stage/usr/share/doc/$pkg/changelog.gz"
chmod 644 "$stage/usr/share/doc/$pkg/changelog.gz"

for size in 32 48 64 128 256 512; do
    d "usr/share/icons/hicolor/${size}x${size}/apps"
    python3 - "$root/assets/streamdock.png" "$stage/usr/share/icons/hicolor/${size}x${size}/apps/streamdock.png" "$size" <<'PY'
import sys
from PIL import Image
src, dst, size = sys.argv[1], sys.argv[2], int(sys.argv[3])
Image.open(src).convert("RGBA").convert("RGBa").resize((size, size), Image.LANCZOS).convert("RGBA").save(dst, optimize=True)
PY
    chmod 644 "$stage/usr/share/icons/hicolor/${size}x${size}/apps/streamdock.png"
done

d DEBIAN
kb=$(du -sk "$stage" | cut -f1)
cat > "$stage/DEBIAN/control" <<CONTROL
Package: $pkg
Version: $version
Section: utils
Priority: optional
Architecture: all
Depends: python3 (>= 3.11), python3-pil, fontconfig
Recommends: xdotool, xdg-utils, xdg-user-dirs
Installed-Size: $kb
Maintainer: $maintainer
Homepage: https://github.com/vpecar/streamdock
Description: Driver, daemon and key editor for the Mirabox Stream Dock 293S
 Userspace driver (hidraw, no kernel module) for the Mirabox Stream Dock 293S
 (USB 5548:6670), a background service that turns its 15 LCD keys into
 shortcuts, and a graphical editor to set up what each key shows and does.
CONTROL
for script in postinst prerm postrm; do
    install -m 755 "$here/$script" "$stage/DEBIAN/$script"
done
(cd "$stage" && find usr -type f -exec md5sum {} + > DEBIAN/md5sums)
chmod 644 "$stage/DEBIAN/md5sums" "$stage/DEBIAN/control"

mkdir -p "$out"
dpkg-deb --root-owner-group --build "$stage" "$out/${pkg}_${version}_all.deb" >/dev/null
echo "$out/${pkg}_${version}_all.deb"
