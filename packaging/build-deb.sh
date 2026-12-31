#!/bin/sh
# Build dist/streamdock_<version>_all.deb. Needs dpkg-deb and python3 with Pillow.
set -e
umask 022
here=$(dirname "$(readlink -f "$0")")
root=$(dirname "$here")
version=$(sed -n 's/^__version__ = "\(.*\)"/\1/p' "$root/streamdock/__init__.py")
[ -n "$version" ] || { echo "cannot read the version"; exit 1; }
pkg=streamdock
maintainer=${STREAMDOCK_MAINTAINER:-vpecar <vlad@minimax-converter.com>}
out="$root/dist"
stage=$(mktemp -d)
trap 'rm -rf "$stage"' EXIT

"$here/install-files.sh" "$stage"
install -m 644 "$root/LICENSE" "$stage/usr/share/doc/$pkg/copyright"
printf '%s (%s) unstable; urgency=low\n\n  * Release %s.\n\n -- %s  %s\n' \
    "$pkg" "$version" "$version" "$maintainer" "$(date -R)" | gzip -9n > "$stage/usr/share/doc/$pkg/changelog.gz"
chmod 644 "$stage/usr/share/doc/$pkg/changelog.gz"

install -d -m 755 "$stage/DEBIAN"
kb=$(du -sk "$stage" | cut -f1)
cat > "$stage/DEBIAN/control" <<CONTROL
Package: $pkg
Version: $version
Section: utils
Priority: optional
Architecture: all
Depends: python3 (>= 3.11), python3-pil, fontconfig
Recommends: xdotool, xdg-utils, xdg-user-dirs, libxss1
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
