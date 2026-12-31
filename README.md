# StreamDock for Linux

<img src="assets/streamdock.png" width="120" alt="StreamDock logo">

Linux driver, daemon and key editor for the **Mirabox Stream Dock 293S**
(USB `5548:6670`, also sold under the HOTSPOTEKUSB, FHOOU and Soomfon names):
15 LCD keys plus 3 small display-only slots.

Pure Python over `hidraw`. No kernel module, and no dependencies beyond
Python 3.11+ and Pillow.

- **Driver** (`streamdock.StreamDock`): key images, brightness, sleep/wake, key events.
- **Daemon** (`streamdockctl run`): pages of keys defined in a TOML file. A key can show a
  label, an icon or the live output of a command, and on press can run a command, send a
  key combo, type text, switch page or change brightness. Reloads the config when it
  changes, reconnects after a replug and can dim the dock while nobody is at the computer.
- **Editor** (`streamdockctl gui`): a local web page for laying out keys, with previews
  rendered exactly as the dock shows them. Pick what a key does from one list (open an
  installed application, a website, a shortcut, media and volume keys, page switch, ...)
  and its icon from a built-in set, your applications' icons, or any emoji or symbol in
  your installed fonts. A key tied to an application shows that application's icon
  unless you give it another one.

Tested on one unit with firmware `V2.293S.00.003` on X11 (Linux Mint / Cinnamon).
Other Mirabox / Ajazz models use a similar protocol but different key maps and image
sizes, and are not supported yet.

## Screenshots

The dock while nothing is playing, and the same page while a song plays: the clock turns into the
cover, with artist and title below it.

![The dock without music, and with cover, artist and title in the small slots](docs/screenshots/dock-music.png)

A new song announced across the bottom row; the buttons come back afterwards:

![Animation: artist and title scroll once across the bottom row of buttons](docs/screenshots/dock-banner.gif)

(Both are put together from the images the program sends to the dock, with an invented song.)

Setting that up in the editor:

![Editor: a small slot that shows the cover, artist and title while music plays](docs/screenshots/editor-music.png)

The key editor, with previews drawn exactly as the dock shows them. Here the play key is
open on its double-tap action, sent straight to the media player; `2×` and `⇧` mark keys with
double-tap and shift actions, and key 12 is the shift key:

![Editor: a page of keys, the play key showing its double-tap action](docs/screenshots/editor-keys.png)

Several keys selected and copied, ready to paste onto another page:

![Editor: three media keys selected and copied](docs/screenshots/editor-copy.png)

A page of built-in live values (CPU, memory, temperature, disk, network, ...):

![Editor: a page of system stats](docs/screenshots/editor-stats.png)

The icon picker:

![Editor: choosing an icon from the built-in set](docs/screenshots/editor-icons.png)

## Install

### Debian 12+, Ubuntu 23.04+, Linux Mint 22+ (.deb)

Older releases ship Python 3.10 or earlier, which is too old (3.11 is needed).

Download `streamdock_<version>_all.deb` from the
[releases page](https://github.com/vpecar/streamdock/releases), or build it yourself
(below), then:

```sh
sudo apt install ./streamdock_0.7.0_all.deb
```

This installs the driver and the `streamdockctl` command, the udev rule that lets you
open the device, a background service that starts at login, and a **Stream Dock** entry
in the applications menu (plus a shortcut on the desktop of whoever is logged in). Plug
the dock in, open **Stream Dock** and set up your keys. Your settings live in
`~/.config/streamdock/config.toml`; a starter layout is created on first run.

Remove it with `sudo apt remove streamdock`.

### Arch Linux (.pkg.tar.zst)

Download `streamdock-<version>-1-any.pkg.tar.zst` from the
[releases page](https://github.com/vpecar/streamdock/releases), then:

```sh
sudo pacman -U ./streamdock-0.7.0-1-any.pkg.tar.zst
systemctl --user enable --now streamdock.service     # start it, now and at every login
```

Use this package rather than converting the .deb. If a converted one is installed and pacman
reports conflicting files, add `--overwrite "/usr/lib/streamdock/*"` to the command above. Key combos and typed text need `xdotool`
and an X11 session; on Wayland everything else works the same, but it has not been tested there.

To build it yourself: `packaging/build-arch.sh -s` in a checkout (needs `base-devel`).
Remove it with `systemctl --user disable --now streamdock.service` and
`sudo pacman -R streamdock`.

### Build the .deb

```sh
git clone https://github.com/vpecar/streamdock && cd streamdock
sudo apt install dpkg-dev python3-pil
packaging/build-deb.sh          # writes dist/streamdock_<version>_all.deb
```

### Run from a checkout

```sh
git clone https://github.com/vpecar/streamdock && cd streamdock
sudo apt install python3-pil xdotool     # xdotool is only needed for key-combo/text actions
./install.sh
```

`install.sh` installs the udev rule (this step uses `sudo`), copies
`config.example.toml` to `~/.config/streamdock/config.toml` if you have no config yet,
and enables a systemd user service that runs the daemon from the checkout, so keep the
directory where it is. Run it again after `git pull`. Do not combine it with the .deb.
In the commands below use `bin/streamdockctl` instead of `streamdockctl`.

## Use

```sh
streamdockctl gui                 # edit keys in the browser (also "Stream Dock" in the app menu)
streamdockctl info            # device and firmware
streamdockctl monitor         # print key presses (-r adds the raw reports)
streamdockctl brightness 40
streamdockctl export          # config and key pictures as one .tar.gz, see Export and import
streamdockctl text 0 "Hi"     # one-off text on key 0
streamdockctl image 3 a.png   # one-off image on key 3
systemctl --user restart streamdock
journalctl --user -u streamdock -f
```

The editor shows at the top whether the dock is connected and, if it is not, what to do
about it. Click that status, or **Log**, to read and copy the service's log, for example for a bug
report; the host name and your home folder's path are left out.

Keys are numbered 0–14, left to right and top to bottom; the display slots are 15–17 on
the command line and `strip.0`–`strip.2` in the config. The config options are described
at the top of [`config.example.toml`](config.example.toml).

### Live values

A key or display slot with `live` set shows text that refreshes every `interval` seconds.
`live` is either a shell command whose output becomes the label (`date +%H:%M`, or any
script of yours), or one of the built-in values, which need no command:

| `live =` | Shows |
|---|---|
| `stat:cpu` | CPU usage, % |
| `stat:ram`, `stat:ram-used`, `stat:ram-free` | memory in use (% or size), memory available |
| `stat:swap` | swap in use, % |
| `stat:disk`, `stat:disk-used`, `stat:disk-free` | space on `/`; add a folder for another disk: `stat:disk:/home` |
| `stat:temp` | CPU temperature; `stat:temp:nvme` picks a sensor by name |
| `stat:load` | 1-minute load average |
| `stat:net-down`, `stat:net-up` | network speed, all network cards; `stat:net-down:eth0` for one |
| `stat:uptime` | time since boot |
| `stat:battery` | battery charge, % |
| `stat:song` | artist and title of the song playing; `stat:song:vlc` looks at one player only |
| `stat:song-title`, `stat:song-artist`, `stat:song-album` | just that part |

Built-in values show a short title over the number (`CPU` / `23%`); set `label` on the same
key to use your own title. In the editor they are in the **Live text** list, next to the clock presets and
**Custom command…**.

Song names are wrapped over several lines, and `♪` is shown while nothing is playing.

### While music plays

Any key or display slot can switch to the song while music plays, and back to its normal look when
the music stops or pauses. A slot can be a clock that turns into the CD cover, for example. Pick it
under **While music plays** in the editor, or set `playing`:

| `playing =` | Shows |
|---|---|
| `cover` | the CD cover (the song's name if there is none) |
| `song`, `title`, `artist`, `album` | artist and title, or just that part |
| `cover-song` | `strip.0` only: the cover on the first slot, artist and title on the other two |
| `song-wide` | `strip.0` only: artist and title over all three slots |

```toml
[pages.main.strip.0]
live = "date +%H:%M"
playing = "cover-song"
```

**Announce a new song** (`song_banner = "top"`, `"middle"` or `"bottom"` under `[settings]`) shows
artist and title across a whole row, small slot included, each time a new song starts. A line that is
too long scrolls to its end once; then the buttons come back. The buttons keep working meanwhile, and
any press ends the banner. If your small slots are on the left, use **Move strip to other side** in the
editor (`strip_side = "left"`) so that the text runs in the right order.

The cover comes from the player. Some, such as Spotify, give a web address, which is then
downloaded. Messengers are always skipped here.

### Media players

**Play / Pause**, **Next track**, **Previous track** and **Stop playback** talk to the player
directly (over MPRIS, which most Linux players support). In the editor, **Send to** picks which one:

- **Automatic**: the player that is playing, or else the one used last.
- **Media key**: the plain `XF86Audio…` key; the desktop decides which player gets it.
- **One program**: every media player and web browser found on your computer is listed, running
  or not, plus anything else running that can be controlled. The key then only ever controls that
  program, and does nothing while it is not running. A few players need a plugin for this (mpv
  needs `mpv-mpris`).

Messengers such as Viber also register as players and can swallow the media keys. **Ignore
messengers** (on by default) keeps Automatic away from them; it has no effect on the plain media key.

```toml
[pages.main.keys.7]
icon = "builtin:next"
media = "next"                      # or "next@Audacious"
```

### Double tap and shift

The dock only reports that a key was clicked, not how long it was held, so there is no
long press. Instead each key can do up to three things:

- **Tap**: the normal action.
- **Double tap**: two quick presses of the same key. Only keys that have a double-tap action
  wait for a second tap (300 ms, `double_tap_ms` in `[settings]`); all other keys react at once.
- **Shift + tap**: make one key a shift key (`shift = true`, or **Shift key** in the editor's
  Action list). Press it, then another key on the same page: that key runs its shift action, or its
  tap action if it has none. Each page that uses shift needs its own shift key. The shift key is shown inverted while shift is on, and shift turns off after 5 seconds
  or when you press the shift key again.

```toml
[pages.main.keys.6]
icon = "builtin:play-pause"
media = "play-pause"

[pages.main.keys.6.double]          # double tap: next track
media = "next"

[pages.main.keys.6.shifted]         # shift, then this key: previous track
media = "previous"

[pages.main.keys.12]
label = "Shift"
shift = true
```

A `double` or `shifted` table takes the same actions as a key: `app`, `command`, `keys`, `media`, `text`,
`page` and `brightness`. In the editor, pick **Tap**, **Double tap** or **Shift + tap** above the
action fields; keys with extra actions are marked `2×` and `⇧` in the corner.

### Dim when idle

**Dim when idle** in the editor (`dim_after = 5` under `[settings]`, in minutes) turns the dock down
when mouse, keyboard and the dock's own keys have been left alone that long, and back up the moment
one of them is used. A key pressed on a dimmed dock does its normal action. **Dimmed to**
(`dim_brightness`, 0-100, 10 unless set) is how bright it stays meanwhile; a value above the normal
brightness changes nothing.

The idle time comes from the X server on X11 (needs `libXss`, which most desktops already have),
and under Wayland from the compositor (`ext-idle-notify`: KDE Plasma, Sway, Hyprland, niri, COSMIC,
labwc and others) or from GNOME Shell. Where none of them answers, the dock stays bright and the
log says why. An older Wayland compositor (the first version of that protocol) does not call the
computer idle while a video player keeps the screen on, so the dock stays bright then too.

### Export and import

**Export…** in the editor downloads everything as one file, `streamdock-backup-<date>.tar.gz`: all
pages and settings, and the picture files your keys use, wherever they are on disk. **Import…** on
this or another computer replaces the config by the one in such a file and puts the pictures into
`~/.config/streamdock/icons/`. A copy of the config it replaces is kept beside it, as
`config.toml.before-import-<date>-<time>`.
From a terminal:

```sh
streamdockctl export                      # or: streamdockctl export my-dock.tar.gz
streamdockctl import my-dock.tar.gz
```

Export takes the config as last saved, and the pictures as the small PNGs the dock shows. Scripts that your commands call and font files named by
path are not part of it, and a key that opens an application needs that application on the other
computer too. Keys run commands, so only import a file you trust.

### Copy and paste keys

In the editor, Ctrl+click or Shift+click selects several keys (Ctrl+A selects all). Ctrl+C / Ctrl+X
copy or cut them, and Ctrl+V pastes them onto this or another page: they keep their arrangement,
with the top-left one landing on the selected key. Delete clears the selected keys and Ctrl+Z undoes
the last paste, cut or delete. The **Copy**, **Cut**, **Paste** and **Undo** buttons under the dock do the same.
Nothing reaches the dock until you save.

The editor rewrites the config file, so comments in a hand-written file are lost on the
first save; the original is kept once as `config.toml.bak`. The editor listens on
`127.0.0.1` only and needs the token in the link it prints, which is new on every start.
Anyone who can read your config file or reach the editor with that token can make the
daemon run commands as you, so treat both like a shell script of yours.

## Notes and limits

- Key combos and typed text go through `xdotool`, so they work on X11 only.
- The firmware's boot-logo and firmware-update commands are deliberately not implemented:
  they write to the device's flash and are reported to brick units.
- Not tested yet: behaviour across suspend/resume, and whether the 80x80 size used for the
  three display slots is exactly right.
- Protocol notes are in [`docs/PROTOCOL.md`](docs/PROTOCOL.md).

## Development

```sh
python3 -m unittest discover -s tests     # no hardware needed
```

```python
from streamdock import StreamDock
from PIL import Image

with StreamDock() as dock:
    dock.on_key = lambda key, pressed: print(key, pressed)
    dock.start(brightness=60)
    dock.set_image(0, Image.open("icon.png"))
    input("press keys, Enter to quit\n")
```

## Credits

The protocol was worked out from existing open-source work, mainly
[mirajazz](https://github.com/4ndv/mirajazz) /
[opendeck-akp153](https://github.com/4ndv/opendeck-akp153) and the vendor's
[StreamDock-Device-SDK](https://github.com/MiraboxSpace/StreamDock-Device-SDK).
The other projects consulted are listed in [`docs/PROTOCOL.md`](docs/PROTOCOL.md).

## Support

If this is useful to you, you can support the project: <https://paypal.me/mtstech>

## License

MIT
