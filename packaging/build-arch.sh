#!/bin/sh
# Build dist/streamdock-<version>-<rel>-any.pkg.tar.* from this checkout, on Arch Linux.
# Arguments go to makepkg: use -s to install missing dependencies. Not as root.
set -e
here=$(dirname "$(readlink -f "$0")")
root=$(dirname "$here")
version=$(sed -n 's/^__version__ = "\(.*\)"/\1/p' "$root/streamdock/__init__.py")
grep -qx "pkgver=$version" "$here/arch/PKGBUILD" || {
    echo "pkgver in packaging/arch/PKGBUILD is not $version"; exit 1; }
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

cp "$here/arch/PKGBUILD" "$here/arch/streamdock.install" "$work"
# makepkg uses this archive instead of downloading the one of the release
tar -C "$root" --exclude=__pycache__ --exclude=docs/screenshots --transform "s,^,streamdock-$version/," \
    -czf "$work/streamdock-$version.tar.gz" \
    LICENSE README.md assets bin config.example.toml docs packaging streamdock tests udev
out=${STREAMDOCK_OUT:-$root/dist}
mkdir -p "$out"
(cd "$work" && PKGDEST="$work/out" && export PKGDEST && mkdir "$PKGDEST" && makepkg -Cf "$@")
for pkg in "$work"/out/*.pkg.tar*; do
    cp "$pkg" "$out/"
    echo "$out/$(basename "$pkg")"
done
