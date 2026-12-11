# riffbridge

Play **Stage Tour** on a **Steam Deck** with **Xbox PDP Riffmaster** guitars.

Stage Tour's Linux build accepts the PlayStation 4 Riffmaster but not the Xbox one. On top of that,
SteamOS's own Xbox driver (`xbox-gip`) does pick up the Xbox Riffmaster receiver, but its security
handshake with the guitar fails, so the guitar sends nothing at all.

`riff_bridge.py` fixes both problems. It takes each Xbox Riffmaster receiver over from the kernel
driver, does the start-up and the security handshake with the guitar itself, and presents the
guitar to games as a virtual **"PDP RiffMaster Guitar for PS4"**. Two guitars (each with its own
receiver) work at the same time.

- One Python file. It needs nothing beyond the Python that comes with SteamOS.
- It runs as a small background service that starts on boot and works in Game Mode.
- It does not touch the read-only part of SteamOS: everything goes under `/etc`, which survives
  SteamOS updates, and `uninstall` removes all of it.

## What gets mapped

| Xbox Riffmaster          | Virtual PS4 Riffmaster                         |
|--------------------------|------------------------------------------------|
| Green / Red / Yellow / Blue / Orange frets | Cross / Circle / Triangle / Square / L1 + the upper fret row |
| Solo frets (lower row)   | lower fret row + L3 (or the normal frets with `--solo-as-frets`) |
| Strum bar                | D-pad up / down                                |
| Whammy, tilt             | whammy and tilt axes                           |
| Pickup switch            | pickup selector (5 positions)                  |
| Joystick, joystick click | left stick, L3                                 |
| Menu / View / Xbox       | Options / Share / PS                           |

## Requirements

- Steam Deck with SteamOS 3.x. It was developed on SteamOS 3.9 with kernel 7.2, where the kernel's
  `hid-sony` driver knows the PS4 Riffmaster.
- One Xbox PDP Riffmaster receiver (USB id `0e6f:0248`) per guitar, plugged into the Deck or a dock.
- A password for the `deck` user, because installing needs `sudo`. If you never set one, open
  Konsole in Desktop Mode and run `passwd`.

## Install

1. Switch to Desktop Mode and get `riff_bridge.py` onto the Deck, for example with
   `git clone`, KDE Connect or a USB stick.
2. Open Konsole in the folder with the file and run:

   ```sh
   sudo python3 riff_bridge.py install --solo-as-frets
   ```

   `install` copies the program to `/etc/riffbridge`, adds a udev rule so games may open the virtual
   guitars, installs and starts the `riffbridge` service, and then prints the `status` overview.
3. Switch the guitars on and start Stage Tour (Game Mode is fine).

To change options later, run `install` again with the new options. The last `install` wins.

## Commands

All commands need `sudo`.

| Command     | What it does |
|-------------|--------------|
| `install`   | Installs and starts the background service (with the options you give). |
| `uninstall` | Stops the service and removes everything `install` added. |
| `status`    | Shows whether the service runs, which receivers and guitars it sees, which programs use the virtual guitars, and the recent log. |
| `show`      | Live view of what each guitar sends. Pauses the service while it runs. |
| `test`      | Runs for a minute with step-by-step messages and writes every USB packet to `~/riff_trace.txt`. |
| `diag`      | Asks you to switch the guitars on, then reports what the kernel and the receivers did. |
| `run`       | Runs the bridge in the terminal window (this is what the service runs). |

## Options

| Option               | Effect |
|----------------------|--------|
| `--solo-as-frets`    | The solo frets act as the normal frets. Stage Tour is a 5-fret game with no solo frets of its own, so use this for Stage Tour. |
| `--swap-blue-yellow` | Swaps blue and yellow, for a game that reads them reversed. |
| `--swap-whammy-tilt` | Use this if pushing the whammy moves "tilt" in `show`. |
| `--tilt-gain X`      | Multiplies tilt, e.g. `1.5` if Star Power is hard to trigger. |
| `--max-guitars N`    | How many guitars to use at most (default 4). |
| `--kernel-driver`    | Reads the input devices of SteamOS's `xbox-gip` driver instead of talking to the receivers directly. This is for a future SteamOS whose driver gets the handshake right. |
| `--wait N`           | `diag`: seconds to wait while you switch the guitars on (default 30). |
| `--seconds N`        | `test`: how long to run (default 60). |

## Known issues

**Stage Tour asks what kind of controller the guitar is.** After the game update of 10/11 December
2026, the Deck runs Stage Tour's *Windows* build through Proton. You can see this in `status`, which
then lists `winedevice.exe` among the programs using the virtual guitar. The Windows build does not
recognise the virtual guitar on its own, although it does react to it. **Fix:** run the native Linux
build. In Steam, open Stage Tour → Properties → Compatibility, tick *Force the use of a specific Steam
Play compatibility tool* and choose **Steam Linux Runtime**. Steam then downloads the Linux build, and
the guitars are recognised again (confirmed on 11 December 2026).

**Blue and yellow are swapped.** This was seen while the game ran under Proton. Reinstall with
`--swap-blue-yellow` if you see it, and reinstall without that option if the native build shows the
two swapped the other way.

**Solo frets do nothing in Stage Tour.** That is expected, because the game has no solo frets. Use
`--solo-as-frets`.

**Steam Input** settings make no difference. The game reads the guitar directly.

## Troubleshooting

1. `sudo python3 /etc/riffbridge/riff_bridge.py status`. For each guitar, the log should show
   `security: COMPLETE` and then `receiving input - the guitar works`.
2. `... show` shows the frets, strum, whammy and tilt live.
3. If a guitar never gets past the handshake, `... test` writes a full USB trace to
   `~/riff_trace.txt`.
4. Each receiver only exists on USB while its guitar is switched on. "No receiver" while the guitars
   are off is normal.

## How it works

1. **Finding receivers.** The service looks for USB devices `0e6f:0248` four times a second. A
   receiver only appears while its guitar is on.
2. **Taking the receiver.** SteamOS binds its `xbox-gip` driver to the receiver, but that driver's
   security handshake fails with these guitars. The kernel log shows "Fragmented message queue is
   full; dropping message" and `gip_security_exchange_rsa: send message failed: -114`. riffbridge
   detaches the driver from the receiver's GIP interface and claims it through usbfs, using plain
   `ioctl`s on `/dev/bus/usb/…`.
3. **GIP.** riffbridge speaks the Gaming Input Protocol itself: message framing with
   variable-length headers, chunked messages and acknowledgements, power-on, identify and the
   Xbox-button "virtual key". If the guitar gets stuck, it tries again with a reset of the
   handshake, then a power reset, then an identify request.
4. **Security handshake.** This is ported from the [xone](https://github.com/medusalix/xone) driver
   (`auth/auth.c`). The Riffmaster uses the RSA variant. The guitar sends a certificate containing
   its RSA public key. riffbridge answers with an encrypted 48-byte pre-master secret, both sides
   derive a master secret with a TLS-1.2-style PRF (HMAC-SHA256), and they exchange "finished"
   hashes over the whole transcript. The ECDH (P-256) variant used by newer devices is implemented
   too. All of the cryptography is pure Python, so the program needs no extra packages.
5. **Translating input.** Each Xbox input report (GIP command `0x20`) is converted into the 64-byte
   PS4 Riffmaster input report (DualShock-4 layout with the instrument bytes at 43–47).
6. **The virtual guitar.** It is created through `/dev/uhid` with the PS4 Riffmaster's identity
   (`0e6f:024a`, "PDP RiffMaster Guitar for PS4"), so the kernel's `hid-sony` driver and games treat
   it like the real thing. It answers feature report `0x03`, which tells the game it is a guitar
   with whammy, tilt and pickup switch, and feature report `0x12`, which gives each virtual guitar
   its own MAC address.

### Files that `install` adds

```
/etc/riffbridge/riff_bridge.py          the program
/etc/systemd/system/riffbridge.service  the background service
/etc/udev/rules.d/70-riffbridge.rules   lets games open the virtual guitars
```

## riff_probe.py

This was the first experiment, kept for reference. It creates a virtual PS4 (or `--as ps5`) Riffmaster
for a few minutes and taps its START button every few seconds, to check whether Stage Tour accepts a
virtual PlayStation guitar at all. It does, as a PS4 guitar, and everything else is built on that
result. The probe changes nothing permanently.

```sh
sudo python3 riff_probe.py [--as ps4|ps5] [--minutes 3] [--every 8]
```

## Tests

```sh
python3 tests/test_reports.py            # report translation, options, descriptor, feature reports
python3 tests/test_kernel_driver_mode.py # --kernel-driver mode on a fake sysfs
python3 tests/test_handshake.py          # GIP + security handshake against a simulated guitar
```

The handshake test simulates a Riffmaster with real cryptography from the `cryptography` package
(`pip install cryptography`). Without that package it reports itself as skipped. None of the tests
need hardware or root.

## Version history

Each version is one commit.

| Version | What changed |
|---------|--------------|
| probe | `riff_probe.py`: does Stage Tour accept a virtual PS4/PS5 Riffmaster? (yes, PS4) |
| 1 | First bridge: reads the receiver over USB and mirrors it as a virtual PS4 Riffmaster; two or more guitars; installs as a service |
| 2 | Finds the data interface from the raw USB descriptors (alternate settings, bulk endpoints), takes the receiver over from a driver, adds `diag` |
| 3 | Rewrite: uses the input devices of SteamOS's `xbox-gip` driver instead of raw USB; repairs receivers that versions 1–2 left without a driver |
| 4 | `diag` records kernel messages and new input devices while the guitars are switched on |
| 5 | `diag` waits for the guitars first, because receivers only exist while a guitar is on |
| 6 | Recognises `xbox-gip`'s guitar inputs, which are virtual devices rather than devices below the receiver; stable guitar numbers |
| 7 | The guitars still sent nothing because the driver's security handshake fails. riffbridge now runs GIP and the handshake itself (ported from xone); adds `test`; `--kernel-driver` keeps the old mode. **First version that worked on the Deck.** |
| 8 | `--solo-as-frets` |
| 9 | `--swap-blue-yellow` after a game update swapped them; answers the capabilities feature report (`0x03`); reports a battery level |
| 10 | Full PS4 instrument descriptor (output and feature reports), pairing report `0x12` with a MAC address per guitar, and `status` shows which programs use the virtual guitars |

Note on the history: `riff_probe.py` and version 10 are byte-for-byte the files that were run on the
Deck. Versions 1–9 were rebuilt afterwards from the record of what each version changed and were
checked against the tests written for each version at the time. They work as described, but they
may differ in small details from the copies that actually ran.

## Credits and licence

- The security handshake is a port of [xone](https://github.com/medusalix/xone) by Severin von
  Wnuck-Lipinski (`auth/auth.c`, GPL-2.0-or-later).
- The Xbox and PS4 Riffmaster report formats come from the
  [PlasticBand](https://github.com/TheNathannator/PlasticBand) documentation.
- The format of the PS4 instrument capabilities report comes from [SDL](https://github.com/libsdl-org/SDL).

Because the handshake code is derived from xone, riffbridge is licensed under the **GNU General
Public License, version 2 or (at your option) any later version**. See [LICENSE](LICENSE).

This project is not affiliated with PDP, RedOctane, Valve, Microsoft or Sony.
