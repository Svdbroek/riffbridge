#!/usr/bin/env python3
"""riff_bridge.py - play Stage Tour on a Steam Deck (or any Linux PC) with
Xbox PDP Riffmaster guitars.

Stage Tour's Linux build does not recognise the Xbox Riffmaster, but it does
accept the PlayStation 4 Riffmaster. This program takes each Xbox Riffmaster
receiver (USB 0e6f:0248) from SteamOS's xbox-gip driver (whose security
handshake fails with these guitars), talks to the guitar itself - including
the GIP security handshake, ported from the xone driver - and mirrors it as a
virtual "PDP RiffMaster Guitar for PS4" (0e6f:024a): both fret rows, strum,
whammy, tilt, pickup switch, joystick, Start, Select and the Xbox button.
Every guitar gets its own virtual guitar, so two (or more) guitars work at
the same time. Guitars can be switched on and off while it runs.

Commands (all need sudo):
  install     copy to /etc/riffbridge, add a udev rule and a background
              service that starts on boot, and start it
  uninstall   stop and remove everything install added
  status      is the service running, which receivers and guitars are found
  show        live view of what each guitar sends (pauses the service)
  test        run for a minute with step-by-step messages and a USB trace file
  diag        report how each receiver is set up and what its guitar sends
  run         run the bridge in this window (what the service runs)

Options for install, run and show:
  --tilt-gain X          multiply tilt, e.g. 1.5 if Star Power is hard to trigger
  --swap-whammy-tilt     use if pushing the whammy moves "tilt" in the live view
  --solo-as-frets        solo frets act as the normal frets (Stage Tour has no
                         solo frets of its own)
  --swap-blue-yellow     swap the blue and yellow frets, for a game that reads
                         them reversed
  --max-guitars N        how many guitars to use at most (default 4)
  --kernel-driver        read the kernel driver's guitar devices instead (for
                         when SteamOS's driver handles these guitars itself)

PS4 report layout from the PlasticBand documentation
(github.com/TheNathannator/PlasticBand); the input events follow the
xbox-gip driver's PDP guitar support.
"""

import argparse
import collections
import errno
import fcntl
import glob
import os
import re
import select
import shutil
import signal
import struct
import subprocess
import sys
import threading
import time

VERSION = "10"

XBOX_VID, XBOX_PID = 0x0E6F, 0x0248   # Xbox Riffmaster receiver
PS4_VID, PS4_PID = 0x0E6F, 0x024A     # PS4 Riffmaster receiver (what we pretend to be)
PS4_NAME = b"PDP RiffMaster Guitar for PS4"
PS4_VERSION = 0x0101
GIP_DRIVER = "xbox-gip"

INSTALL_DIR = "/etc/riffbridge"
INSTALL_PATH = os.path.join(INSTALL_DIR, "riff_bridge.py")
SERVICE = "riffbridge"
SERVICE_PATH = "/etc/systemd/system/riffbridge.service"
RULE_PATH = "/etc/udev/rules.d/70-riffbridge.rules"
PROBE_RULE_PATH = "/etc/udev/rules.d/70-riff-probe.rules"
SYSFS_USB = "/sys/bus/usb/devices"
SYSFS_USB_DRIVERS = "/sys/bus/usb/drivers"
SYSFS_INPUT = "/sys/class/input"
SYSFS_HIDRAW = "/sys/class/hidraw"
UHID_PATH = "/dev/uhid"
DEV_INPUT = "/dev/input"

# ---------------------------------------------------------------- logging ----


class Log:
    """Prints to stdout (the journal for the service) or keeps the last lines
    for the live view."""

    def __init__(self):
        self.capture = False
        self.lines = collections.deque(maxlen=6)
        self.lock = threading.Lock()

    def __call__(self, msg):
        line = "%s %s" % (time.strftime("%H:%M:%S"), msg)
        with self.lock:
            if self.capture:
                self.lines.append(line)
            else:
                print(line, flush=True)


# ------------------------------------------------------------------ sysfs ----


def read_attr(path, name):
    try:
        with open(os.path.join(path, name)) as f:
            return f.read().strip()
    except OSError:
        return ""


def write_attr(path, name, value):
    with open(os.path.join(path, name), "w") as f:
        f.write(value)


def driver_of(path):
    try:
        return os.path.basename(os.readlink(os.path.join(path, "driver")))
    except OSError:
        return "none"


def is_receiver(dev):
    return (read_attr(dev, "idVendor") == "%04x" % XBOX_VID
            and read_attr(dev, "idProduct") == "%04x" % XBOX_PID)


def scan_receivers():
    """Real sysfs paths of all Xbox Riffmaster receivers, in USB port order.
    (The entries in /sys/bus/usb/devices are links; input devices are matched
    to receivers by real path.)"""
    return [os.path.realpath(d) for d in sorted(glob.glob(os.path.join(SYSFS_USB, "*")))
            if ":" not in os.path.basename(d) and is_receiver(d)]


def scan_vendor_devices(vid=XBOX_VID):
    out = []
    for dev in sorted(glob.glob(os.path.join(SYSFS_USB, "*"))):
        if ":" not in os.path.basename(dev) and read_attr(dev, "idVendor") == "%04x" % vid:
            out.append((dev, read_attr(dev, "idProduct"), read_attr(dev, "product")))
    return out


def receiver_interfaces(dev):
    """[(interface sysfs path, driver)] of a receiver."""
    base = os.path.basename(dev)
    return [(p, driver_of(p)) for p in sorted(glob.glob(os.path.join(dev, base + ":*")))]


def needs_repair(dev):
    """True when the receiver's main interface has no driver - the state the
    first two versions of this program left it in."""
    intfs = receiver_interfaces(dev)
    return bool(intfs) and intfs[0][1] == "none"


def reconnect_receiver(dev):
    """Disconnect and reconnect the receiver in software, so the xbox-gip
    driver picks it up again (same as unplugging it)."""
    write_attr(dev, "authorized", "0")
    time.sleep(0.5)
    write_attr(dev, "authorized", "1")


# ------------------------------------------------------------ input devices ----

EV_SYN, EV_KEY, EV_ABS = 0x00, 0x01, 0x03
SYN_REPORT, SYN_DROPPED = 0, 3

BTN_SOUTH, BTN_EAST, BTN_NORTH, BTN_WEST = 0x130, 0x131, 0x133, 0x134
BTN_TL, BTN_SELECT, BTN_START, BTN_MODE = 0x136, 0x13A, 0x13B, 0x13C
BTN_THUMBL, BTN_THUMBR = 0x13D, 0x13E
BTN_DPAD_UP, BTN_DPAD_DOWN, BTN_DPAD_LEFT, BTN_DPAD_RIGHT = 0x220, 0x221, 0x222, 0x223
BTN_TRIGGER_HAPPY1 = 0x2C0

ABS_X, ABS_Y, ABS_Z, ABS_RX, ABS_RY = 0x00, 0x01, 0x02, 0x03, 0x04
ABS_HAT0X, ABS_HAT0Y = 0x10, 0x11

EVIOCGRAB = 0x40044590                 # _IOW('E', 0x90, int)
EVIOCGKEY_96 = 0x80604518              # _IOC(READ, 'E', 0x18, 96)


def EVIOCGABS(code):                   # _IOR('E', 0x40 + code, struct input_absinfo)
    return 0x80184540 + code


EVENT = struct.Struct("llHHi")         # struct input_event on 64-bit Linux

KEY_NAMES = {BTN_SOUTH: "A", BTN_EAST: "B", BTN_NORTH: "Y", BTN_WEST: "X", BTN_TL: "LB",
             BTN_SELECT: "SELECT", BTN_START: "START", BTN_MODE: "GUIDE",
             BTN_THUMBL: "LS", BTN_THUMBR: "STICK", BTN_DPAD_UP: "UP", BTN_DPAD_DOWN: "DOWN",
             BTN_DPAD_LEFT: "LEFT", BTN_DPAD_RIGHT: "RIGHT"}
KEY_NAMES.update({BTN_TRIGGER_HAPPY1 + i: "F%d" % (i + 1) for i in range(10)})
ABS_NAMES = {ABS_X: "X", ABS_Y: "Y", ABS_Z: "Z", ABS_RX: "RX", ABS_RY: "RY",
             ABS_HAT0X: "HAT0X", ABS_HAT0Y: "HAT0Y"}


def parse_caps(text):
    """Bit numbers set in a sysfs capability bitmap (64-bit words, high first)."""
    bits = set()
    for i, word in enumerate(reversed(text.split())):
        value = int(word, 16)
        b = 0
        while value:
            if value & 1:
                bits.add(i * 64 + b)
            value >>= 1
            b += 1
    return bits


def receiver_of(path):
    """Sysfs path of the Xbox Riffmaster receiver an input device belongs to."""
    p = os.path.realpath(path)
    while p not in ("/", ""):
        if os.path.exists(os.path.join(p, "idProduct")) and is_receiver(p):
            return p
        p = os.path.dirname(p)
    return None


InputDev = collections.namedtuple("InputDev", "sysfs node name keys abs receiver mode")


def _input_number(path):
    digits = re.sub(r"\D", "", os.path.basename(path))
    return int(digits) if digits else 0


def match_receiver(inp, receivers):
    """Which receiver a (virtual) input device belongs to, judging by the
    port or serial number in its phys/uniq strings. None if unknown."""
    phys = read_attr(inp, "phys")
    uniq = read_attr(inp, "uniq").lower()
    for dev in receivers:
        base = os.path.basename(dev)
        port = base.split("-", 1)[1] if "-" in base else base
        serial = read_attr(dev, "serial").lower()
        if phys and re.search(r"(^|[-/:])(%s|%s)(/|$)" % (re.escape(base), re.escape(port)), phys):
            return dev
        if serial and uniq and (serial in uniq or uniq in serial):
            return dev
    return None


def scan_guitar_inputs(receivers=None):
    """Input devices the driver created for Riffmaster guitars. xbox-gip
    registers them as virtual devices (not below the USB receiver), so they
    are recognised by their 0e6f:0248 id as well."""
    if receivers is None:
        receivers = scan_receivers()
    found = []
    for inp in sorted(glob.glob(os.path.join(SYSFS_INPUT, "input*")), key=_input_number):
        receiver = receiver_of(inp)
        if receiver is None:
            if (read_attr(inp, "id/vendor"), read_attr(inp, "id/product")) != (
                    "%04x" % XBOX_VID, "%04x" % XBOX_PID):
                continue
            receiver = match_receiver(inp, receivers)
        events = glob.glob(os.path.join(inp, "event*"))
        if not events:
            continue
        keys = parse_caps(read_attr(inp, "capabilities/key") or "0")
        absb = parse_caps(read_attr(inp, "capabilities/abs") or "0")
        if BTN_TRIGGER_HAPPY1 in keys:
            mode = "guitar"
        elif BTN_SOUTH in keys:
            mode = "gamepad"
        else:
            continue
        found.append(InputDev(inp, os.path.join(DEV_INPUT, os.path.basename(events[0])),
                              read_attr(inp, "name"), keys, absb, receiver, mode))
    return found


def describe_caps(keys, absb):
    k = [KEY_NAMES.get(c, "%x" % c) for c in sorted(keys) if c >= 0x100]
    a = [ABS_NAMES.get(c, "%x" % c) for c in sorted(absb)]
    return "keys %s | axes %s" % (" ".join(k) or "-", " ".join(a) or "-")


# ------------------------------------------------------------ guitar state ----


class GuitarState:
    """What the guitar is doing, collected from input events."""

    def __init__(self, mode="guitar", swap=False):
        self.mode = mode
        self.swap = swap
        self.ranges = {}
        self.keys = set()
        self.upper = self.lower = 0
        self.hat_x = self.hat_y = 0
        self.whammy = self.tilt = 0
        self.pickup = 0
        self.jx = self.jy = 128

    def set_range(self, code, lo, hi):
        if hi > lo:
            self.ranges[code] = (lo, hi)

    def _scale(self, code, value, default):
        lo, hi = self.ranges.get(code, default)
        return max(0, min(255, (value - lo) * 255 // (hi - lo)))

    def key(self, code, down):
        if down:
            self.keys.add(code)
        else:
            self.keys.discard(code)
        if self.mode == "guitar" and BTN_TRIGGER_HAPPY1 <= code < BTN_TRIGGER_HAPPY1 + 10:
            i = code - BTN_TRIGGER_HAPPY1
            row, bit = ("upper", i) if i < 5 else ("lower", i - 5)
            value = getattr(self, row)
            setattr(self, row, value | (1 << bit) if down else value & ~(1 << bit))
        elif self.mode == "gamepad":
            bit = {BTN_SOUTH: 0, BTN_EAST: 1, BTN_NORTH: 2, BTN_WEST: 3, BTN_TL: 4}.get(code)
            if bit is not None:
                self.upper = self.upper | (1 << bit) if down else self.upper & ~(1 << bit)

    def axis(self, code, value):
        if code == ABS_HAT0X:
            self.hat_x = (value > 0) - (value < 0)
        elif code == ABS_HAT0Y:
            self.hat_y = (value > 0) - (value < 0)
        elif self.mode != "guitar":
            return
        elif code in (ABS_Y, ABS_Z):
            whammy_code = ABS_Z if self.swap else ABS_Y
            scaled = self._scale(code, value, (0, 255))
            if code == whammy_code:
                self.whammy = scaled
            else:
                self.tilt = scaled
        elif code == ABS_RX:
            self.jx = self._scale(code, value, (-32768, 32767))
        elif code == ABS_RY:
            self.jy = self._scale(code, value, (-32768, 32767))

    def set_gip_input(self, payload, guide=False):
        """Take the guitar state from an Xbox Riffmaster input report (GIP
        command 0x20). Payload bytes (PlasticBand docs): 0 buttons (bit2 Menu,
        bit3 View, bits4-7 fret flags G R B Y), 1 buttons (bits0-3 d-pad/strum,
        bit4 orange flag, bit6 solo flag or stick click), 2 tilt, 3 whammy,
        4 pickup (0x00-0x40), 5 upper frets, 6 lower frets, 10-13 stick X/Y."""
        p = bytes(payload) + bytes(max(0, 14 - len(payload)))
        b0, b1 = p[0], p[1]
        if p[5] or p[6]:
            upper, lower = p[5] & 0x1F, p[6] & 0x1F
            click = bool(b1 & 0x40) and not lower
        else:                  # older report format: fret flags + solo flag
            flags = ((b0 >> 4) & 1) | ((b0 >> 4) & 2) | ((b0 >> 5) & 4) | \
                ((b0 >> 3) & 8) | ((b1 >> 0) & 0x10)
            solo = bool(b1 & 0x40)
            upper, lower = (0, flags) if solo else (flags, 0)
            click = False
        self.upper, self.lower = upper, lower
        self.keys = set()
        for code, on in ((BTN_START, b0 & 0x04), (BTN_SELECT, b0 & 0x08),
                         (BTN_MODE, guide), (BTN_THUMBR, click)):
            if on:
                self.keys.add(code)
        self.hat_x = ((b1 >> 3) & 1) - ((b1 >> 2) & 1)
        self.hat_y = ((b1 >> 1) & 1) - (b1 & 1)
        tilt, whammy = p[2], p[3]
        if self.swap:
            tilt, whammy = whammy, tilt
        self.tilt, self.whammy = tilt, whammy
        self.pickup = min(p[4] >> 4, 4)
        jx, jy = struct.unpack_from("<hh", p, 10)
        self.jx = max(0, min(255, (jx + 32768) >> 8))
        self.jy = max(0, min(255, (32768 - jy) >> 8))     # PS4: 0 is up

    @property
    def up(self):
        return self.hat_y < 0 or BTN_DPAD_UP in self.keys

    @property
    def down(self):
        return self.hat_y > 0 or BTN_DPAD_DOWN in self.keys

    @property
    def left(self):
        return self.hat_x < 0 or BTN_DPAD_LEFT in self.keys

    @property
    def right(self):
        return self.hat_x > 0 or BTN_DPAD_RIGHT in self.keys

    @property
    def click(self):
        return (BTN_THUMBR in self.keys or BTN_THUMBL in self.keys) and not self.lower


_HAT = {(1, 0, 0, 0): 0, (1, 0, 0, 1): 1, (0, 0, 0, 1): 2, (0, 1, 0, 1): 3,
        (0, 1, 0, 0): 4, (0, 1, 1, 0): 5, (0, 0, 1, 0): 6, (1, 0, 1, 0): 7}


def _swap_blue_yellow(bits):
    return (bits & ~0x0C) | ((bits & 0x04) << 1) | ((bits & 0x08) >> 1)


def report_for(st, counter, opts):
    return ps4_report(st, counter, opts.tilt_gain,
                      getattr(opts, "solo_as_frets", False),
                      getattr(opts, "swap_blue_yellow", False))


def ps4_report(st, counter, tilt_gain=1.0, solo_as_frets=False, swap_blue_yellow=False):
    """GuitarState -> PS4 Riffmaster input report (ID 1, 64 bytes).

    Bytes: 1-2 joystick, 5 hat (strum) + face buttons, 6 L1 share options L3,
    7 PS + counter, 43 pickup 0-4, 44 whammy, 45 tilt, 46 upper frets,
    47 lower (solo) frets."""
    upper, lower = st.upper & 0x1F, st.lower & 0x1F
    if solo_as_frets:          # games without solo frets: make them normal frets
        upper, lower = upper | lower, 0
    if swap_blue_yellow:       # workaround for games that read these two reversed
        upper, lower = _swap_blue_yellow(upper), _swap_blue_yellow(lower)
    frets = upper | lower
    r = bytearray(64)
    r[0] = 0x01
    r[1], r[2] = st.jx, st.jy
    r[3] = r[4] = 0x80
    up, down, left, right = int(st.up), int(st.down), int(st.left), int(st.right)
    if up and down:
        up = down = 0
    if left and right:
        left = right = 0
    face = 0
    if frets & 0x01:
        face |= 0x20   # green  -> cross
    if frets & 0x02:
        face |= 0x40   # red    -> circle
    if frets & 0x04:
        face |= 0x80   # yellow -> triangle
    if frets & 0x08:
        face |= 0x10   # blue   -> square
    r[5] = _HAT.get((up, down, left, right), 8) | face
    b6 = 0
    if frets & 0x10:
        b6 |= 0x01     # orange -> L1
    if BTN_SELECT in st.keys:
        b6 |= 0x10     # Select -> Share
    if BTN_START in st.keys:
        b6 |= 0x20     # Start  -> Options
    if lower or st.click:
        b6 |= 0x40     # solo frets / stick click -> L3
    r[6] = b6
    r[7] = (0x01 if BTN_MODE in st.keys else 0x00) | ((counter & 0x3F) << 2)
    r[30] = 0x0A                           # power level, as a charged guitar reports
    r[35] = r[39] = 0x80                   # touchpad: no finger on it
    r[43] = st.pickup
    r[44] = st.whammy
    r[45] = max(0, min(255, int(st.tilt * tilt_gain)))
    r[46] = upper
    r[47] = lower
    return bytes(r)


def describe(st):
    """One line describing a guitar's state, for the live view."""
    def row(bits):
        return "".join("GRYBO"[i] if bits & (1 << i) else "-" for i in range(5))
    strum = "UP" if st.up else "DN" if st.down else "--"
    buttons = [n for n, on in (("START", BTN_START in st.keys), ("SELECT", BTN_SELECT in st.keys),
                               ("GUIDE", BTN_MODE in st.keys), ("CLICK", st.click)) if on]
    return "frets %s  solo %s  strum %s  whammy %3d  tilt %3d  stick %+4d %+4d  %s" % (
        row(st.upper), row(st.lower), strum, st.whammy, st.tilt, st.jx - 128, st.jy - 128,
        " ".join(buttons))


# ------------------------------------------------------------------- uhid ----

UHID_DESTROY = 1
UHID_GET_REPORT = 9
UHID_GET_REPORT_REPLY = 10
UHID_CREATE2 = 11
UHID_INPUT2 = 12
UHID_SET_REPORT = 13
UHID_SET_REPORT_REPLY = 14
UHID_EVENT_SIZE = 4376
CREATE2_HEADER = "<I128s64s64sHHIIII"
BUS_USB, BUS_BLUETOOTH = 0x03, 0x05

# DualShock 4 style descriptor, 64-byte input report with ID 1.
PS4_DESCRIPTOR = bytes([
    0x05, 0x01, 0x09, 0x05, 0xA1, 0x01, 0x85, 0x01,
    0x09, 0x30, 0x09, 0x31, 0x09, 0x32, 0x09, 0x35,
    0x15, 0x00, 0x26, 0xFF, 0x00, 0x75, 0x08, 0x95, 0x04, 0x81, 0x02,
    0x09, 0x39, 0x15, 0x00, 0x25, 0x07, 0x35, 0x00, 0x46, 0x3B, 0x01, 0x65, 0x14,
    0x75, 0x04, 0x95, 0x01, 0x81, 0x42, 0x65, 0x00, 0x45, 0x00,
    0x05, 0x09, 0x19, 0x01, 0x29, 0x0E, 0x15, 0x00, 0x25, 0x01,
    0x75, 0x01, 0x95, 0x0E, 0x81, 0x02,
    0x06, 0x00, 0xFF, 0x09, 0x20, 0x15, 0x00, 0x25, 0x3F, 0x75, 0x06, 0x95, 0x01, 0x81, 0x02,
    0x05, 0x01, 0x09, 0x33, 0x09, 0x34, 0x15, 0x00, 0x26, 0xFF, 0x00,
    0x75, 0x08, 0x95, 0x02, 0x81, 0x02,
    0x06, 0x00, 0xFF, 0x09, 0x21, 0x95, 0x36, 0x81, 0x02,
    # output report 0x05 (lights/rumble on a DS4) and the feature reports a
    # real PS4 instrument declares: 0x02 calibration, 0x03 capabilities /
    # device type, 0x12 pairing info (serial), 0xA3 firmware info
    0x85, 0x05, 0x09, 0x22, 0x95, 0x1F, 0x91, 0x02,
    0x85, 0x02, 0x09, 0x24, 0x95, 0x24, 0xB1, 0x02,
    0x85, 0x03, 0x09, 0x25, 0x95, 0x2F, 0xB1, 0x02,
    0x85, 0x12, 0x09, 0x26, 0x95, 0x0F, 0xB1, 0x02,
    0x85, 0xA3, 0x09, 0x27, 0x95, 0x30, 0xB1, 0x02,
    0xC0,
])


def find_hidraw(phys):
    for path in sorted(glob.glob(os.path.join(SYSFS_HIDRAW, "hidraw*"))):
        if ("HID_PHYS=" + phys) in read_attr(os.path.join(path, "device"), "uevent").split("\n"):
            return os.path.basename(path)
    return None


def ps4_capabilities_report():
    """Feature report 0x03 as PS4 instruments answer it (format as read by SDL):
    48 bytes, byte 2 = 0x27, byte 5 = device type (0x01 guitar), byte 24 =
    guitar features (0x04 whammy, 0x02 tilt, 0x01 effects/pickup switch)."""
    r = bytearray(48)
    r[0] = 0x03
    r[2] = 0x27
    r[5] = 0x01
    r[24] = 0x07
    return bytes(r)


def virtual_mac(slot):
    """A locally administered MAC address, one per virtual guitar."""
    return bytes([0x02, 0x52, 0x69, 0x66, 0x66, slot & 0xFF])


def ps4_pairing_report(slot):
    """Feature report 0x12 as a DS4 answers it: own MAC (reversed), then the
    host's MAC. Programs read their serial number from it."""
    return bytes([0x12]) + virtual_mac(slot)[::-1] + bytes([0x08, 0x25, 0x00]) + bytes(6)


def feature_report(rnum, slot):
    if rnum == 0x03:
        return ps4_capabilities_report()
    if rnum == 0x12:
        return ps4_pairing_report(slot)
    return None


class VirtualGuitar:
    """A virtual PS4 Riffmaster created through /dev/uhid."""

    def __init__(self, slot, log):
        self.log = log
        self.asked = set()
        self.slot = slot
        self.phys = "riffbridge-%d" % slot
        self.lock = threading.Lock()
        self.stopping = threading.Event()
        self.fd = os.open(UHID_PATH, os.O_RDWR | os.O_CLOEXEC)
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()
        self.node = None
        try:
            for bus in (BUS_USB, BUS_BLUETOOTH):
                self._create(bus)
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline and not self.node:
                    time.sleep(0.05)
                    self.node = find_hidraw(self.phys)
                if self.node:
                    break
                self._write(struct.pack("<I", UHID_DESTROY))
                time.sleep(0.3)
            if not self.node:
                raise RuntimeError("Linux did not create the virtual guitar")
        except BaseException:
            self.close()
            raise

    def _create(self, bus):
        uniq = ":".join("%02x" % b for b in virtual_mac(self.slot)).encode()
        header = struct.pack(CREATE2_HEADER, UHID_CREATE2, PS4_NAME, self.phys.encode(),
                             uniq, len(PS4_DESCRIPTOR), bus,
                             PS4_VID, PS4_PID, PS4_VERSION, 0)
        self._write(header + PS4_DESCRIPTOR)

    def _write(self, data):
        with self.lock:
            os.write(self.fd, data)

    def _serve(self):
        """Answer the kernel's report requests so nothing waits on us."""
        while not self.stopping.is_set():
            try:
                ready, _, _ = select.select([self.fd], [], [], 0.5)
                if not ready:
                    continue
                data = os.read(self.fd, UHID_EVENT_SIZE)
            except (OSError, ValueError):
                return
            etype = struct.unpack_from("<I", data, 0)[0]
            try:
                if etype == UHID_GET_REPORT:
                    req, rnum, rtype = struct.unpack_from("<IBB", data, 4)
                    answer = feature_report(rnum, self.slot) if rtype == 0 else None
                    if answer:
                        self._write(struct.pack("<IIHH", UHID_GET_REPORT_REPLY, req, 0,
                                                len(answer)) + answer)
                    else:
                        self._write(struct.pack("<IIHH", UHID_GET_REPORT_REPLY, req,
                                                errno.EIO, 0))
                    if (rnum, rtype) not in self.asked:
                        self.asked.add((rnum, rtype))
                        self.log("virtual guitar %d: a program asked for %s report 0x%02x (%s)" % (
                            self.slot, {0: "feature", 1: "output", 2: "input"}.get(rtype, "?"),
                            rnum, "answered" if answer else "not supported"))
                elif etype == UHID_SET_REPORT:
                    req = struct.unpack_from("<I", data, 4)[0]
                    self._write(struct.pack("<IIH", UHID_SET_REPORT_REPLY, req, 0))
            except OSError:
                return

    def send(self, report):
        try:
            self._write(struct.pack("<IH", UHID_INPUT2, len(report)) + report)
        except OSError:
            pass

    def close(self):
        self.stopping.set()
        try:
            self._write(struct.pack("<I", UHID_DESTROY))
        except OSError:
            pass
        self.thread.join(timeout=2)
        try:
            os.close(self.fd)
        except OSError:
            pass


# ------------------------------------------------------------------ crypto ----
# Pure-Python versions of the few primitives the GIP security handshake needs:
# TLS-1.2 style PRF (HMAC-SHA256), RSA PKCS#1 v1.5 encryption and ECDH on P-256.

import hashlib
import hmac as _hmac


def gip_prf(key, label, seed, length):
    """P_SHA256 as used by xone: A1 = HMAC(label+seed), out = HMAC(A+label+seed)."""
    label = label.encode()
    a = _hmac.new(key, label + seed, hashlib.sha256).digest()
    out = b""
    while len(out) < length:
        out += _hmac.new(key, a + label + seed, hashlib.sha256).digest()
        a = _hmac.new(key, a, hashlib.sha256).digest()
    return out[:length]


def _der(buf, i):
    tag, length = buf[i], buf[i + 1]
    i += 2
    if length & 0x80:
        n = length & 0x7F
        length = int.from_bytes(buf[i:i + n], "big")
        i += n
    return tag, buf[i:i + length], i + length


def rsa_public_key(der):
    """(n, e) from a DER RSAPublicKey: SEQUENCE { INTEGER n, INTEGER e }."""
    tag, body, _ = _der(der, 0)
    if tag != 0x30:
        raise ValueError("not an RSA public key")
    tag_n, n, i = _der(body, 0)
    tag_e, e, _ = _der(body, i)
    if tag_n != 0x02 or tag_e != 0x02:
        raise ValueError("not an RSA public key")
    return int.from_bytes(n, "big"), int.from_bytes(e, "big")


def rsa_encrypt_pkcs1(der, message):
    n, e = rsa_public_key(der)
    k = (n.bit_length() + 7) // 8
    pad = bytearray()
    while len(pad) < k - len(message) - 3:
        pad += bytes(b for b in os.urandom(k) if b)
    em = b"\x00\x02" + bytes(pad[:k - len(message) - 3]) + b"\x00" + message
    return pow(int.from_bytes(em, "big"), e, n).to_bytes(k, "big")


P256_P = 0xFFFFFFFF00000001000000000000000000000000FFFFFFFFFFFFFFFFFFFFFFFF
P256_N = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551
P256_B = 0x5AC635D8AA3A93E7B3EBBD55769886BC651D06B0CC53B0F63BCE3C3E27D2604B
P256_G = (0x6B17D1F2E12C4247F8BCE6E563A440F277037D812DEB33A0F4A13945D898C296,
          0x4FE342E2FE1A7F9B8EE7EB4A7C0F9E162BCE33576B315ECECBB6406837BF51F5)


def _p256_add(p1, p2):
    if p1 is None:
        return p2
    if p2 is None:
        return p1
    (x1, y1), (x2, y2) = p1, p2
    if x1 == x2 and (y1 + y2) % P256_P == 0:
        return None
    if p1 == p2:
        lam = (3 * x1 * x1 - 3) * pow(2 * y1, -1, P256_P) % P256_P
    else:
        lam = (y2 - y1) * pow(x2 - x1, -1, P256_P) % P256_P
    x3 = (lam * lam - x1 - x2) % P256_P
    return x3, (lam * (x1 - x3) - y1) % P256_P


def _p256_mul(k, point):
    result = None
    while k:
        if k & 1:
            result = _p256_add(result, point)
        point = _p256_add(point, point)
        k >>= 1
    return result


def p256_ecdh(peer_xy):
    """Our public key (x||y, 64 bytes) and SHA-256 of the shared secret."""
    x, y = int.from_bytes(peer_xy[:32], "big"), int.from_bytes(peer_xy[32:64], "big")
    if (y * y - (x * x * x - 3 * x + P256_B)) % P256_P:
        raise ValueError("peer public key is not on the curve")
    d = int.from_bytes(os.urandom(40), "big") % (P256_N - 1) + 1
    qx, qy = _p256_mul(d, P256_G)
    sx, _ = _p256_mul(d, (x, y))
    return (qx.to_bytes(32, "big") + qy.to_bytes(32, "big"),
            hashlib.sha256(sx.to_bytes(32, "big")).digest())


# --------------------------------------------------------------------- USB ----

USBDEVFS_BULK = 0xC0185502             # _IOWR('U', 2, struct usbdevfs_bulktransfer)
USBDEVFS_CLAIMINTERFACE = 0x8004550F   # _IOR('U', 15, unsigned int)
USBDEVFS_RELEASEINTERFACE = 0x80045510 # _IOR('U', 16, unsigned int)
USBDEVFS_CLEAR_HALT = 0x80045515       # _IOR('U', 21, unsigned int)
USBDEVFS_IOCTL = 0xC0105512            # _IOWR('U', 18, struct usbdevfs_ioctl)
USBDEVFS_DISCONNECT = 0x5516           # _IO('U', 22)

USB_GONE = {errno.ENODEV, errno.ESHUTDOWN, errno.ENOENT, errno.EPROTO, errno.EIO}


def gip_endpoints(dev):
    """(interface number, IN endpoint, OUT endpoint) of the receiver's GIP
    data interface, from sysfs."""
    base = os.path.basename(dev)
    for intf in sorted(glob.glob(os.path.join(dev, base + ":*"))):
        if read_attr(intf, "bInterfaceClass") != "ff":
            continue
        ep_in = ep_out = None
        for ep in glob.glob(os.path.join(intf, "ep_*")):
            if read_attr(ep, "type") not in ("Interrupt", "Bulk"):
                continue
            addr = int(read_attr(ep, "bEndpointAddress") or "0", 16)
            if addr & 0x80:
                ep_in = addr
            else:
                ep_out = addr
        if ep_in is not None and ep_out is not None:
            return int(read_attr(intf, "bInterfaceNumber") or "0", 16), ep_in, ep_out, intf
    raise RuntimeError("receiver has no GIP data interface")


class UsbLink:
    """Raw transfers on the receiver's GIP interface through usbfs. Takes the
    interface away from the kernel driver while open; gives it back on close."""

    def __init__(self, dev, log):
        self.log = log
        self.ifnum, self.ep_in, self.ep_out, intf = gip_endpoints(dev)
        bus, num = int(read_attr(dev, "busnum")), int(read_attr(dev, "devnum"))
        self.fd = os.open("/dev/bus/usb/%03d/%03d" % (bus, num), os.O_RDWR | os.O_CLOEXEC)
        try:
            drv = driver_of(intf)
            if drv not in ("none", "usbfs"):
                self._disconnect()
            fcntl.ioctl(self.fd, USBDEVFS_CLAIMINTERFACE, struct.pack("I", self.ifnum))
            self.taken_from = drv
        except OSError as e:
            os.close(self.fd)
            if e.errno == errno.EBUSY:
                raise RuntimeError("receiver is in use by another program") from e
            raise
        import ctypes
        self._ctypes = ctypes
        self.rbuf = ctypes.create_string_buffer(64)
        self.wbuf = ctypes.create_string_buffer(64)

    def _disconnect(self):
        try:
            fcntl.ioctl(self.fd, USBDEVFS_IOCTL,
                        struct.pack("iiQ", self.ifnum, USBDEVFS_DISCONNECT, 0))
        except OSError:
            pass

    def _xfer(self, ep, buf, length, timeout_ms):
        arg = bytearray(struct.pack("<IIIxxxxQ", ep, length, timeout_ms,
                                    self._ctypes.addressof(buf)))
        return fcntl.ioctl(self.fd, USBDEVFS_BULK, arg, True)

    def read(self, timeout_ms):
        try:
            n = self._xfer(self.ep_in, self.rbuf, 64, timeout_ms)
        except OSError as e:
            if e.errno == errno.ETIMEDOUT:
                return None
            if e.errno == errno.EPIPE:
                fcntl.ioctl(self.fd, USBDEVFS_CLEAR_HALT, struct.pack("I", self.ep_in))
                return None
            raise
        return self.rbuf.raw[:n]

    def write(self, data):
        self._ctypes.memmove(self.wbuf, bytes(data), len(data))
        self._xfer(self.ep_out, self.wbuf, len(data), 1000)

    def close(self):
        try:
            fcntl.ioctl(self.fd, USBDEVFS_RELEASEINTERFACE, struct.pack("I", self.ifnum))
        except OSError:
            pass
        os.close(self.fd)


# --------------------------------------------------------------------- GIP ----
# Message framing as in xone's bus/protocol.c (GPL-2.0-or-later, Severin von
# Wnuck-Lipinski): header = command, options, sequence, varint length, padded
# to an even size, plus a varint chunk offset for chunked messages. Messages
# over 58 bytes are sent in chunks that the other side acknowledges.

GIP_ACK, GIP_ANNOUNCE, GIP_STATUS, GIP_IDENTIFY = 0x01, 0x02, 0x03, 0x04
GIP_POWER, GIP_AUTH, GIP_VIRTUAL_KEY, GIP_INPUT = 0x05, 0x06, 0x07, 0x20
OPT_ACK, OPT_INTERNAL, OPT_CHUNK_START, OPT_CHUNK = 0x10, 0x20, 0x40, 0x80
PWR_ON, PWR_RESET = 0x00, 0x07
GIP_MAX_CHUNK = 58


def _varint(value):
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        out.append(byte | (0x80 if value else 0))
        if not value:
            return out


def _varint_digits(value):
    n = 0
    while value:
        n += 1
        value >>= 7
    return n


def gip_encode(cmd, opts, seq, payload, chunk_offset=None, length=None):
    length = len(payload) if length is None else length
    out = bytearray([cmd, opts, seq])
    lb = _varint(length)
    actual = 3 + len(lb) + (_varint_digits(chunk_offset) if opts & OPT_CHUNK else 0)
    if actual % 2:
        lb[-1] |= 0x80
        lb.append(0)
    out += lb
    if opts & OPT_CHUNK:
        out += _varint(chunk_offset)
    return bytes(out) + bytes(payload)


def _read_varint(buf, i):
    value = shift = 0
    for _ in range(4):
        if i >= len(buf):
            break
        b = buf[i]
        i += 1
        value |= (b & 0x7F) << shift
        shift += 7
        if not b & 0x80:
            break
    return value, i


GipMsg = collections.namedtuple("GipMsg", "cmd opts seq length offset payload")


def gip_decode(buf):
    msgs = []
    i = 0
    while len(buf) - i > 3:
        cmd, opts, seq = buf[i], buf[i + 1], buf[i + 2]
        length, j = _read_varint(buf, i + 3)
        offset = 0
        if opts & OPT_CHUNK:
            offset, j = _read_varint(buf, j)
        if j + length > len(buf):
            break
        msgs.append(GipMsg(cmd, opts, seq, length, offset, bytes(buf[j:j + length])))
        i = j + length
    return msgs


def gip_name(cmd):
    return {GIP_ACK: "ack", GIP_ANNOUNCE: "announce", GIP_STATUS: "status",
            GIP_IDENTIFY: "identify", GIP_POWER: "power", GIP_AUTH: "auth",
            GIP_VIRTUAL_KEY: "xbox-button", GIP_INPUT: "input"}.get(cmd, "cmd%02x" % cmd)


# ---------------------------------------------------------------- security ----
# The GIP security handshake, following xone's auth/auth.c (GPL-2.0-or-later,
# Severin von Wnuck-Lipinski), which SteamOS's xbox-gip driver also uses.

AUTH_HELLO, AUTH_CLIENT_HELLO, AUTH_CERT = 0x01, 0x02, 0x03
AUTH_SECRET, AUTH_FINISH, AUTH_CLIENT_FINISH = 0x05, 0x07, 0x08
AUTH2_HELLO, AUTH2_CLIENT_HELLO, AUTH2_CERT = 0x21, 0x22, 0x23
AUTH2_CLIENT_PUBKEY, AUTH2_PUBKEY, AUTH2_FINISH, AUTH2_CLIENT_FINISH = 0x24, 0x25, 0x26, 0x27
AUTH_OPT_ACK, AUTH_OPT_REQUEST, AUTH_OPT_FROM_HOST = 0x01, 0x02, 0x40
AUTH_TRAILER = bytes(8)
RSA_KEY_MARKER = b"\x30\x82\x01\x0a"


class GipAuth:
    """Host side of the handshake. send(packet, ack) sends a GIP auth message;
    note(text) reports progress."""

    def __init__(self, send, note):
        self.send = send
        self.note = note
        self.reset()

    def reset(self):
        self.transcript = hashlib.sha256()
        self.version = 1
        self.last_sent = None
        self.random_host = self.random_client = b""
        self.master = b""
        self.done = False
        self.error = ""

    def start(self):
        self.reset()
        self.random_host = os.urandom(32)
        self._send_pkt(AUTH_HELLO, self.random_host + bytes(8))
        self.note("security: hello sent")

    def _send_pkt(self, cmd, payload):
        data = bytes([cmd, 0x02 if cmd >= AUTH2_HELLO else 0x01]) + \
            struct.pack(">H", len(payload)) + payload
        header = bytes([0x00, AUTH_OPT_ACK | AUTH_OPT_FROM_HOST, 0x00, cmd]) + \
            struct.pack(">H", len(data))
        self.last_sent = cmd
        self.transcript.update(data)
        self.send(header + data + AUTH_TRAILER, True)

    def _request(self, cmd, length):
        header = bytes([0x00, AUTH_OPT_REQUEST | AUTH_OPT_FROM_HOST, 0x00, cmd]) + \
            struct.pack(">H", length + 4)
        self.send(header + AUTH_TRAILER, True)

    def _finished(self, label):
        return gip_prf(self.master, label, self.transcript.copy().digest(), 32)

    def _send_finish(self):
        cmd = AUTH2_FINISH if self.version == 2 else AUTH_FINISH
        self._send_pkt(cmd, self._finished("Host Finished"))
        self.note("security: host finished sent")

    def _fail(self, why):
        self.error = why
        self.note("security FAILED: " + why)

    def handle(self, pkt):
        if len(pkt) < 6:
            return self._fail("short packet")
        context, options, error, cmd = pkt[0], pkt[1], pkt[2], pkt[3]
        if context != 0x00:
            return
        if error:
            return self._fail("device reported error 0x%02x for command 0x%02x" % (error, cmd))
        if options & AUTH_OPT_ACK:
            if cmd != 0x01:
                return self._fail("device rejected the handshake (0x%02x)" % cmd)
            return self._on_ack()
        if len(pkt) < 10:
            return self._fail("short data packet")
        if cmd != pkt[6]:
            self.note("security: device wants version 2, restarting")
            self.reset()
            self.version = 2
            self.random_host = os.urandom(32)
            self._send_pkt(AUTH2_HELLO, self.random_host + bytes(4))
            return
        follow_up = self._dispatch(pkt[6], pkt[10:])
        self.transcript.update(pkt[6:])
        if follow_up:
            follow_up()

    def _on_ack(self):
        step = {AUTH2_HELLO: lambda: self._request(AUTH2_CLIENT_HELLO, 172),
                AUTH2_PUBKEY: self._send_finish,
                AUTH2_FINISH: lambda: self._request(AUTH2_CLIENT_FINISH, 64),
                AUTH_HELLO: lambda: self._request(AUTH_CLIENT_HELLO, 80),
                AUTH_SECRET: self._send_finish,
                AUTH_FINISH: lambda: self._request(AUTH_CLIENT_FINISH, 64)}.get(self.last_sent)
        if step is None:
            return self._fail("unexpected acknowledgement")
        step()

    def _dispatch(self, cmd, data):
        if cmd in (AUTH_CLIENT_HELLO, AUTH2_CLIENT_HELLO):
            if len(data) < (80 if cmd == AUTH_CLIENT_HELLO else 172):
                return self._fail("short client hello")
            self.random_client = data[:32]
            self.note("security: device hello received (version %d)" % self.version)
            if cmd == AUTH_CLIENT_HELLO:
                self._request(AUTH_CERT, 1024)
            else:
                self._request(AUTH2_CERT, 768)
        elif cmd == AUTH_CERT:
            at = data.find(RSA_KEY_MARKER)
            if at < 0 or at + 270 > len(data):
                return self._fail("no RSA key in the certificate (%d bytes)" % len(data))
            key = data[at:at + 270]
            self.note("security: certificate received (%d bytes)" % len(data))
            return lambda: self._exchange_rsa(key)
        elif cmd == AUTH2_CERT:
            if len(data) < 768:
                return self._fail("short certificate")
            self.note("security: certificate received (%d bytes)" % len(data))
            self._request(AUTH2_CLIENT_PUBKEY, 128)
        elif cmd == AUTH2_CLIENT_PUBKEY:
            if len(data) < 128:
                return self._fail("short public key")
            peer = data[:64]
            return lambda: self._exchange_ecdh(peer)
        elif cmd in (AUTH_CLIENT_FINISH, AUTH2_CLIENT_FINISH):
            if len(data) < 32:
                return self._fail("short finish")
            if data[:32] != self._finished("Device Finished"):
                self.note("security: device finished does not match (continuing anyway)")
            else:
                self.note("security: device finished verified")
            return self._complete
        else:
            self.note("security: unexpected message 0x%02x" % cmd)
        return None

    def _exchange_rsa(self, key):
        pms = os.urandom(48)
        try:
            encrypted = rsa_encrypt_pkcs1(key, pms)
        except ValueError as e:
            return self._fail(str(e))
        self.master = gip_prf(pms, "Master Secret", self.random_host + self.random_client, 48)
        self._send_pkt(AUTH_SECRET, encrypted)
        self.note("security: secret sent")

    def _exchange_ecdh(self, peer):
        try:
            ours, secret = p256_ecdh(peer)
        except ValueError as e:
            return self._fail(str(e))
        self.master = gip_prf(secret, "Master Secret", self.random_host + self.random_client, 48)
        self._send_pkt(AUTH2_PUBKEY, ours)
        self.note("security: key exchange sent")

    def _complete(self):
        self.send(bytes([0x01, 0x00]), False)      # control context: complete
        self.done = True
        self.note("security: COMPLETE")


class GipSession:
    """GIP framing on top of a USB link: sequence numbers, acknowledgements,
    chunked send and receive, and dispatch of what the guitar sends."""

    def __init__(self, link, trace=None):
        self.link = link
        self.trace = trace
        self.seq = int.from_bytes(os.urandom(1), "big")   # don't repeat the driver's numbers
        self.out_chunk = None          # (cmd, opts, seq, data) waiting for acks
        self.in_chunks = {}            # cmd -> bytearray being received
        self.in_total = {}

    def _next_seq(self):
        self.seq = self.seq % 255 + 1
        return self.seq

    def _write(self, raw):
        if self.trace:
            self.trace("out " + raw.hex(" "))
        self.link.write(raw)

    def send(self, cmd, payload, ack=False, internal=True):
        opts = (OPT_INTERNAL if internal else 0) | (OPT_ACK if ack else 0)
        seq = self._next_seq()
        if len(payload) <= GIP_MAX_CHUNK:
            self._write(gip_encode(cmd, opts, seq, payload))
            return
        opts |= OPT_ACK | OPT_CHUNK_START | OPT_CHUNK
        self._write(gip_encode(cmd, opts, seq, payload[:GIP_MAX_CHUNK], chunk_offset=len(payload)))
        self.out_chunk = (cmd, opts & ~(OPT_ACK | OPT_CHUNK_START), seq, bytes(payload))

    def _send_remaining(self, offset):
        cmd, opts, seq, data = self.out_chunk
        left = len(data) - offset
        for _ in range(5):
            if left <= 0:
                break
            o = opts | (OPT_ACK if left <= GIP_MAX_CHUNK else 0)
            size = min(left, GIP_MAX_CHUNK)
            start = len(data) - left
            self._write(gip_encode(cmd, o, seq, data[start:start + size], chunk_offset=start))
            left -= size

    def _acknowledge(self, m, received, remaining=0):
        payload = bytes([0x00, m.cmd, OPT_INTERNAL]) + struct.pack("<HHH", received, 0, remaining)
        self._write(gip_encode(GIP_ACK, OPT_INTERNAL, m.seq, payload))

    def _on_ack(self, payload):
        if self.out_chunk is None or len(payload) < 9 or payload[1] != self.out_chunk[0]:
            return
        received = struct.unpack_from("<H", payload, 3)[0]
        cmd, opts, seq, data = self.out_chunk
        if received < len(data):
            self._send_remaining(received)
        else:
            self.out_chunk = None
            self._write(gip_encode(cmd, opts, seq, b"", chunk_offset=len(data), length=0))

    def receive(self, raw):
        """Complete messages in a USB transfer, as (cmd, opts, payload)."""
        if self.trace:
            self.trace("in  " + raw.hex(" "))
        done = []
        for m in gip_decode(raw):
            if m.opts & OPT_CHUNK:
                if m.opts & OPT_CHUNK_START:
                    self.in_total[m.cmd] = m.offset
                    self.in_chunks[m.cmd] = bytearray(m.offset)
                    m = m._replace(offset=0)
                buf = self.in_chunks.get(m.cmd)
                if buf is None:
                    continue
                if m.length:
                    end = m.offset + m.length
                    if end > len(buf):
                        continue
                    buf[m.offset:end] = m.payload
                    if m.opts & OPT_ACK or end == len(buf):
                        self._acknowledge(m, end, len(buf) - end)
                    continue
                done.append((m.cmd, m.opts, bytes(self.in_chunks.pop(m.cmd))))
                self.in_total.pop(m.cmd, None)
                continue
            if m.opts & OPT_ACK:
                self._acknowledge(m, m.length)
            if m.cmd == GIP_ACK and m.opts & OPT_INTERNAL:
                self._on_ack(m.payload)
                continue
            done.append((m.cmd, m.opts, m.payload))
        return done


# ------------------------------------------------------------ own receiver ----


class OwnReceiver(threading.Thread):
    """Takes one Xbox Riffmaster receiver from the kernel driver, runs the
    GIP start-up and security handshake itself, and mirrors the guitar as a
    virtual PS4 Riffmaster."""

    def __init__(self, dev, slot, opts, log, link_factory=UsbLink,
                 guitar_factory=VirtualGuitar, trace=None):
        super().__init__(daemon=True)
        self.dev = dev
        self.port = os.path.basename(dev)
        self.slot = slot
        self.opts = opts
        self.log = log
        self.link_factory = link_factory
        self.guitar_factory = guitar_factory
        self.trace = trace
        self.stop_event = threading.Event()
        self.state = GuitarState("guitar", opts.swap_whammy_tilt)
        self.guide = False
        self.phase = "starting"
        self.inputs = 0
        self.failed = False
        self.error = ""
        self.connected = False      # receiving input

    def stop(self):
        self.stop_event.set()

    def note(self, text):
        self.log("guitar %d (%s): %s" % (self.slot, self.port, text))

    def run(self):
        link = guitar = None
        try:
            link = self.link_factory(self.dev, self.log)
            self.note("took receiver over from driver '%s'" % link.taken_from)
            guitar = self.guitar_factory(self.slot, self.log)
            self.note("virtual PS4 guitar is %s" % guitar.node)
            self._run(link, guitar)
        except OSError as e:
            if e.errno in USB_GONE:
                self.note("receiver gone (guitar switched off or unplugged)")
            else:
                self.failed, self.error = True, str(e)
                self.note("error: %s" % e)
        except Exception as e:  # keep the service alive whatever happens
            self.failed, self.error = True, str(e)
            self.note("error: %s" % e)
        finally:
            if guitar:
                guitar.close()
            if link:
                link.close()

    def _run(self, link, guitar):
        session = GipSession(link, self.trace)
        auth = GipAuth(lambda pkt, ack: session.send(GIP_AUTH, pkt, ack=ack), self.note)
        counter = 0
        attempt = 0
        guitar.send(report_for(self.state, counter, self.opts))

        def begin(how):
            nonlocal deadline
            session.out_chunk = None          # forget half-sent messages from a failed try
            session.in_chunks.clear()
            self.phase = "handshake"
            if how == "reset-auth":
                session.send(GIP_AUTH, bytes([0x01, 0x01]))       # control: reset
            if how == "power-reset":
                self.phase = "waiting for announce"
                session.send(GIP_POWER, bytes([PWR_RESET]))
                deadline = time.monotonic() + 4
                return
            if how == "identify":
                self.phase = "identify"
                session.send(GIP_IDENTIFY, b"")
                deadline = time.monotonic() + 4
                return
            session.send(GIP_POWER, bytes([PWR_ON]))
            auth.start()
            deadline = time.monotonic() + 4

        strategies = ["plain", "reset-auth", "power-reset", "identify"]
        deadline = 0.0
        begin("plain")
        while not self.stop_event.is_set():
            raw = link.read(50)
            now = time.monotonic()
            if raw is None:
                if not auth.done and not self.connected and now > deadline:
                    attempt += 1
                    how = strategies[attempt % len(strategies)]
                    self.note("no progress, retrying (%s)" % how)
                    begin(how)
                continue
            if not auth.done and not self.connected:
                deadline = max(deadline, now + 2)   # the guitar is talking: give it time
            for cmd, opts, payload in session.receive(raw):
                if cmd == GIP_ANNOUNCE:
                    self.note("guitar announced itself, identifying")
                    self.phase = "identify"
                    session.send(GIP_IDENTIFY, b"")
                    deadline = now + 4
                elif cmd == GIP_IDENTIFY:
                    self.note("identified (%d bytes), starting handshake" % len(payload))
                    begin("plain")
                elif cmd == GIP_AUTH:
                    auth.handle(payload)
                    if auth.done:
                        self.phase = "ready"
                    elif auth.error:
                        deadline = now        # retry right away
                    else:
                        deadline = now + 4
                elif cmd == GIP_VIRTUAL_KEY and len(payload) >= 2 and payload[1] == 0x5B:
                    self.guide = bool(payload[0])
                    counter += 1
                    self.state.keys.discard(BTN_MODE)
                    if self.guide:
                        self.state.keys.add(BTN_MODE)
                    guitar.send(report_for(self.state, counter, self.opts))
                elif cmd == GIP_INPUT and not opts & OPT_INTERNAL:
                    if not self.connected:
                        self.connected = True
                        self.phase = "ready"
                        self.note("receiving input - the guitar works")
                    self.inputs += 1
                    self.state.set_gip_input(payload, self.guide)
                    counter += 1
                    guitar.send(report_for(self.state, counter, self.opts))
                elif cmd == GIP_STATUS and payload and not payload[0] & 0x80:
                    self.note("guitar reports it disconnected")


# ------------------------------------------------------------- own bridge ----


class Trace:
    """Writes every USB packet to a file, for troubleshooting."""

    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        self.start = time.monotonic()
        self.f = open(path, "w")
        self.lines = 0

    def for_guitar(self, slot):
        def write(text):
            with self.lock:
                if self.lines < 20000:
                    self.f.write("%8.3f g%d %s\n" % (time.monotonic() - self.start, slot, text))
                    self.lines += 1
                    self.f.flush()
        return write

    def close(self):
        self.f.close()


def run_own(opts, log, show=False, test_seconds=0, trace=None,
            receiver_factory=OwnReceiver, scan=scan_receivers):
    """Bridge that runs the guitar protocol itself (default)."""
    stop = threading.Event()

    def on_signal(signum, frame):
        stop.set()

    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, on_signal)

    log("riff_bridge %s started, kernel %s. Switch your Xbox Riffmaster guitars on." % (
        VERSION, os.uname().release))
    receivers = {}
    retry_after = {}
    over_limit = set()
    last_seen = {}
    drawn = 0
    next_scan = 0.0
    ends = time.monotonic() + test_seconds if test_seconds else None
    if show:
        log.capture = True
        print("Live view. Press Ctrl+C to stop.\n")
    try:
        while not stop.is_set():
            now = time.monotonic()
            if ends and now > ends:
                break
            if now >= next_scan:
                next_scan = now + 0.25
                for dev, r in list(receivers.items()):
                    if not r.is_alive():
                        del receivers[dev]
                        if r.failed:
                            retry_after[dev] = now + 3
                for dev in scan():
                    if dev in receivers or retry_after.get(dev, 0) > now:
                        continue
                    used = {r.slot for r in receivers.values()}
                    slot = next(n for n in range(1, 100) if n not in used)
                    if slot > opts.max_guitars:
                        if dev not in over_limit:
                            over_limit.add(dev)
                            log("receiver %s ignored: already using %d guitars" % (
                                os.path.basename(dev), opts.max_guitars))
                        continue
                    r = receiver_factory(dev, slot, opts, log,
                                         trace=trace.for_guitar(slot) if trace else None)
                    receivers[dev] = r
                    r.start()
            if test_seconds:
                for r in receivers.values():
                    if r.connected:
                        line = describe(r.state)
                        if last_seen.get(r.slot) != line:
                            last_seen[r.slot] = line
                            log("guitar %d: %s" % (r.slot, line))
                stop.wait(0.05)
            elif show:
                lines = []
                for r in sorted(receivers.values(), key=lambda r: r.slot):
                    if r.connected:
                        lines.append("Guitar %d: %s" % (r.slot, describe(r.state)))
                        lines.append("   receiver %s, pickup %d, %d reports" % (
                            r.port, r.state.pickup, r.inputs))
                    else:
                        lines.append("Guitar %d: receiver %s - %s" % (r.slot, r.port, r.phase))
                if not receivers:
                    lines.append("No guitar yet. Switch your Xbox Riffmaster on (its receiver "
                                 "only appears while the guitar is on).")
                lines.append("")
                lines.extend(log.lines)
                out = "\x1b[%dA" % drawn if drawn else ""
                out += "".join("\x1b[2K%s\n" % line[:160] for line in lines) + "\x1b[J"
                sys.stdout.write(out)
                sys.stdout.flush()
                drawn = len(lines)
                stop.wait(0.1)
            else:
                stop.wait(max(next_scan - time.monotonic(), 0.05))
    finally:
        for r in receivers.values():
            r.stop()
        for r in receivers.values():
            r.join(timeout=3)
        log.capture = False
        log("riff_bridge stopped")


# ----------------------------------------------------------------- mirror ----


class Mirror(threading.Thread):
    """Reads one guitar's input device and drives one virtual guitar."""

    def __init__(self, inp, slot, opts, log, guitar_factory=VirtualGuitar, grab=True):
        super().__init__(daemon=True)
        self.inp = inp
        self.slot = slot
        self.port = os.path.basename(inp.receiver or inp.node)
        self.opts = opts
        self.log = log
        self.guitar_factory = guitar_factory
        self.grab = grab
        self.stop_event = threading.Event()
        self.state = GuitarState(inp.mode, opts.swap_whammy_tilt)
        self.grabbed = False
        self.failed = False
        self.error = ""

    def stop(self):
        self.stop_event.set()

    def _sync(self, fd):
        """Read the device's current state (at start and after dropped events)."""
        st = self.state
        try:
            buf = bytearray(96)
            fcntl.ioctl(fd, EVIOCGKEY_96, buf, True)
            st.keys.clear()
            st.upper = st.lower = 0
            for code in self.inp.keys:
                if code < 768 and buf[code // 8] & (1 << (code % 8)):
                    st.key(code, True)
            for code in self.inp.abs:
                info = bytearray(24)
                fcntl.ioctl(fd, EVIOCGABS(code), info, True)
                value, lo, hi = struct.unpack_from("iii", info)
                st.set_range(code, lo, hi)
                st.axis(code, value)
        except OSError:
            pass

    def run(self):
        name = "guitar %d (%s)" % (self.slot, self.port)
        fd = None
        guitar = None
        try:
            fd = os.open(self.inp.node, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
            if self.grab:
                try:
                    fcntl.ioctl(fd, EVIOCGRAB, 1)
                    self.grabbed = True
                except OSError as e:
                    self.log("%s: could not take exclusive access (%s), continuing" % (name, e))
            self._sync(fd)
            guitar = self.guitar_factory(self.slot, self.log)
            self.log("%s: connected, mirrored as virtual PS4 guitar %s" % (name, guitar.node))
            counter = 0
            guitar.send(report_for(self.state, counter, self.opts))
            dropped = False
            while not self.stop_event.is_set():
                ready, _, _ = select.select([fd], [], [], 0.25)
                if not ready:
                    continue
                try:
                    data = os.read(fd, EVENT.size * 64)
                except BlockingIOError:
                    continue
                if not data:
                    break
                changed = False
                for off in range(0, len(data) - EVENT.size + 1, EVENT.size):
                    _, _, etype, code, value = EVENT.unpack_from(data, off)
                    if etype == EV_SYN:
                        if code == SYN_DROPPED:
                            dropped = True
                        elif code == SYN_REPORT:
                            if dropped:
                                self._sync(fd)
                                dropped = False
                            changed = True
                    elif dropped:
                        continue
                    elif etype == EV_KEY:
                        self.state.key(code, value != 0)
                    elif etype == EV_ABS:
                        self.state.axis(code, value)
                if changed:
                    counter += 1
                    guitar.send(report_for(self.state, counter, self.opts))
        except OSError as e:
            if e.errno not in (errno.ENODEV, errno.ENOENT):
                self.failed = True
                self.error = str(e)
                self.log("%s: error: %s" % (name, e))
        except Exception as e:  # keep the service alive whatever happens
            self.failed = True
            self.error = str(e)
            self.log("%s: error: %s" % (name, e))
        finally:
            if guitar:
                guitar.close()
                self.log("%s: disconnected" % name)
            if fd is not None:
                os.close(fd)


# ----------------------------------------------------------------- bridge ----


def run_bridge(opts, log, show=False, mirror_factory=Mirror,
               scan_receivers_fn=scan_receivers, scan_inputs_fn=scan_guitar_inputs):
    stop = threading.Event()

    def on_signal(signum, frame):
        stop.set()

    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, on_signal)

    log("riff_bridge %s started, kernel %s. Waiting for Xbox Riffmaster guitars." % (
        VERSION, os.uname().release))
    have_driver = os.path.isdir(os.path.join(SYSFS_USB_DRIVERS, GIP_DRIVER))
    if not have_driver:
        log("note: this system has no %s driver; guitars may not appear" % GIP_DRIVER)
    known = set()              # receivers seen
    mirrors = {}               # input sysfs path -> Mirror
    last_slot = {}             # receiver (or input) -> slot it had, to keep numbers stable
    retry_after = {}
    repaired = {}              # receiver path -> (attempts, last attempt time)
    problems = {}              # input sysfs path -> (slot, error)
    over_limit = set()
    receivers = []
    drawn = 0
    next_scan = 0.0
    if show:
        log.capture = True
        print("Live view. Press Ctrl+C to stop.\n")
    try:
        while not stop.is_set():
            now = time.monotonic()
            if now >= next_scan:
                next_scan = now + 1.0
                receivers = scan_receivers_fn()
                for dev in list(known):
                    if dev not in receivers:
                        log("receiver %s unplugged (or its guitar switched off)" % os.path.basename(dev))
                        known.discard(dev)
                        repaired.pop(dev, None)
                inputs = scan_inputs_fn()
                for dev in receivers:
                    if dev not in known:
                        known.add(dev)
                        log("receiver %s found" % os.path.basename(dev))
                    # Repair receivers an older version took away from the driver: at
                    # most twice per plug-in, 20 s apart, only while no guitar shows up.
                    attempts, last = repaired.get(dev, (0, -1e9))
                    if (have_driver and attempts < 2 and last + 20 < now and needs_repair(dev)
                            and not any(i.receiver == dev for i in inputs)):
                        repaired[dev] = (attempts + 1, now)
                        log("receiver %s: reconnecting it to the %s driver" % (
                            os.path.basename(dev), GIP_DRIVER))
                        try:
                            reconnect_receiver(dev)
                        except OSError as e:
                            log("receiver %s: reconnect failed (%s) - unplug it and plug it "
                                "back in" % (os.path.basename(dev), e))
                present = {i.sysfs for i in inputs}
                for key in list(problems):
                    if key not in present:
                        del problems[key]
                for key, m in list(mirrors.items()):
                    if not m.is_alive():
                        del mirrors[key]
                        last_slot[m.inp.receiver or key] = m.slot
                        if m.failed:
                            retry_after[key] = now + 5
                            problems[key] = (m.slot, m.error)
                for inp in inputs:
                    if inp.sysfs in mirrors or retry_after.get(inp.sysfs, 0) > now:
                        continue
                    used = {m.slot for m in mirrors.values()}
                    slot = last_slot.get(inp.receiver or inp.sysfs)
                    if slot is None or slot in used:
                        slot = next(s for s in range(1, 100) if s not in used)
                    if slot > opts.max_guitars:
                        if inp.sysfs not in over_limit:
                            over_limit.add(inp.sysfs)
                            log("%s ignored: already using %d guitars" % (
                                os.path.basename(inp.node), opts.max_guitars))
                        continue
                    m = mirror_factory(inp, slot, opts, log)
                    mirrors[inp.sysfs] = m
                    problems.pop(inp.sysfs, None)
                    m.start()
            if show:
                lines = []
                for m in sorted(mirrors.values(), key=lambda m: m.slot):
                    lines.append("Guitar %d: %s" % (m.slot, describe(m.state)))
                    held = [KEY_NAMES.get(c, "%x" % c) for c in sorted(m.state.keys)]
                    lines.append("   %s, %s, input %s%s, pressed: %s" % (
                        "receiver " + os.path.basename(m.inp.receiver) if m.inp.receiver
                        else "receiver ?", m.inp.mode, os.path.basename(m.inp.node),
                        " (exclusive)" if m.grabbed else "", " ".join(held) or "-"))
                for key, (slot, err) in sorted(problems.items()):
                    if key not in mirrors:
                        lines.append("Guitar %d: PROBLEM: %s (retrying)" % (slot, err))
                waiting = len(receivers) - len(mirrors)
                if waiting > 0:
                    lines.append("%d receiver(s) found without a guitar input yet - wait a few "
                                 "seconds after switching the guitar on" % waiting)
                if not receivers and not mirrors:
                    lines.append("No guitar yet. Switch your Xbox Riffmaster on (its receiver "
                                 "only appears while the guitar is on).")
                lines.append("")
                lines.extend(log.lines)
                out = "\x1b[%dA" % drawn if drawn else ""
                out += "".join("\x1b[2K%s\n" % line for line in lines) + "\x1b[J"
                sys.stdout.write(out)
                sys.stdout.flush()
                drawn = len(lines)
                stop.wait(0.1)
            else:
                stop.wait(max(next_scan - time.monotonic(), 0.05))
    finally:
        for m in mirrors.values():
            m.stop()
        for m in mirrors.values():
            m.join(timeout=3)
        log.capture = False
        log("riff_bridge stopped")


# --------------------------------------------------------------- commands ----


def need_root():
    if os.geteuid() != 0:
        print("Please run this with sudo, e.g.:  sudo python3 %s %s" % (
            sys.argv[0], " ".join(sys.argv[1:])))
        sys.exit(1)


def systemctl(*args):
    return subprocess.run(["systemctl", *args], capture_output=True, text=True, check=False)


def service_active():
    return systemctl("is-active", SERVICE).stdout.strip() == "active"


def installed_version():
    try:
        with open(INSTALL_PATH) as f:
            m = re.search(r'^VERSION = "(\d+)"', f.read(), re.M)
        return m.group(1) if m else "1"
    except OSError:
        return None


def pause_service():
    """Stop the background service while we use the guitars here. Returns
    whether to start it again afterwards (not for outdated versions, which
    would take the receivers away from the driver again)."""
    if not service_active():
        return False
    systemctl("stop", SERVICE)
    if installed_version() != VERSION:
        print("An older riff_bridge is installed; it stays stopped. Run 'install' with this "
              "file to update it.")
        return False
    print("(background service paused)")
    return True


def resume_service(was_active):
    if was_active:
        systemctl("start", SERVICE)
        print("(background service started again)")


def cmd_install(opts):
    need_root()
    if not os.path.exists(UHID_PATH):
        print("/dev/uhid is missing, the bridge can't create virtual guitars here.")
        return 1
    systemctl("stop", SERVICE)
    os.makedirs(INSTALL_DIR, exist_ok=True)
    src = os.path.abspath(__file__)
    if src != INSTALL_PATH:
        shutil.copyfile(src, INSTALL_PATH)
    os.chmod(INSTALL_PATH, 0o755)

    with open(RULE_PATH, "w") as f:
        f.write("# riff_bridge: let games read the virtual PS4 Riffmaster guitars.\n")
        f.write('KERNEL=="hidraw*", KERNELS=="*:%04X:%04X.*", TAG+="uaccess"\n' % (PS4_VID, PS4_PID))
    if os.path.exists(PROBE_RULE_PATH):
        os.remove(PROBE_RULE_PATH)
    subprocess.run(["udevadm", "control", "--reload-rules"], check=False)

    flags = "--tilt-gain %g --max-guitars %d" % (opts.tilt_gain, opts.max_guitars)
    if opts.swap_whammy_tilt:
        flags += " --swap-whammy-tilt"
    if opts.solo_as_frets:
        flags += " --solo-as-frets"
    if opts.swap_blue_yellow:
        flags += " --swap-blue-yellow"
    if opts.kernel_driver:
        flags += " --kernel-driver"
    with open(SERVICE_PATH, "w") as f:
        f.write("[Unit]\n"
                "Description=Riffmaster bridge: Xbox Riffmaster as PS4 Riffmaster for Stage Tour\n"
                "After=systemd-udevd.service\n\n"
                "[Service]\n"
                "ExecStart=/usr/bin/python3 -I %s run %s\n"
                "Restart=always\n"
                "RestartSec=2\n\n"
                "[Install]\n"
                "WantedBy=multi-user.target\n" % (INSTALL_PATH, flags))
    systemctl("daemon-reload")
    systemctl("enable", SERVICE)
    systemctl("restart", SERVICE)
    time.sleep(4)
    print("Installed version %s. It now starts automatically, also in Game Mode." % VERSION)
    print("Settings: %s" % flags)
    return cmd_status(opts)


def cmd_uninstall(opts):
    need_root()
    systemctl("disable", "--now", SERVICE)
    for path in (SERVICE_PATH, RULE_PATH, PROBE_RULE_PATH):
        if os.path.exists(path):
            os.remove(path)
    shutil.rmtree(INSTALL_DIR, ignore_errors=True)
    systemctl("daemon-reload")
    subprocess.run(["udevadm", "control", "--reload-rules"], check=False)
    print("Removed. Nothing from riff_bridge is left on the system.")
    return 0


def open_files():
    """Device node -> names of the programs that have it open."""
    users = collections.defaultdict(set)
    for fd_dir in glob.glob("/proc/[0-9]*/fd"):
        pid = fd_dir.split("/")[2]
        try:
            for fd in os.listdir(fd_dir):
                target = os.readlink(os.path.join(fd_dir, fd))
                if target.startswith("/dev/hidraw") or target.startswith("/dev/input/"):
                    users[target].add(read_attr("/proc/" + pid, "comm"))
        except OSError:
            continue
    return users


def describe_virtual_guitars():
    """How Linux presents each virtual guitar, and which programs use it."""
    users = open_files()
    lines = []
    for path in sorted(glob.glob(os.path.join(SYSFS_HIDRAW, "hidraw*"))):
        dev = os.path.join(path, "device")
        info = dict(l.split("=", 1) for l in read_attr(dev, "uevent").split("\n") if "=" in l)
        if not info.get("HID_PHYS", "").startswith("riffbridge-"):
            continue
        node = "/dev/" + os.path.basename(path)
        bus = {"0003": "usb", "0005": "bluetooth"}.get(info.get("HID_ID", "")[:4], info.get("HID_ID", "?"))
        lines.append("Virtual guitar %s: %s, bus %s, driver %s, used by: %s" % (
            info["HID_PHYS"][len("riffbridge-"):], os.path.basename(node), bus, driver_of(dev),
            ", ".join(sorted(users.get(node, ()))) or "nobody"))
        for inp in sorted(glob.glob(os.path.join(dev, "input", "input*"))):
            for ev in sorted(glob.glob(os.path.join(inp, "event*"))):
                evnode = "/dev/input/" + os.path.basename(ev)
                keys = parse_caps(read_attr(inp, "capabilities/key") or "0")
                absb = parse_caps(read_attr(inp, "capabilities/abs") or "0")
                lines.append("   input %s \"%s\" used by: %s" % (
                    os.path.basename(ev), read_attr(inp, "name"),
                    ", ".join(sorted(users.get(evnode, ()))) or "nobody"))
                lines.append("     %s" % describe_caps(keys, absb))
    return lines or ["Virtual guitars: none (switch a guitar on first)"]


def cmd_status(opts):
    ver = installed_version()
    print("Service: %s" % ("running" if service_active() else "NOT running") +
          (", installed version %s" % ver if ver else ", not installed"))
    devs = scan_receivers()
    inputs = scan_guitar_inputs(devs)
    if not devs:
        print("Receivers: none found (they only appear while their guitar is on)")
    for dev in devs:
        print("Receiver %s: drivers %s" % (os.path.basename(dev), ", ".join(
            d for _, d in receiver_interfaces(dev))))
    for i in inputs:
        print("Guitar input %s (%s), receiver %s" % (
            os.path.basename(i.node), i.mode,
            os.path.basename(i.receiver) if i.receiver else "?"))
    for line in describe_virtual_guitars():
        print(line)
    if ver:
        print("Recent log:")
        out = subprocess.run(["journalctl", "-u", SERVICE, "-n", "12", "--no-pager", "-o", "cat"],
                             capture_output=True, text=True, check=False).stdout
        for line in out.strip().splitlines():
            print("  " + line)
    return 0


def kernel_log():
    out = subprocess.run(["dmesg"], capture_output=True, text=True, check=False).stdout
    return out.splitlines()


def gip_bus_devices():
    """Devices on the xbox-gip driver's own bus, if it has one."""
    out = []
    for bus in glob.glob("/sys/bus/*gip*/devices/*"):
        uevent = read_attr(bus, "uevent").replace("\n", " ")
        out.append("%s driver %s %s" % (os.path.basename(bus), driver_of(bus), uevent[:90]))
    return out


def related_inputs():
    """Every input device that could be a guitar: below a receiver, PDP
    vendor id, or a telling name."""
    lines = []
    for inp in sorted(glob.glob(os.path.join(SYSFS_INPUT, "input*"))):
        name = read_attr(inp, "name")
        vendor, product = read_attr(inp, "id/vendor"), read_attr(inp, "id/product")
        below = receiver_of(inp)
        if not (below or vendor == "%04x" % XBOX_VID
                or re.search(r"pdp|riff|xbox|gip|guitar", name, re.I)):
            continue
        events = [os.path.basename(e) for e in glob.glob(os.path.join(inp, "event*"))]
        keys = parse_caps(read_attr(inp, "capabilities/key") or "0")
        absb = parse_caps(read_attr(inp, "capabilities/abs") or "0")
        tail = "/".join(os.path.realpath(inp).split("/")[-5:])
        lines.append("  %s %s \"%s\" id %s:%s %s" % (
            os.path.basename(inp), ",".join(events) or "no-event-node", name, vendor, product,
            "below receiver " + os.path.basename(below) if below else "path .../" + tail))
        lines.append("    %s" % describe_caps(keys, absb))
    return lines


def watch_guitar_connection(seconds):
    """Let the user switch the guitars on while we record what the kernel
    and the driver do."""
    before = len(kernel_log())
    inputs_before = set(glob.glob(os.path.join(SYSFS_INPUT, "input*")))
    print(">>> Switch the guitars ON now (hold the Xbox button) and press a few frets "
          "once they're connected. Watching for %d s..." % seconds)
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        left = int(end - time.monotonic())
        print("\r    %2d s left " % left, end="", flush=True)
        time.sleep(0.5)
    print()
    new_inputs = set(glob.glob(os.path.join(SYSFS_INPUT, "input*"))) - inputs_before
    log = kernel_log()[before:]
    pattern = re.compile(r"gip|xbox|0e6f|pdp|riff|input|hid|usb (\d+-[\d.]+)", re.I)
    shown = [l for l in log if pattern.search(l)]
    print("Kernel messages while watching (%d of %d):" % (min(len(shown), 25), len(log)))
    for line in shown[-25:]:
        print("  " + line[:150])
    print("New input devices: %s" % (" ".join(os.path.basename(p) for p in sorted(new_inputs))
                                     or "none"))
    bus = gip_bus_devices()
    print("GIP bus devices: %s" % ("" if bus else "none"))
    for line in bus:
        print("  " + line)
    lines = related_inputs()
    print("Input devices that could be a guitar: %s" % ("" if lines else "none"))
    for line in lines:
        print(line)


def cmd_diag(opts):
    """Report how each receiver is set up and what its guitar sends."""
    need_root()
    print("riff_bridge %s diag   kernel %s   /dev/uhid %s   %s driver %s" % (
        VERSION, os.uname().release, "ok" if os.path.exists(UHID_PATH) else "MISSING",
        GIP_DRIVER, "present" if os.path.isdir(os.path.join(SYSFS_USB_DRIVERS, GIP_DRIVER))
        else "MISSING"))
    was_active = pause_service()
    try:
        def pdp_devices(title):
            found = scan_vendor_devices()
            print("%s: %s" % (title, "" if found else "none"))
            for d, p, n in found:
                print("  %s 0e6f:%s \"%s\"" % (os.path.basename(d), p, n))

        pdp_devices("PDP USB devices now")
        if opts.wait > 0:
            watch_guitar_connection(opts.wait)
            pdp_devices("PDP USB devices after watching")
        devs = scan_receivers()
        if not devs:
            print("No Xbox Riffmaster receiver (0e6f:0248) found.")
        repaired = False
        for dev in devs:
            if needs_repair(dev):
                print("%s: main interface has no driver, reconnecting it" % os.path.basename(dev))
                try:
                    reconnect_receiver(dev)
                    repaired = True
                except OSError as e:
                    print("  reconnect failed: %s - unplug it and plug it back in" % e)
        if repaired:
            time.sleep(4)
            devs = scan_receivers()
        for dev in devs:
            print("%s  \"%s\"  serial %s  drivers: %s" % (
                os.path.basename(dev), read_attr(dev, "product"), read_attr(dev, "serial"),
                ", ".join(d for _, d in receiver_interfaces(dev))))
        params = sorted(glob.glob("/sys/module/xbox_gip/parameters/*"))
        if params:
            print("xbox_gip settings: " + "  ".join(
                "%s=%s" % (os.path.basename(p), read_attr(p, "")) for p in params))
        inputs = scan_guitar_inputs(devs)
        if not inputs:
            print("No guitar input device found - were the guitars on?")
        for inp in inputs:
            print("%s \"%s\" mode %s, receiver %s, phys \"%s\" uniq \"%s\"" % (
                os.path.basename(inp.node), inp.name, inp.mode,
                os.path.basename(inp.receiver) if inp.receiver else "?",
                read_attr(inp.sysfs, "phys"), read_attr(inp.sysfs, "uniq")))
            print("  %s" % describe_caps(inp.keys, inp.abs))
            try:
                fd = os.open(inp.node, os.O_RDONLY | os.O_NONBLOCK)
            except OSError as e:
                print("  open failed: %s" % e)
                continue
            try:
                try:
                    fcntl.ioctl(fd, EVIOCGRAB, 1)
                    grab = "ok"
                except OSError as e:
                    grab = "FAILED (%s)" % e
                print("  exclusive access: %s" % grab)
                print("  >>> THIS guitar now: press frets, strum, push the whammy, tilt. "
                      "Listening 10 s...")
                seen = collections.OrderedDict()
                count = 0
                end = time.monotonic() + 10
                while time.monotonic() < end:
                    ready, _, _ = select.select([fd], [], [], 0.2)
                    if not ready:
                        continue
                    try:
                        data = os.read(fd, EVENT.size * 64)
                    except BlockingIOError:
                        continue
                    for off in range(0, len(data) - EVENT.size + 1, EVENT.size):
                        _, _, etype, code, value = EVENT.unpack_from(data, off)
                        if etype == EV_KEY and value:
                            count += 1
                            seen[KEY_NAMES.get(code, "key%x" % code)] = 1
                        elif etype == EV_ABS:
                            count += 1
                            n = ABS_NAMES.get(code, "abs%x" % code)
                            lo, hi = seen.get(n, (value, value))
                            seen[n] = (min(lo, value), max(hi, value))
                if not seen:
                    print("  NOTHING received from this guitar")
                else:
                    print("  %d events: " % count + "  ".join(
                        k if v == 1 else "%s %d..%d" % (k, v[0], v[1]) for k, v in seen.items()))
            finally:
                os.close(fd)
    finally:
        resume_service(was_active)
    return 0


def cmd_run(opts, show=False):
    need_root()
    if not os.path.exists(UHID_PATH):
        print("/dev/uhid is missing, the bridge can't create virtual guitars here.")
        return 1
    was_active = pause_service() if show else False
    try:
        if opts.kernel_driver:
            run_bridge(opts, Log(), show=show)
        else:
            run_own(opts, Log(), show=show)
    finally:
        resume_service(was_active)
    return 0


def trace_path():
    user = os.environ.get("SUDO_USER") or "deck"
    home = os.path.expanduser("~" + user)
    return os.path.join(home if os.path.isdir(home) else "/tmp", "riff_trace.txt")


def cmd_test(opts):
    """Run the bridge for a while with step-by-step messages and a full USB
    trace written to a file."""
    need_root()
    if not os.path.exists(UHID_PATH):
        print("/dev/uhid is missing, the bridge can't create virtual guitars here.")
        return 1
    was_active = pause_service()
    path = trace_path()
    trace = Trace(path)
    print(">>> Switch the guitars ON now. Once a guitar says 'the guitar works', press frets,")
    print(">>> strum, push the whammy and tilt. Runs %d s (Ctrl+C stops early)." % opts.seconds)
    try:
        run_own(opts, Log(), test_seconds=opts.seconds, trace=trace)
    finally:
        trace.close()
        try:
            user = os.environ.get("SUDO_USER")
            if user:
                shutil.chown(path, user, user)
        except (OSError, LookupError):
            pass
        print("Full USB trace saved to %s" % path)
        resume_service(was_active)
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", nargs="?", default="run",
                        choices=["install", "uninstall", "status", "show", "test", "diag", "run"])
    parser.add_argument("--tilt-gain", type=float, default=1.0)
    parser.add_argument("--swap-whammy-tilt", action="store_true")
    parser.add_argument("--swap-blue-yellow", action="store_true",
                        help="swap the blue and yellow frets (workaround if a game reads them reversed)")
    parser.add_argument("--solo-as-frets", action="store_true",
                        help="solo frets act as the normal frets (for games without solo frets)")
    parser.add_argument("--max-guitars", type=int, default=4)
    parser.add_argument("--wait", type=int, default=30,
                        help="diag: seconds to watch while you switch the guitars on")
    parser.add_argument("--seconds", type=int, default=60, help="test: how long to run")
    parser.add_argument("--kernel-driver", action="store_true",
                        help="use the kernel driver's guitar devices instead of talking "
                             "to the receivers directly")
    opts = parser.parse_args(argv)
    commands = {"install": cmd_install, "uninstall": cmd_uninstall,
                "status": cmd_status, "diag": cmd_diag, "test": cmd_test}
    if opts.command in commands:
        return commands[opts.command](opts)
    return cmd_run(opts, show=(opts.command == "show"))


if __name__ == "__main__":
    sys.exit(main())
