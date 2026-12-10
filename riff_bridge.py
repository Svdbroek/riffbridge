#!/usr/bin/env python3
"""riff_bridge.py - play Stage Tour on a Steam Deck (or any Linux PC) with
Xbox PDP Riffmaster guitars.

Stage Tour's Linux build does not recognise the Xbox Riffmaster, but it does
accept the PlayStation 4 Riffmaster. This program reads each Xbox Riffmaster
receiver (USB 0e6f:0248) directly and mirrors it as a virtual
"PDP RiffMaster Guitar for PS4" (0e6f:024a): both fret rows, strum, whammy,
tilt, pickup switch, joystick, Start, Select and the Xbox button.
Every receiver that is plugged in gets its own virtual guitar, so two (or
more) guitars work at the same time. Receivers can be plugged and unplugged
while it runs.

Commands (all need sudo):
  install     copy to /etc/riffbridge, add a udev rule and a background
              service that starts on boot, and start it
  uninstall   stop and remove everything that install added
  status      show whether the service runs and its recent log
  show        live view of what each guitar sends (pauses the service)
  diag        report how each receiver is set up and whether its guitar answers
  run         run the bridge in this window (what the service runs)

Options for install, run and show:
  --tilt-gain X     multiply tilt, e.g. 1.5 if Star Power is hard to trigger
  --max-guitars N   how many receivers to use at most (default 4)
  --debug           also print raw USB packets (run/show)

Data formats are taken from the PlasticBand documentation
(github.com/TheNathannator/PlasticBand), the GIP handling follows the Linux
xpad and xone drivers.
"""

import argparse
import collections
import ctypes
import errno
import fcntl
import glob
import os
import select
import shutil
import signal
import struct
import subprocess
import sys
import threading
import time

VERSION = "2"

XBOX_VID, XBOX_PID = 0x0E6F, 0x0248   # Xbox Riffmaster receiver
PS4_VID, PS4_PID = 0x0E6F, 0x024A     # PS4 Riffmaster receiver (what we pretend to be)
PS4_NAME = b"PDP RiffMaster Guitar for PS4"
PS4_VERSION = 0x0101

INSTALL_DIR = "/etc/riffbridge"
INSTALL_PATH = os.path.join(INSTALL_DIR, "riff_bridge.py")
SERVICE = "riffbridge"
SERVICE_PATH = "/etc/systemd/system/riffbridge.service"
RULE_PATH = "/etc/udev/rules.d/70-riffbridge.rules"
PROBE_RULE_PATH = "/etc/udev/rules.d/70-riff-probe.rules"
SYSFS_USB = "/sys/bus/usb/devices"
SYSFS_HIDRAW = "/sys/class/hidraw"
UHID_PATH = "/dev/uhid"

# ---------------------------------------------------------------- logging ----


class Log:
    """Prints to stdout (the journal for the service) or keeps the last lines
    for the live view."""

    def __init__(self, debug=False):
        self.debug_enabled = debug
        self.capture = False
        self.lines = collections.deque(maxlen=5)
        self.lock = threading.Lock()

    def __call__(self, msg):
        line = "%s %s" % (time.strftime("%H:%M:%S"), msg)
        with self.lock:
            if self.capture:
                self.lines.append(line)
            else:
                print(line, flush=True)

    def debug(self, msg):
        if self.debug_enabled:
            self(msg)


# ------------------------------------------------------------------ sysfs ----


def read_attr(path, name):
    try:
        with open(os.path.join(path, name)) as f:
            return f.read().strip()
    except OSError:
        return ""


def driver_of(path):
    try:
        return os.path.basename(os.readlink(os.path.join(path, "driver")))
    except OSError:
        return "none"


def scan_receivers():
    """Sysfs paths of all Xbox Riffmaster receivers, in USB port order."""
    found = []
    for dev in sorted(glob.glob(os.path.join(SYSFS_USB, "*"))):
        if ":" in os.path.basename(dev):
            continue
        if (read_attr(dev, "idVendor") == "%04x" % XBOX_VID
                and read_attr(dev, "idProduct") == "%04x" % XBOX_PID):
            found.append(dev)
    return found


def scan_vendor_devices(vid=XBOX_VID):
    """[(sysfs path, product id, product name)] of all USB devices from PDP."""
    out = []
    for dev in sorted(glob.glob(os.path.join(SYSFS_USB, "*"))):
        if ":" not in os.path.basename(dev) and read_attr(dev, "idVendor") == "%04x" % vid:
            out.append((dev, read_attr(dev, "idProduct"), read_attr(dev, "product")))
    return out


EP_TYPES = {0: "ctrl", 1: "isoc", 2: "bulk", 3: "int"}


def parse_usb_descriptors(raw):
    """Interfaces (every alternate setting) from a device's raw 'descriptors'
    file: [{number, alt, cls, sub, proto, endpoints: [(addr, type, maxp)]}].
    Unlike the ep_* folders in sysfs this also covers alternate settings that
    are not active."""
    intfs = []
    i = 0
    while i + 2 <= len(raw):
        length, dtype = raw[i], raw[i + 1]
        if length < 2:
            break
        d = raw[i:i + length]
        if dtype == 0x04 and length >= 9:
            intfs.append({"number": d[2], "alt": d[3], "cls": d[5], "sub": d[6],
                          "proto": d[7], "endpoints": []})
        elif dtype == 0x05 and length >= 7 and intfs:
            intfs[-1]["endpoints"].append((d[2], d[3] & 0x03, d[4] | (d[5] << 8)))
        i += length
    return intfs


def read_descriptors(dev):
    try:
        with open(os.path.join(dev, "descriptors"), "rb") as f:
            return parse_usb_descriptors(f.read())
    except OSError:
        return []


def find_gip_interface(dev):
    """The receiver's GIP data interface: a vendor interface (in any alternate
    setting) with an IN and an OUT endpoint, interrupt or bulk. Returns a dict
    with path, number, alt, ep_in, ep_out, maxp and kind."""
    config = read_attr(dev, "bConfigurationValue") or "1"
    base = os.path.basename(dev)
    candidates = []
    for intf in read_descriptors(dev):
        if intf["cls"] != 0xFF:
            continue
        ins = [e for e in intf["endpoints"] if e[0] & 0x80 and e[1] in (2, 3)]
        outs = [e for e in intf["endpoints"] if not e[0] & 0x80 and e[1] in (2, 3)]
        if not ins or not outs:
            continue
        preferred = intf["sub"] == 0x47 and intf["proto"] == 0xD0
        candidates.append(((not preferred, intf["number"], intf["alt"]), {
            "path": os.path.join(dev, "%s:%s.%d" % (base, config, intf["number"])),
            "number": intf["number"], "alt": intf["alt"],
            "ep_in": ins[0][0], "ep_out": outs[0][0], "maxp": ins[0][2] or 64,
            "kind": "interrupt" if ins[0][1] == 3 else "bulk"}))
    if not candidates:
        raise RuntimeError("receiver has no usable USB interface (see: diag)")
    candidates.sort(key=lambda c: c[0])
    return candidates[0][1]


def usb_node(dev):
    return "/dev/bus/usb/%03d/%03d" % (int(read_attr(dev, "busnum") or 0),
                                       int(read_attr(dev, "devnum") or 0))


def usb_node_users(node):
    """Names of the programs that have a USB device node open."""
    users = set()
    for fd_dir in glob.glob("/proc/[0-9]*/fd"):
        try:
            for fd in os.listdir(fd_dir):
                if os.readlink(os.path.join(fd_dir, fd)) == node:
                    users.add(read_attr(os.path.dirname(fd_dir), "comm"))
        except OSError:
            continue
    return users


# -------------------------------------------------------------------- USB ----

USBDEVFS_BULK = 0xC0185502             # _IOWR('U', 2, struct usbdevfs_bulktransfer)
USBDEVFS_SETINTERFACE = 0x80085504     # _IOR('U', 4, struct usbdevfs_setinterface)
USBDEVFS_CLAIMINTERFACE = 0x8004550F   # _IOR('U', 15, unsigned int)
USBDEVFS_RELEASEINTERFACE = 0x80045510 # _IOR('U', 16, unsigned int)
USBDEVFS_CLEAR_HALT = 0x80045515       # _IOR('U', 21, unsigned int)
USBDEVFS_IOCTL = 0xC0105512            # _IOWR('U', 18, struct usbdevfs_ioctl)
USBDEVFS_DISCONNECT = 0x5516           # _IO('U', 22)

GONE_ERRORS = {errno.ENODEV, errno.ESHUTDOWN, errno.ENOENT, errno.EPROTO, errno.EIO}


class UsbLink:
    """Interrupt transfers on the receiver's GIP interface, through usbfs
    (no libraries needed)."""

    def __init__(self, dev, log):
        self.dev = dev
        self.log = log
        self.node = usb_node(dev)
        info = find_gip_interface(dev)
        self.intf, self.ifnum, self.alt = info["path"], info["number"], info["alt"]
        self.ep_in, self.ep_out, self.kind = info["ep_in"], info["ep_out"], info["kind"]
        self.fd = os.open(self.node, os.O_RDWR | os.O_CLOEXEC)
        try:
            self._claim()
            if self.alt:
                fcntl.ioctl(self.fd, USBDEVFS_SETINTERFACE, struct.pack("II", self.ifnum, self.alt))
        except BaseException:
            os.close(self.fd)
            raise
        self.rbuf = ctypes.create_string_buffer(max(64, info["maxp"]))
        self.wbuf = ctypes.create_string_buffer(64)

    def _detach(self):
        arg = struct.pack("iiQ", self.ifnum, USBDEVFS_DISCONNECT, 0)
        try:
            fcntl.ioctl(self.fd, USBDEVFS_IOCTL, arg)
        except OSError:
            pass

    def _claim(self):
        """Claim the GIP interface, taking it from a kernel driver if needed."""
        drv = driver_of(self.intf)
        if drv not in ("none", "usbfs"):
            self.log("receiver %s: detaching kernel driver %s" % (os.path.basename(self.dev), drv))
            self._detach()
        for attempt in range(3):
            try:
                fcntl.ioctl(self.fd, USBDEVFS_CLAIMINTERFACE, struct.pack("I", self.ifnum))
                return
            except OSError as e:
                if e.errno != errno.EBUSY or attempt == 2:
                    if e.errno == errno.EBUSY:
                        users = usb_node_users(self.node) - {"python3", "python"}
                        raise RuntimeError("receiver is in use by %s" % (
                            ", ".join(sorted(users)) or "a kernel driver")) from e
                    raise
                self._detach()          # someone took it back: take it over again
                time.sleep(0.2)

    def _xfer(self, ep, buf, length, timeout_ms):
        arg = bytearray(struct.pack("<IIIxxxxQ", ep, length, timeout_ms, ctypes.addressof(buf)))
        return fcntl.ioctl(self.fd, USBDEVFS_BULK, arg, True)

    def read(self, timeout_ms):
        """One packet, or None on timeout."""
        try:
            n = self._xfer(self.ep_in, self.rbuf, len(self.rbuf), timeout_ms)
        except OSError as e:
            if e.errno == errno.ETIMEDOUT:
                return None
            if e.errno == errno.EPIPE:
                fcntl.ioctl(self.fd, USBDEVFS_CLEAR_HALT, struct.pack("I", self.ep_in))
                return None
            raise
        return self.rbuf.raw[:n]

    def write(self, data):
        ctypes.memmove(self.wbuf, bytes(data), len(data))
        self._xfer(self.ep_out, self.wbuf, len(data), 1000)

    def close(self):
        try:
            fcntl.ioctl(self.fd, USBDEVFS_RELEASEINTERFACE, struct.pack("I", self.ifnum))
        except OSError:
            pass
        os.close(self.fd)


# -------------------------------------------------------------------- GIP ----

GIP_ACK = 0x01
GIP_ANNOUNCE = 0x02
GIP_STATUS = 0x03
GIP_IDENTIFY = 0x04
GIP_POWER = 0x05
GIP_VIRTUAL_KEY = 0x07
GIP_LED = 0x0A
GIP_INPUT = 0x20

OPT_ACK = 0x10
OPT_INTERNAL = 0x20
OPT_CHUNK_START = 0x40
OPT_CHUNK = 0x80


def _varint(buf, i):
    value, shift = 0, 0
    while i < len(buf):
        b = buf[i]
        i += 1
        value |= (b & 0x7F) << shift
        if not b & 0x80:
            return value, i
        shift += 7
    return value, i


GipMessage = collections.namedtuple("GipMessage", "cmd opts seq length chunk_offset payload")


def parse_gip(buf):
    """Split one USB transfer into GIP messages."""
    msgs = []
    i = 0
    while i + 4 <= len(buf):
        cmd, opts, seq = buf[i], buf[i + 1], buf[i + 2]
        length, j = _varint(buf, i + 3)
        chunk_offset = 0
        if opts & OPT_CHUNK:
            chunk_offset, j = _varint(buf, j)
        if cmd == 0 and length == 0:
            break
        msgs.append(GipMessage(cmd, opts, seq, length, chunk_offset, bytes(buf[j:j + length])))
        i = j + length
    return msgs


def gip_ack(cmd, seq, received, remaining=0):
    """Acknowledgement, same layout as xpad/xone send."""
    return bytes([GIP_ACK, OPT_INTERNAL, seq, 0x09, 0x00, cmd, OPT_INTERNAL]) + \
        struct.pack("<HHH", received, 0, remaining)


# ------------------------------------------------------- report translation ----

_HAT = {(1, 0, 0, 0): 0, (1, 0, 0, 1): 1, (0, 0, 0, 1): 2, (0, 1, 0, 1): 3,
        (0, 1, 0, 0): 4, (0, 1, 1, 0): 5, (0, 0, 1, 0): 6, (1, 0, 1, 0): 7}


def _clamp(v):
    return 0 if v < 0 else 255 if v > 255 else v


def xbox_to_ps4(payload, guide, counter, tilt_gain=1.0):
    """Xbox Riffmaster input payload (GIP 0x20) -> PS4 Riffmaster report (ID 1).

    Xbox payload: 0 buttons (bit2 menu, bit3 view), 1 buttons (bit0-3 d-pad /
    strum, bit6 solo flag or stick click), 2 tilt, 3 whammy, 4 pickup (0x00-0x40),
    5 upper frets, 6 lower frets, 10-11 stick X, 12-13 stick Y (int16, +up).
    PS4 report: 1-2 stick, 5 hat + face buttons, 6 L1/share/options/L3,
    7 PS + counter, 43 pickup 0-4, 44 whammy, 45 tilt, 46 upper, 47 lower frets.
    """
    p = bytes(payload) + bytes(max(0, 14 - len(payload)))
    b0, b1 = p[0], p[1]
    upper, lower = p[5] & 0x1F, p[6] & 0x1F
    frets = upper | lower
    jx, jy = struct.unpack_from("<hh", p, 10)

    r = bytearray(64)
    r[0] = 0x01
    r[1] = _clamp((jx + 32768) >> 8)
    r[2] = _clamp((32768 - jy) >> 8)     # PS4: 0 is up
    r[3] = r[4] = 0x80

    up, down, left, right = b1 & 1, (b1 >> 1) & 1, (b1 >> 2) & 1, (b1 >> 3) & 1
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
    if b0 & 0x08:
        b6 |= 0x10     # View   -> Share
    if b0 & 0x04:
        b6 |= 0x20     # Menu   -> Options
    if lower or (b1 & 0x40):
        b6 |= 0x40     # solo frets / stick click -> L3
    r[6] = b6
    r[7] = (0x01 if guide else 0x00) | ((counter & 0x3F) << 2)
    r[35] = r[39] = 0x80                   # touchpad: no finger on it
    r[43] = min(p[4] >> 4, 4)
    r[44] = p[3]
    r[45] = _clamp(int(p[2] * tilt_gain))
    r[46] = upper
    r[47] = lower
    return bytes(r)


# ------------------------------------------------------------------- uhid ----

UHID_DESTROY = 1
UHID_OUTPUT = 6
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
        dev = os.path.join(path, "device")
        if ("HID_PHYS=" + phys) in read_attr(dev, "uevent").split("\n"):
            return os.path.basename(path)
    return None


class VirtualGuitar:
    """A virtual PS4 Riffmaster created through /dev/uhid."""

    def __init__(self, slot, log):
        self.slot = slot
        self.log = log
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


# --------------------------------------------------------------- receiver ----


class Receiver(threading.Thread):
    """Reads one Xbox Riffmaster receiver and drives one virtual guitar."""

    def __init__(self, dev, slot, opts, log, link_factory=UsbLink, guitar_factory=VirtualGuitar):
        super().__init__(daemon=True)
        self.dev = dev
        self.port = os.path.basename(dev)
        self.slot = slot
        self.opts = opts
        self.log = log
        self.link_factory = link_factory
        self.guitar_factory = guitar_factory
        self.stop_event = threading.Event()
        self.failed = False
        self.error = ""
        self.payload = b""
        self.guide = False
        self.connected = False
        self.out_seq = 0

    def stop(self):
        self.stop_event.set()

    def _next_seq(self):
        self.out_seq = self.out_seq % 255 + 1
        return self.out_seq

    def _power_on(self, link):
        link.write(bytes([GIP_POWER, OPT_INTERNAL, self._next_seq(), 0x01, 0x00]))
        link.write(bytes([GIP_LED, OPT_INTERNAL, self._next_seq(), 0x03, 0x00, 0x01, 0x14]))

    def run(self):
        link = guitar = None
        name = "guitar %d (receiver %s)" % (self.slot, self.port)
        try:
            link = self.link_factory(self.dev, self.log)
            guitar = self.guitar_factory(self.slot, self.log)
            self.log("%s: receiver ready, virtual PS4 guitar is %s" % (name, guitar.node))
            self._loop(link, guitar, name)
        except OSError as e:
            if e.errno in GONE_ERRORS:
                self.log("%s: receiver unplugged" % name)
            else:
                self.failed, self.error = True, str(e)
                self.log("%s: error: %s" % (name, e))
        except Exception as e:  # keep the service alive whatever happens
            self.failed, self.error = True, str(e)
            self.log("%s: error: %s" % (name, e))
        finally:
            if guitar:
                guitar.close()
            if link:
                link.close()

    def _loop(self, link, guitar, name):
        counter = 0
        chunks = {}
        gain = self.opts.tilt_gain
        guitar.send(xbox_to_ps4(b"", False, counter, gain))
        self._power_on(link)
        attempts = 1
        next_retry = time.monotonic() + 3
        while not self.stop_event.is_set():
            data = link.read(250)
            if data is None:
                if not self.connected and time.monotonic() >= next_retry:
                    attempts += 1
                    if attempts == 3:
                        self.log.debug("%s: asking the receiver to identify" % name)
                        link.write(bytes([GIP_IDENTIFY, OPT_INTERNAL, self._next_seq(), 0x00]))
                    self._power_on(link)
                    next_retry = time.monotonic() + 3
                continue
            for m in parse_gip(data):
                if m.cmd != GIP_INPUT:
                    self.log.debug("%s: rx %02x opts %02x seq %d len %d: %s" % (
                        name, m.cmd, m.opts, m.seq, m.length, m.payload.hex()))
                if m.opts & OPT_ACK:
                    if m.opts & OPT_CHUNK:
                        if m.opts & OPT_CHUNK_START:
                            chunks[m.cmd] = m.chunk_offset
                            offset = 0
                        else:
                            offset = m.chunk_offset
                        upto = offset + m.length
                        link.write(gip_ack(m.cmd, m.seq, upto, max(chunks.get(m.cmd, 0) - upto, 0)))
                    else:
                        link.write(gip_ack(m.cmd, m.seq, m.length))
                if m.cmd == GIP_ANNOUNCE:
                    self.log("%s: guitar connected" % name)
                    self._power_on(link)
                elif m.cmd == GIP_VIRTUAL_KEY and m.payload:
                    self.guide = bool(m.payload[0] & 0x01)
                    counter += 1
                    guitar.send(xbox_to_ps4(self.payload, self.guide, counter, gain))
                elif m.cmd == GIP_INPUT and not (m.opts & OPT_CHUNK):
                    if not self.connected:
                        self.connected = True
                        self.log("%s: receiving input" % name)
                    if self.log.debug_enabled and m.payload != self.payload:
                        self.log.debug("%s: input %s" % (name, m.payload.hex()))
                    self.payload = m.payload
                    counter += 1
                    guitar.send(xbox_to_ps4(self.payload, self.guide, counter, gain))


# ----------------------------------------------------------------- bridge ----


def describe(payload, guide):
    """One line describing a guitar's state, for the live view."""
    p = bytes(payload) + bytes(max(0, 14 - len(payload)))
    letters = "GRYBO"

    def row(bits):
        return "".join(letters[i] if bits & (1 << i) else "-" for i in range(5))

    strum = "UP" if p[1] & 1 else "DN" if p[1] & 2 else "--"
    jx, jy = struct.unpack_from("<hh", p, 10)
    buttons = [n for n, on in (("START", p[0] & 4), ("SELECT", p[0] & 8),
                               ("XBOX", guide), ("CLICK", p[1] & 0x40 and not p[6] & 0x1F)) if on]
    return "frets %s  solo %s  strum %s  whammy %3d  tilt %3d  pickup %d  stick %+4d %+4d  %s" % (
        row(p[5]), row(p[6]), strum, p[3], p[2], min(p[4] >> 4, 4), jx // 256, jy // 256,
        " ".join(buttons))


def run_bridge(opts, log, show=False, receiver_factory=Receiver, scan=scan_receivers):
    stop = threading.Event()

    def on_signal(signum, frame):
        stop.set()

    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, on_signal)

    log("riff_bridge %s started, kernel %s. Waiting for Xbox Riffmaster receivers." % (
        VERSION, os.uname().release))
    receivers = {}
    retry_after = {}
    problems = {}              # receiver path -> (slot, error) of the last failed try
    too_many_logged = set()
    others = []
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
                for dev, r in list(receivers.items()):
                    if not r.is_alive():
                        del receivers[dev]
                        if r.failed:
                            retry_after[dev] = now + 5
                            problems[dev] = (r.slot, r.error)
                present = scan()
                for dev in list(problems):
                    if dev not in present:
                        del problems[dev]
                if show:
                    others = [d for d in scan_vendor_devices() if d[1] != "%04x" % XBOX_PID]
                for dev in present:
                    if dev in receivers or retry_after.get(dev, 0) > now:
                        continue
                    used = {r.slot for r in receivers.values()}
                    slot = next((s for s in range(1, opts.max_guitars + 1) if s not in used), None)
                    if slot is None:
                        if dev not in too_many_logged:
                            log("receiver %s ignored: already using %d guitars" % (
                                os.path.basename(dev), opts.max_guitars))
                            too_many_logged.add(dev)
                        continue
                    r = receiver_factory(dev, slot, opts, log)
                    receivers[dev] = r
                    r.start()
            if show:
                lines = []
                for r in sorted(receivers.values(), key=lambda r: r.slot):
                    lines.append("Guitar %d: %s" % (r.slot, describe(r.payload, r.guide)))
                    lines.append("   raw %s" % r.payload[:14].hex(" "))
                for dev, (slot, err) in sorted(problems.items()):
                    if dev not in receivers:
                        lines.append("Guitar %d: PROBLEM: %s (retrying)" % (slot, err))
                if not lines:
                    lines.append("No Xbox Riffmaster receiver found yet.")
                    for dev, pid, product in others:
                        lines.append("(other PDP device: %s 0e6f:%s \"%s\")" % (
                            os.path.basename(dev), pid, product))
                lines.append("")
                lines.extend(log.lines)
                out = "\x1b[%dA" % drawn if drawn else ""
                out += "".join("\x1b[2K%s\n" % line for line in lines)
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


def cmd_install(opts):
    need_root()
    if not os.path.exists(UHID_PATH):
        print("/dev/uhid is missing, the bridge can't create virtual guitars here.")
        return 1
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

    with open(SERVICE_PATH, "w") as f:
        f.write("[Unit]\n"
                "Description=Riffmaster bridge: Xbox Riffmaster as PS4 Riffmaster for Stage Tour\n"
                "After=systemd-udevd.service\n\n"
                "[Service]\n"
                "ExecStart=/usr/bin/python3 -I %s run --tilt-gain %g --max-guitars %d\n"
                "Restart=always\n"
                "RestartSec=2\n\n"
                "[Install]\n"
                "WantedBy=multi-user.target\n" % (INSTALL_PATH, opts.tilt_gain, opts.max_guitars))
    systemctl("daemon-reload")
    systemctl("enable", SERVICE)
    systemctl("restart", SERVICE)
    time.sleep(3)
    print("Installed. The bridge now starts automatically, also in Game Mode.")
    print("Settings: tilt gain %g, up to %d guitars." % (opts.tilt_gain, opts.max_guitars))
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
    installed = os.path.exists(SERVICE_PATH)
    print("Service: %s" % ("running" if service_active() else
                           "installed but NOT running" if installed else "not installed"))
    devs = scan_receivers()
    if not devs:
        print("Receivers: none plugged in")
    for dev in devs:
        try:
            drv = driver_of(find_gip_interface(dev)["path"])
        except RuntimeError:
            drv = "no usable interface"
        print("Receiver %s: driver %s" % (os.path.basename(dev), drv))
    if installed:
        print("Recent log:")
        out = subprocess.run(["journalctl", "-u", SERVICE, "-n", "8", "--no-pager", "-o", "cat"],
                             capture_output=True, text=True, check=False).stdout
        for line in out.strip().splitlines():
            print("  " + line)
    return 0


def cmd_diag(opts):
    """Show how each receiver is set up, then switch its guitar on and listen."""
    need_root()
    print("riff_bridge %s diag   kernel %s   /dev/uhid %s" % (
        VERSION, os.uname().release, "ok" if os.path.exists(UHID_PATH) else "MISSING"))
    found = scan_vendor_devices()
    print("PDP USB devices: %s" % ("" if found else "none"))
    for dev, pid, product in found:
        print("  %s  0e6f:%s  \"%s\"" % (os.path.basename(dev), pid, product))
    was_active = service_active()
    if was_active:
        systemctl("stop", SERVICE)
    try:
        for dev in scan_receivers():
            base = os.path.basename(dev)
            print("%s: Xbox Riffmaster receiver, speed %s" % (base, read_attr(dev, "speed")))
            config = read_attr(dev, "bConfigurationValue") or "1"
            for intf in read_descriptors(dev):
                path = os.path.join(dev, "%s:%s.%d" % (base, config, intf["number"]))
                eps = ", ".join("0x%02x %s %s %d" % (a, "in" if a & 0x80 else "out",
                                                     EP_TYPES[t], m)
                                for a, t, m in intf["endpoints"]) or "no endpoints"
                print("  if%d alt%d  %02x/%02x/%02x  driver %s  %s" % (
                    intf["number"], intf["alt"], intf["cls"], intf["sub"], intf["proto"],
                    driver_of(path) if intf["alt"] == 0 else "-", eps))
            try:
                info = find_gip_interface(dev)
            except RuntimeError as e:
                print("  %s" % e)
                continue
            print("  GIP interface: if%d alt%d, %s, in 0x%02x out 0x%02x" % (
                info["number"], info["alt"], info["kind"], info["ep_in"], info["ep_out"]))
            try:
                link = UsbLink(dev, print)
            except Exception as e:
                print("  OPEN FAILED: %s" % e)
                continue
            try:
                print("  sending power on, listening 5 s (press a few frets)...")
                link.write(bytes([GIP_POWER, OPT_INTERNAL, 1, 0x01, 0x00]))
                got = 0
                end = time.monotonic() + 5
                while time.monotonic() < end:
                    data = link.read(200)
                    if data is None:
                        continue
                    got += 1
                    if got <= 15:
                        print("  rx %s" % data[:32].hex(" "))
                print("  %d packets received" % got if got else "  NOTHING received")
            except OSError as e:
                print("  USB error: %s" % e)
            finally:
                link.close()
    finally:
        if was_active:
            systemctl("start", SERVICE)
    return 0


def cmd_run(opts, show=False):
    need_root()
    if not os.path.exists(UHID_PATH):
        print("/dev/uhid is missing, the bridge can't create virtual guitars here.")
        return 1
    log = Log(debug=opts.debug)
    was_active = False
    if show and service_active():
        was_active = True
        systemctl("stop", SERVICE)
    try:
        run_bridge(opts, log, show=show)
    finally:
        if was_active:
            systemctl("start", SERVICE)
            print("Background service started again.")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", nargs="?", default="run",
                        choices=["install", "uninstall", "status", "show", "diag", "run"])
    parser.add_argument("--tilt-gain", type=float, default=1.0)
    parser.add_argument("--max-guitars", type=int, default=4)
    parser.add_argument("--debug", action="store_true")
    opts = parser.parse_args(argv)
    if opts.command == "install":
        return cmd_install(opts)
    if opts.command == "uninstall":
        return cmd_uninstall(opts)
    if opts.command == "status":
        return cmd_status(opts)
    if opts.command == "diag":
        return cmd_diag(opts)
    return cmd_run(opts, show=(opts.command == "show"))


if __name__ == "__main__":
    sys.exit(main())
