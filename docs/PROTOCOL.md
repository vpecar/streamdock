# Mirabox Stream Dock 293S (HSV293S), USB 5548:6670 — hidraw protocol notes

Compiled from the open-source implementations and vendor SDK listed in section 4, then exercised on a real unit (firmware `V2.293S.00.003`): the framing, the DIS/LIG/CLE/STP/BAT/CONNECT commands, the key map, the 85x85 image format and rotation, key input and the firmware query via GET_REPORT(Input) all work as described. Confidence tags on the rest: **[HW]** = seen in a hardware capture or test on this protocol family, **[SRC]** = found in two or more independent sources including the vendor binary, **[U]** = unconfirmed, see section 3.

Test unit: manufacturer string `355`, product `35549`, serial `355499441494` (the same on every unit of this firmware family), bcdDevice 3.00, driver hid-generic. Report descriptor is  `06a0ff0901a1010902a10006a1ff090309041580257f350045ff75089600028102090509061580257f350045ff75089600029102c0c0`: one 512-byte input report, one 512-byte output report, no report IDs, no feature report declared. The serial being present means this is mirajazz "pv1" firmware, not the "pv0 / 1.0.0.0" variant, so the `ACK` prefix is expected.

## 1. Final spec

### 1.1 Identity and layout
- Model: Mirabox HSV293S / vendor class `StreamDock293s` (`StreamDock293sV2` in C++), "old platform", 512-byte packets. Same VID:PID is also sold as FHOOU and Soomfon CN001. [SRC]
- 15 pressable LCD keys (3 rows x 5 columns), protocol IDs 1..15, plus 3 display-only image slots, IDs 16..18. [SRC]
- One ID space for input events, BAT and CLE. IDs are 1-based, column-major from the top-right key. [HW on siblings 0300:1010, 5548:6674, 6603:1014]

```
        c0   c1   c2   c3   c4  | strip
row0   0x0D 0x0A 0x07 0x04 0x01 | 0x10
row1   0x0E 0x0B 0x08 0x05 0x02 | 0x11
row2   0x0F 0x0C 0x09 0x06 0x03 | 0x12
```
- Keys: `id = (4 - col) * 3 + row + 1`; inverse `col = 4 - (id-1)//3`, `row = (id-1) % 3`.
- Strip: `id = 16 + row`. Whether the strip is left or right of the keys, and its top-to-bottom order, is [U].

### 1.2 Framing on /dev/hidraw
- Output: `write()` exactly 513 bytes: `b[0] = 0x00` (report number, stripped by the kernel), then 512 payload bytes, zero padded. Expect return value 513. Never write short. [SRC]
- Input: `read()` with a buffer of at least 512 bytes returns one 512-byte report, no report-ID prefix. [SRC]
- All offsets below are **payload offsets** `p` (hidraw buffer index = p + 1).
- Command payload: `43 52 54 00 00` ("CRT\0\0") at p0..4, ASCII verb at p5, then arguments.
- Use one writer lock. A BAT header and its chunks must not be interleaved with any other packet (including the heartbeat).
- Keep a reader draining input at all times (hidraw queues only 64 reports).

### 1.3 Commands (payload bytes; pad with 0x00 to 512)

| Function | Payload bytes | Notes |
|---|---|---|
| Wake / display on (DIS) | `43 52 54 00 00 44 49 53` | |
| Brightness (LIG) | `43 52 54 00 00 4C 49 47 00 00 PP` | PP = 0..100 at p10; clamp, vendor rejects > 0x64 |
| Clear one slot (CLE) | `43 52 54 00 00 43 4C 45 00 00 00 KK` | KK = ID 1..18 at p11 |
| Clear all | `43 52 54 00 00 43 4C 45 00 00 00 FF` | |
| Commit / refresh (STP) | `43 52 54 00 00 53 54 50` | nothing shows until STP |
| Heartbeat (CONNECT) | `43 52 54 00 00 43 4F 4E 4E 45 43 54` | every 10 s |
| Sleep, screen off (HAN) | `43 52 54 00 00 48 41 4E` | wake again with DIS |
| Disconnect (CLE DC) | `43 52 54 00 00 43 4C 45 00 00 44 43` | returns to idle/logo screen |
| Key image header (BAT) | `43 52 54 00 00 42 41 54 L3 L2 L1 L0 KK` | BE32 JPEG length at p8..11, ID at p12 |

All nine verified in the vendor binary (rodata table at 0x24ec0; index writes in `setKeyBrightness`, `clearKey`, `clearAllKeys`, `setKeyBitmap`) and in mirajazz `src/device.rs`. [SRC]

**Allowlist: send only these nine.** Do not implement LOG (boot logo, writes ROM; vendor header warns it can brick; Deckplate `REVIEW.md` records a sibling wedged by LOG followed by MOD), nor MOD, QUCMD, CHECK, LLUM, LMOD, COLOR, CPOS, BGPIC, BGCLE, LBLIG, SETLB, DELED, M_V.

### 1.4 Key images
- Keys 1..15: JPEG 85x85. [HW: a captured vendor-app upload on AKP153E has SOF0 85x85]
- Slots 16..18: JPEG 80x80, same rotation. [U, vendor value]
- Encoding: baseline (SOF0), 8-bit, 3-component YCbCr, JFIF header, standard Huffman tables, 4:2:0 subsampling. This is exactly what the captured vendor upload used (DQT all ones = quality 100, 6463 bytes). No progressive, no EXIF/ICC.
- Transform: resize to slot size, then rotate the upright image **90 degrees counter-clockwise**, no flip. Pillow: `img.resize((85, 85)).rotate(90, expand=True)`.
- Size policy: start at quality 100 and step down until `len <= 9000` bytes (vendor target); refuse anything over 10240. The firmware maximum is [U].
- Transfer, under the writer lock:
  1. BAT header packet.
  2. JPEG in consecutive packets of up to 512 bytes each, no per-chunk header, last one zero padded.
  3. After one or more images, one STP.
- No ACK is awaited between packets (vendor sender loop only reads after a write when a response is requested; key images request none). Optional pacing of about 2 ms per report is what the one hardware-tested v1 driver uses.

### 1.5 Input reports (512 bytes)

| Offset | Content |
|---|---|
| 0..2 | `41 43 4B` "ACK" |
| 3..4 | `00 00` (per PR #44; [U]) |
| 5..6 | `4F 4B` "OK" |
| 7..8 | `00 00` ([U]) |
| 9 | key ID 0x01..0x0F; `0x00` = none; `0xFF` = write acknowledgement |
| 10 | state |

- Accept a report only if bytes 0..2 are "ACK" and 5..6 are "OK". Ignore `data[9]` of 0x00 or 0xFF. Log and ignore 0x10..0x12 and anything else.
- State handling, per key ID, with per-key held flags (not a whole-board snapshot):
  - state 1, not held: emit DOWN, mark held.
  - state 0, held: emit UP.
  - state 0, not held: emit DOWN then UP (a click).
  - state 1, held: ignore.
- Expected on stock firmware: one report per click with `data[10] = 0x00`, no separate release, possibly repeated while held. If experiment E1 shows repeats, add a same-key debounce (deckhand uses 350 ms).
- Key events can be missed while an image upload is in progress (vendor README, 293/293s).

### 1.6 Sequences
- **Init** (vendor order for this class): open, optional firmware query, DIS, LIG n, CLE FF, STP, then images + STP. Send DIS before the first CONNECT.
- **Heartbeat:** first CONNECT about 1 s after open, then every 10 s.
- **Shutdown:** CLE DC, optionally followed by HAN. Or just close to leave the screen as is.
- **Resume from system sleep:** redo init and redraw.

### 1.7 Firmware version (optional, must be non-fatal)
1. `ioctl(fd, HIDIOCGINPUT(513) = 0xC201480A, buf)` with `buf[0] = 0`. On Linux the reply data starts at `buf[1]` for report number 0; take the first NUL-terminated printable run.
2. Fallback: `ioctl(fd, HIDIOCGFEATURE(20) = 0xC0144807, buf)` with `buf[0] = 1`; scan the whole buffer for a printable run starting with `V`.
- Known strings on relatives: `V2.293.00.001` (5548:6674), `V3.AKP153E.01.002` (v3). The 5548:6670 test unit answers the Input query with `V2.293S.00.003`; one source attributes that same string to a community-patched 293S image, so it does not tell stock and patched firmware apart.

### 1.8 Quirks
- All pv1 units share serial `355499441494`; identify the device by sysfs/USB path.
- Find the node by matching `HID_ID=0003:00005548:00006670` in `/sys/class/hidraw/*/device/uevent`; the hidraw number changes on replug.
- udev rule for other users: `KERNEL=="hidraw*", SUBSYSTEM=="hidraw", ATTRS{idVendor}=="5548", ATTRS{idProduct}=="6670", MODE="0660", TAG+="uaccess"`.

## 2. Disagreements and resolutions

| # | Disagreement | Resolution | Basis |
|---|---|---|---|
| 1 | 18 keys in 3x6 (mirajazz) vs 15 keys + 3 display-only (vendor) | 15 inputs + 3 display-only slots | Vendor Python/C++; deckhand hardware doc on 5548:6674 ("Keys 16-18 never produce input") |
| 2 | "Identity" key map (official-sdk report) vs lookup table (mirajazz) | Not a conflict: vendor's logical numbers are the hardware IDs, counted from top-right downward then leftward. Same physical table | Hardware-confirmed on siblings by three repos |
| 3 | BAT length 16-bit at index 11-12 vs 32-bit | BE32 at p8..11 | Vendor `setKeyBitmap` (shr 0x18/0x10/0x8 into [8],[9],[10], low byte [11], key [12]); captured vendor header `43 52 54 00 00 42 41 54 00 00 08 7C 0D` |
| 4 | "Rot90 + mirror both" vs "90 CCW, no flip" | Identical transform | image-rs `rotate90` is clockwise; plus 180 = 90 CCW. Pillow positive angle is CCW; C++ 270 maps to `ROTATE_90_COUNTERCLOCKWISE` |
| 5 | Strip slot size 80 (vendor, Companion, macDeck) vs 85 (mirajazz, dockctl-untested) | Use 80, test (E5) | Firmware does not rescale: an 80x80 file sent to an 85 key shows shifted (Uriziel Q&A) |
| 6 | Main key size: one outlier (mirabox-controller-rbd) says 100 | Rejected, 85 | Vendor-app capture SOF0 is 85x85; that repo's table has other obvious errors |
| 7 | JPEG quality: fixed 90 vs <= 9000 bytes vs <= 10240 bytes | Policy in 1.4; none is a proven firmware limit | 6463-byte upload seen working |
| 8 | Release events: vendor decodes 1/0; mirajazz forces click; PR #44 says stock sends one zero-state packet | Tolerant state machine in 1.5; measure (E1) | PR #44 was tested only on a cross-flashed AKP153R with patched firmware; mirajazz maintainer: "all of my devices are only emitting keydown"; deckhand hardware: state always 0, one report, repeats while held |
| 9 | Firmware query: GET_REPORT Input id 0 (vendor, dockctl) vs Feature id 1 (mirajazz) | Try Input first, then Feature; non-fatal | Vendor `getFirmwareVesion` calls `hid_get_input_report`; deckhand read `V2.293.00.001` via Feature on 6674. The firmware probably answers any GET_REPORT |
| 10 | STP after clear-all on pv1: mirajazz omits, vendor sends | Send it | Vendor `init()` for this class |
| 11 | Init brightness: LIG 0 then 50 (mirajazz) vs 100 (vendor) | Cosmetic; send one LIG with the configured value | |
| 12 | Heartbeat: vendor 10 s, Companion 8 s, opendeck-akp153 none | Send every 10 s; necessity is [U] (E7) | opendeck-akp153 works without it on pv1 |
| 13 | Shutdown: CLE DC only (vendor) vs CLE DC + HAN (mirajazz) | Driver option | |
| 14 | ACK wait after writes: deckhand header comment says the vendor reads after every write; two reports say no | No wait for key images | `senderLoop` at 0x17c63 skips `readReserved` when no response is requested; deckhand's own code just sleeps 2 ms |
| 15 | `data[9] == 0xFF` write-ack: only in vendor Python, dockctl, deckhand | Ignore 0x00 and 0xFF | mirajazz would raise BadData, which the plugin silently drops |
| 16 | Input prefix: "ACK" only (mirajazz) vs "ACK" + "OK" (vendor) vs full 9 bytes (PR #44) | Check ACK and OK; do not require the zero bytes yet | |
| 17 | LOG tail (no STP vs STP vs wait for a report) and panel 800x480 vs 854x480 | Moot: LOG not implemented | |
| 18 | pv0 fallback concern (no ACK prefix) | Does not apply to this unit | Local serial is present |

Not verified: the Mirabox support-page note about firmware "02.010", and the origin of the patched firmware image. The brightness gamma `pow(x, 0.75)` exists in mirabox-controller-rbd; it was not confirmed in Companion.

## 3. Unconfirmed items and on-device experiments

These were written before the driver existed. On the test unit the key map, image rotation, key input and the Input firmware query behaved as section 1 describes. Still not measured there: the exact press/release report sequence (E1), which commands are acknowledged (E3), the display-slot size (E5), whether a lone clear needs a commit (E6), whether the heartbeat is required (E7), input loss during uploads (E8), sleep/wake details (E9) and the maximum JPEG size (E10).

Helper for all experiments (stdlib only; images need Pillow):
```python
import os, select, glob
p = next(q for q in glob.glob('/sys/class/hidraw/hidraw*/device/uevent')
         if 'HID_ID=0003:00005548:00006670' in open(q).read())
fd = os.open('/dev/' + p.split('/')[4], os.O_RDWR)
def tx(b): assert os.write(fd, b'\x00' + b.ljust(512, b'\x00')) == 513
def cmd(verb, args=b''): tx(b'CRT\x00\x00' + verb + args)
def rx(t=0.3):
    r, _, _ = select.select([fd], [], [], t)
    return os.read(fd, 512) if r else None
def image(kid, jpeg):
    cmd(b'BAT', len(jpeg).to_bytes(4, 'big') + bytes([kid]))
    for i in range(0, len(jpeg), 512): tx(jpeg[i:i+512])
```

| ID | Open question | Experiment | Decides |
|---|---|---|---|
| E1 | Reports per click, `data[10]` values, press vs release timing, repeat while held, bytes 3-4, 7-8, 11+ | Passive: loop `rx(5)` printing a timestamp and `d[:16].hex()`. Do a quick tap, a 3 s hold, and a two-key chord. Run once before any write and once after init | Event model and whether a debounce is needed; whether keys report before init |
| E2 | Which firmware query works, and the string | `fcntl.ioctl(fd, 0xC201480A, bytearray(513))`; then `0xC0144807` with `buf[0]=1`. Print the buffer or errno (EPIPE = stall, harmless) | Section 1.7 |
| E3 | Which commands produce an input report, and its `data[9]` | After each of DIS, LIG 50, CLE FF, STP, CONNECT, one BAT+chunks: call `rx(0.3)` until None, print `[:16]` | ACK handling; whether writes can be paced on ACKs |
| E4 | Key map, orientation, strip side and order | For each ID 1..18 send an image with the ID number drawn upright plus a bar on the top edge (85x85 for 1..15, 80x80 for 16..18), then STP. Look at the device | Confirms table in 1.1, rotation, strip position |
| E5 | Strip slot size | Send slot 16 an 80x80 then an 85x85 image, each with a 1-px coloured border; check which shows all four edges | 80 vs 85 |
| E6 | Is STP needed after CLE on this firmware | Draw a key, send CLE for it without STP, watch; then STP. Same for CLE FF | Whether a lone clear must be followed by STP |
| E7 | Heartbeat necessity and timeout | Init, draw, send no CONNECT for 5 min: note whether the screen reverts and whether E1-style reads still arrive. Repeat with CONNECT every 10 s | Keepalive requirement |
| E8 | Key events lost during upload; need for pacing | Redraw all 18 slots in a tight loop with no delay while tapping keys; count taps vs reports and look for corrupted tiles. Repeat with 2 ms per report | Pacing and input-loss policy |
| E9 | HAN/DIS, brightness 0, CLE DC behaviour | Send HAN then DIS; LIG 0 then LIG 100; CLE DC; note what the screen does and whether images survive | Sleep/wake and shutdown semantics |
| E10 | Maximum JPEG size (optional) | Only if needed: 85x85 noise images at rising quality up to about 20 KB. A hang is recovered by replugging. The driver should cap at 10 KB regardless | Size cap |

Also unconfirmed with no experiment needed: the meaning of bcdDevice 3.00 (the issue #155 unit shows the same value and strings, so it is likely constant for this hardware).

## 4. Existing Linux software that supports 5548:6670

| Software | Status for this PID | Notes |
|---|---|---|
| OpenDeck + `opendeck-akp153` plugin v0.11.1 (Rust, on `mirajazz` 0.16.x), https://github.com/4ndv/opendeck-akp153 | Explicitly listed; Linux is the maintainer's tested platform | Click-only events on pv1, no heartbeat, 85x85 on the strip, ships a udev rule |
| Mirabox `StreamDock-Device-SDK` (Python, C++, WebSocket), https://github.com/MiraboxSpace/StreamDock-Device-SDK | Explicit class for 5548:6670 | Prebuilt closed `libtransport.so` for x86-64, arm64, arm32; ships `99-streamdock.rules` |
| Bitfocus Companion module `companion-surface-mirabox-stream-dock` | Model file `HSV-293S-2.ts` for 0x6670 | Treats keys as push; 8 s heartbeat |
| `mirajazz` crate (library) | Supports it as protocol version 1 | https://github.com/4ndv/mirajazz |
| `elgato-streamdeck` crate <= 0.10.2 | `Kind::MiraBoxHSV293S` | Removed in 0.11 |
| `ajazz-sdk` (mishamyrt) | udev rules list 6670 | Device support itself not checked |
| Deckplate (Python, Linux/Windows) | Device entry present, marked untested | Built for 1500:3003 |

Not Linux or not this PID: dockctl, macDeck, deckhand (macOS); mirabox-controller-rbd (Windows); `shackofnoreturn/linux-hsv-293s` (Linux hidraw, but only the V3 at 6603:1014). No kernel driver or quirk exists or is needed.

