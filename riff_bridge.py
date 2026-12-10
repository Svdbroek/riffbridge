#!/usr/bin/env python3
"""riff_bridge.py - play Stage Tour on a Steam Deck (or any Linux PC) with
Xbox PDP Riffmaster guitars.

Stage Tour's Linux build does not recognise the Xbox Riffmaster, but it does
accept the PlayStation 4 Riffmaster. SteamOS's xbox-gip driver turns each
Xbox Riffmaster into an input device; this program reads those devices and
mirrors every guitar as a virtual "PDP RiffMaster Guitar for PS4" (0e6f:024a):
both fret rows, strum, whammy, tilt, joystick, Start, Select and the Xbox
button. Every guitar gets its own virtual guitar, so two (or more) guitars
work at the same time. Guitars can be switched on and off while it runs.

Commands (all need sudo):
  install     copy to /etc/riffbridge, add a udev rule and a background
              service that starts on boot, and start it
  uninstall   stop and remove everything install added
  status      is the service running, which receivers and guitars are found
  show        live view of what each guitar sends (pauses the service)
  diag        report how each receiver is set up and what its guitar sends
  run         run the bridge in this window (what the service runs)

Options for install, run and show:
  --tilt-gain X          multiply tilt, e.g. 1.5 if Star Power is hard to trigger
  --swap-whammy-tilt     use if pushing the whammy moves "tilt" in the live view
  --max-guitars N        how many guitars to use at most (default 4)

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

VERSION = "6"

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


def ps4_report(st, counter, tilt_gain=1.0):
    """GuitarState -> PS4 Riffmaster input report (ID 1, 64 bytes).

    Bytes: 1-2 joystick, 5 hat (strum) + face buttons, 6 L1 share options L3,
    7 PS + counter, 44 whammy, 45 tilt, 46 upper frets, 47 lower (solo)
    frets."""
    upper, lower = st.upper & 0x1F, st.lower & 0x1F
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
    r[35] = r[39] = 0x80                   # touchpad: no finger on it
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
    0xC0,
])


def find_hidraw(phys):
    for path in sorted(glob.glob(os.path.join(SYSFS_HIDRAW, "hidraw*"))):
        if ("HID_PHYS=" + phys) in read_attr(os.path.join(path, "device"), "uevent").split("\n"):
            return os.path.basename(path)
    return None


class VirtualGuitar:
    """A virtual PS4 Riffmaster created through /dev/uhid."""

    def __init__(self, slot, log):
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
        header = struct.pack(CREATE2_HEADER, UHID_CREATE2, PS4_NAME, self.phys.encode(),
                             self.phys.encode(), len(PS4_DESCRIPTOR), bus,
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
                    req = struct.unpack_from("<I", data, 4)[0]
                    self._write(struct.pack("<IIHH", UHID_GET_REPORT_REPLY, req, errno.EIO, 0))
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
            guitar.send(ps4_report(self.state, counter, self.opts.tilt_gain))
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
                    guitar.send(ps4_report(self.state, counter, self.opts.tilt_gain))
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
    if ver:
        print("Recent log:")
        out = subprocess.run(["journalctl", "-u", SERVICE, "-n", "8", "--no-pager", "-o", "cat"],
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
        run_bridge(opts, Log(), show=show)
    finally:
        resume_service(was_active)
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", nargs="?", default="run",
                        choices=["install", "uninstall", "status", "show", "diag", "run"])
    parser.add_argument("--tilt-gain", type=float, default=1.0)
    parser.add_argument("--swap-whammy-tilt", action="store_true")
    parser.add_argument("--max-guitars", type=int, default=4)
    parser.add_argument("--wait", type=int, default=30,
                        help="diag: seconds to watch while you switch the guitars on")
    opts = parser.parse_args(argv)
    commands = {"install": cmd_install, "uninstall": cmd_uninstall,
                "status": cmd_status, "diag": cmd_diag}
    if opts.command in commands:
        return commands[opts.command](opts)
    return cmd_run(opts, show=(opts.command == "show"))


if __name__ == "__main__":
    sys.exit(main())
