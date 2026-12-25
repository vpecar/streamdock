#!/usr/bin/env python3
"""Check an installed StreamDock package: check-installed.py VERSION. Needs no dock."""
import os
import re
import subprocess
import sys
import tempfile
import urllib.request

FILES = ("/usr/bin/streamdockctl", "/usr/lib/udev/rules.d/60-streamdock.rules",
         "/usr/lib/systemd/user/streamdock.service", "/usr/share/applications/streamdock-editor.desktop",
         "/usr/share/icons/hicolor/256x256/apps/streamdock.png",
         "/usr/share/streamdock/config.example.toml")

for path in FILES:
    assert os.path.isfile(path), f"{path} is missing"
said = subprocess.run(["streamdockctl", "--version"], capture_output=True, text=True, check=True).stdout
assert said.split()[-1] == sys.argv[1], f"expected {sys.argv[1]}, got {said!r}"

with tempfile.TemporaryDirectory() as tmp:
    editor = subprocess.Popen(["streamdockctl", "gui", "--no-browser", "-c", f"{tmp}/config.toml"],
                              stdout=subprocess.PIPE, text=True)
    try:
        url = re.search(r"http://\S+", editor.stdout.readline())[0]
        base, token = url.split("/?t=")
        assert b"Stream Dock" in urllib.request.urlopen(url, timeout=20).read()
        for path, data in (("/api/config", None), ("/api/icons", None), ("/api/device", None),
                           ("/api/preview", b'{"key": {"label": "Hi", "icon": "builtin:play"}}')):
            req = urllib.request.Request(base + path, data=data, headers={"X-Token": token})
            assert urllib.request.urlopen(req, timeout=20).status == 200, path
    finally:
        editor.terminate()
        editor.wait(10)
print(f"streamdock {sys.argv[1]} is installed and its editor works")
