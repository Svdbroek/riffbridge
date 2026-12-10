#!/usr/bin/env python3
"""riff_probe.py - test for playing Stage Tour on a Steam Deck with an Xbox
PDP Riffmaster.

The question it answers: does Stage Tour's Linux build accept a *virtual*
PlayStation Riffmaster? If it does, a small bridge program can later turn the
real Xbox Riffmaster into that virtual guitar.

While it runs, this script:
  * adds a temporary udev rule so games may read the virtual guitar,
  * creates the virtual guitar through /dev/uhid,
  * taps the virtual guitar's START button every few seconds
    (watch Stage Tour: its controller pop-up should open and close),
  * prints how Linux set up the virtual guitar and your real Xbox receiver.

When it ends (after a few minutes, or Ctrl+C) the virtual guitar and the udev
rule are removed again. Nothing is changed permanently.

Usage:  sudo python3 riff_probe.py [--as ps4|ps5] [--minutes 3] [--every 8]
"""

import argparse
import glob
import os
import select
import signal
import struct
import subprocess
import sys
import time

# --- uhid kernel interface (include/uapi/linux/uhid.h) ----------------------
UHID_DESTROY = 1
UHID_START = 2
UHID_STOP = 3
UHID_OPEN = 4
UHID_CLOSE = 5
UHID_OUTPUT = 6
UHID_GET_REPORT = 9
UHID_GET_REPORT_REPLY = 10
UHID_CREATE2 = 11
UHID_INPUT2 = 12
UHID_SET_REPORT = 13
UHID_SET_REPORT_REPLY = 14
UHID_EVENT_SIZE = 4376  # sizeof(struct uhid_event)
CREATE2_HEADER = "<I128s64s64sHHIIII"  # type + uhid_create2_req up to rd_data

EVENT_NAMES = {
    UHID_START: "start",
    UHID_STOP: "stop",
    UHID_OPEN: "open",
    UHID_CLOSE: "close",
    UHID_OUTPUT: "output",
    UHID_GET_REPORT: "get_report",
    UHID_SET_REPORT: "set_report",
}

BUS_USB = 0x03
BUS_BLUETOOTH = 0x05
EIO = 5

PDP_VENDOR = 0x0E6F
RULE_PATH = "/etc/udev/rules.d/70-riff-probe.rules"
PHYS = "riff-probe"

# --- Report descriptors -------------------------------------------------------
# PS4 Rock Band 4 guitars send a DualShock 4 style report (ID 1, 64 bytes):
#   1-4 sticks, 5 hat + square/cross/circle/triangle, 6 L1 R1 L2 R2 share
#   options L3 R3, 7 PS + touchpad + 6-bit counter, 8-9 triggers,
#   10-63 vendor data (whammy is byte 44, tilt byte 45).
PS4_DESCRIPTOR = bytes([
    0x05, 0x01,                    # Usage Page (Generic Desktop)
    0x09, 0x05,                    # Usage (Game Pad)
    0xA1, 0x01,                    # Collection (Application)
    0x85, 0x01,                    #   Report ID (1)
    0x09, 0x30, 0x09, 0x31,        #   Usage (X), Usage (Y)
    0x09, 0x32, 0x09, 0x35,        #   Usage (Z), Usage (Rz)
    0x15, 0x00, 0x26, 0xFF, 0x00,  #   Logical 0..255
    0x75, 0x08, 0x95, 0x04,        #   4 x 8 bits
    0x81, 0x02,                    #   Input (Data,Var,Abs)
    0x09, 0x39,                    #   Usage (Hat switch)
    0x15, 0x00, 0x25, 0x07,        #   Logical 0..7
    0x35, 0x00, 0x46, 0x3B, 0x01,  #   Physical 0..315
    0x65, 0x14,                    #   Unit (degrees)
    0x75, 0x04, 0x95, 0x01,        #   1 x 4 bits
    0x81, 0x42,                    #   Input (Data,Var,Abs,Null)
    0x65, 0x00, 0x45, 0x00,        #   Unit none, physical max 0
    0x05, 0x09,                    #   Usage Page (Button)
    0x19, 0x01, 0x29, 0x0E,        #   Buttons 1..14
    0x15, 0x00, 0x25, 0x01,        #   Logical 0..1
    0x75, 0x01, 0x95, 0x0E,        #   14 x 1 bit
    0x81, 0x02,                    #   Input
    0x06, 0x00, 0xFF,              #   Usage Page (Vendor)
    0x09, 0x20,                    #   Usage (report counter)
    0x15, 0x00, 0x25, 0x3F,        #   Logical 0..63
    0x75, 0x06, 0x95, 0x01,        #   1 x 6 bits
    0x81, 0x02,                    #   Input
    0x05, 0x01,                    #   Usage Page (Generic Desktop)
    0x09, 0x33, 0x09, 0x34,        #   Usage (Rx), Usage (Ry)
    0x15, 0x00, 0x26, 0xFF, 0x00,  #   Logical 0..255
    0x75, 0x08, 0x95, 0x02,        #   2 x 8 bits
    0x81, 0x02,                    #   Input
    0x06, 0x00, 0xFF,              #   Usage Page (Vendor)
    0x09, 0x21,                    #   Usage (instrument data)
    0x95, 0x36,                    #   54 x 8 bits
    0x81, 0x02,                    #   Input
    0xC0,                          # End Collection
])

# PS5 Rock Band 4 guitars send a DualSense style report (ID 1, 64 bytes):
#   1-6 sticks/triggers, 7 counter, 8 hat + face buttons, 9 L1 R1 L2 R2
#   create options L3 R3, 10 PS/touchpad/mute, 12-63 vendor data
#   (whammy is byte 41, tilt byte 42).
PS5_DESCRIPTOR = bytes([
    0x05, 0x01,                    # Usage Page (Generic Desktop)
    0x09, 0x05,                    # Usage (Game Pad)
    0xA1, 0x01,                    # Collection (Application)
    0x85, 0x01,                    #   Report ID (1)
    0x09, 0x30, 0x09, 0x31,        #   Usage (X), Usage (Y)
    0x09, 0x32, 0x09, 0x35,        #   Usage (Z), Usage (Rz)
    0x09, 0x33, 0x09, 0x34,        #   Usage (Rx), Usage (Ry)
    0x15, 0x00, 0x26, 0xFF, 0x00,  #   Logical 0..255
    0x75, 0x08, 0x95, 0x06,        #   6 x 8 bits
    0x81, 0x02,                    #   Input
    0x06, 0x00, 0xFF,              #   Usage Page (Vendor)
    0x09, 0x20,                    #   Usage (report counter)
    0x95, 0x01,                    #   1 x 8 bits
    0x81, 0x02,                    #   Input
    0x05, 0x01,                    #   Usage Page (Generic Desktop)
    0x09, 0x39,                    #   Usage (Hat switch)
    0x15, 0x00, 0x25, 0x07,        #   Logical 0..7
    0x35, 0x00, 0x46, 0x3B, 0x01,  #   Physical 0..315
    0x65, 0x14,                    #   Unit (degrees)
    0x75, 0x04, 0x95, 0x01,        #   1 x 4 bits
    0x81, 0x42,                    #   Input (Null state)
    0x65, 0x00, 0x45, 0x00,        #   Unit none, physical max 0
    0x05, 0x09,                    #   Usage Page (Button)
    0x19, 0x01, 0x29, 0x0F,        #   Buttons 1..15
    0x15, 0x00, 0x25, 0x01,        #   Logical 0..1
    0x75, 0x01, 0x95, 0x0F,        #   15 x 1 bit
    0x81, 0x02,                    #   Input
    0x06, 0x00, 0xFF,              #   Usage Page (Vendor)
    0x09, 0x21,                    #   Usage (padding)
    0x95, 0x0D,                    #   13 x 1 bit
    0x81, 0x02,                    #   Input
    0x09, 0x22,                    #   Usage (instrument data)
    0x15, 0x00, 0x26, 0xFF, 0x00,  #   Logical 0..255
    0x75, 0x08, 0x95, 0x34,        #   52 x 8 bits
    0x81, 0x02,                    #   Input
    0xC0,                          # End Collection
])

IDENTITIES = {
    "ps4": {
        "label": "PS4 Riffmaster receiver",
        "product": 0x024A,
        "descriptor": PS4_DESCRIPTOR,
        "hat_byte": 5,
        "start": (6, 0x20),        # OPTIONS button
        "counter": (7, 2, 0x3F),   # byte, shift, mask
    },
    "ps5": {
        "label": "PS5 Riffmaster",
        "product": 0x0249,
        "descriptor": PS5_DESCRIPTOR,
        "hat_byte": 8,
        "start": (9, 0x20),        # OPTIONS button
        "counter": (7, 0, 0xFF),
    },
}


class Stop(Exception):
    pass


def on_signal(signum, frame):
    raise Stop()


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


# --- Real receiver ------------------------------------------------------------
def describe_real_receiver():
    found = False
    for dev in sorted(glob.glob("/sys/bus/usb/devices/*")):
        base = os.path.basename(dev)
        if ":" in base or read_attr(dev, "idVendor") != "%04x" % PDP_VENDOR:
            continue
        found = True
        print('REAL RECEIVER   %s:%s "%s"' % (
            read_attr(dev, "idVendor"), read_attr(dev, "idProduct"),
            read_attr(dev, "product") or "?"))
        for intf in sorted(glob.glob(os.path.join(dev, base + ":*"))):
            eps = []
            for ep in sorted(glob.glob(os.path.join(intf, "ep_*"))):
                size = read_attr(ep, "wMaxPacketSize") or "0"
                eps.append("%s %s %d" % (
                    read_attr(ep, "bEndpointAddress"),
                    read_attr(ep, "type")[:3].lower(),
                    int(size, 16)))
            print("   if %s  class %s/%s/%s  driver %s  ep: %s" % (
                os.path.basename(intf).split(":")[-1],
                read_attr(intf, "bInterfaceClass"),
                read_attr(intf, "bInterfaceSubClass"),
                read_attr(intf, "bInterfaceProtocol"),
                driver_of(intf),
                ", ".join(eps) or "-"))
    if not found:
        print("REAL RECEIVER   not plugged in (fine for this test)")


# --- udev rule ----------------------------------------------------------------
def install_rule(product):
    with open(RULE_PATH, "w") as f:
        f.write("# Temporary rule written by riff_probe.py, removed when it exits.\n")
        f.write('KERNEL=="hidraw*", KERNELS=="*:%04X:%04X.*", TAG+="uaccess"\n'
                % (PDP_VENDOR, product))
    subprocess.run(["udevadm", "control", "--reload-rules"], check=False)


def remove_rule():
    try:
        os.remove(RULE_PATH)
    except FileNotFoundError:
        return
    subprocess.run(["udevadm", "control", "--reload-rules"], check=False)


# --- Virtual guitar -----------------------------------------------------------
def create(fd, key, ident, bus):
    name = ("PDP Riffmaster %s (riff_probe)" % key.upper()).encode()
    desc = ident["descriptor"]
    header = struct.pack(CREATE2_HEADER, UHID_CREATE2, name, PHYS.encode(), b"",
                         len(desc), bus, PDP_VENDOR, ident["product"], 0x0100, 0)
    os.write(fd, header + desc)


def destroy(fd):
    try:
        os.write(fd, struct.pack("<I", UHID_DESTROY))
    except OSError:
        pass


def build_report(ident, counter, start_pressed):
    r = bytearray(64)
    r[0] = 0x01
    r[1:5] = b"\x80\x80\x80\x80"          # sticks centred
    r[ident["hat_byte"]] = 0x08           # d-pad released, face buttons up
    byte, shift, mask = ident["counter"]
    r[byte] |= (counter & mask) << shift
    if start_pressed:
        sbyte, smask = ident["start"]
        r[sbyte] |= smask
    return bytes(r)


def send(fd, report):
    try:
        os.write(fd, struct.pack("<IH", UHID_INPUT2, len(report)) + report)
        return True
    except OSError:
        return False


def pump(fd, stats, timeout):
    """Handle kernel requests for up to `timeout` seconds."""
    end = time.monotonic() + max(timeout, 0)
    while True:
        remaining = end - time.monotonic()
        ready, _, _ = select.select([fd], [], [], max(remaining, 0))
        if ready:
            data = os.read(fd, UHID_EVENT_SIZE)
            etype = struct.unpack_from("<I", data, 0)[0]
            name = EVENT_NAMES.get(etype, "event%d" % etype)
            stats[name] = stats.get(name, 0) + 1
            if etype == UHID_GET_REPORT:
                req_id = struct.unpack_from("<I", data, 4)[0]
                os.write(fd, struct.pack("<IIHH", UHID_GET_REPORT_REPLY, req_id, EIO, 0))
            elif etype == UHID_SET_REPORT:
                req_id = struct.unpack_from("<I", data, 4)[0]
                os.write(fd, struct.pack("<IIH", UHID_SET_REPORT_REPLY, req_id, 0))
        if remaining <= 0:
            return


def find_virtual_hidraw():
    for path in sorted(glob.glob("/sys/class/hidraw/hidraw*")):
        dev = os.path.join(path, "device")
        if ("HID_PHYS=" + PHYS) in read_attr(dev, "uevent").split("\n"):
            return os.path.basename(path), dev
    return None, None


def game_access(node):
    out = subprocess.run(["udevadm", "info", "--query=property", "--name=/dev/" + node],
                         capture_output=True, text=True, check=False).stdout
    return "ok" if "uaccess" in out else "MISSING"


# --- Main -----------------------------------------------------------------------
def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--as", dest="identity", choices=sorted(IDENTITIES), default="ps4",
                        help="which PlayStation Riffmaster to pretend to be (default ps4)")
    parser.add_argument("--minutes", type=float, default=3.0,
                        help="how long to keep the virtual guitar (default 3)")
    parser.add_argument("--every", type=float, default=8.0,
                        help="seconds between START taps (default 8)")
    parser.add_argument("--delay", type=float, default=20.0,
                        help="seconds before the first START tap (default 20)")
    args = parser.parse_args()

    if os.geteuid() != 0:
        print("Please run it with sudo:  sudo python3 " + sys.argv[0])
        return 1
    if not os.path.exists("/dev/uhid"):
        print("/dev/uhid is missing, so a virtual guitar can't be created.")
        return 1

    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, on_signal)

    key = args.identity
    ident = IDENTITIES[key]
    stats = {}
    taps = 0
    print("riff_probe 1   kernel %s" % os.uname().release)
    describe_real_receiver()

    install_rule(ident["product"])
    fd = os.open("/dev/uhid", os.O_RDWR | os.O_CLOEXEC)
    try:
        node = None
        bus_used = None
        for bus in (BUS_USB, BUS_BLUETOOTH):
            create(fd, key, ident, bus)
            for _ in range(30):
                pump(fd, stats, 0.1)
                node, dev = find_virtual_hidraw()
                if node:
                    break
            if node:
                bus_used = bus
                break
            destroy(fd)
            pump(fd, stats, 0.5)
        if not node:
            print("VIRTUAL GUITAR  FAILED: Linux created no hidraw node for it.")
            return 2

        pump(fd, stats, 1.0)  # let udev finish setting permissions
        has_input = bool(glob.glob(os.path.join(dev, "input", "input*")))
        print("VIRTUAL GUITAR  %s %04x:%04x  bus %s  %s  driver %s  input %s  game access %s" % (
            key.upper(), PDP_VENDOR, ident["product"],
            "usb" if bus_used == BUS_USB else "bt", node, driver_of(dev),
            "yes" if has_input else "no", game_access(node)))
        print("Switch to Stage Tour now. START tap in %d s, then every %d s for %g min." % (
            args.delay, args.every, args.minutes))
        print("Ctrl+C here stops early.")

        counter = 0
        begin = time.monotonic()
        end = begin + args.minutes * 60
        next_tap = begin + args.delay
        while time.monotonic() < end:
            if time.monotonic() >= next_tap:
                counter += 1
                send(fd, build_report(ident, counter, True))
                pump(fd, stats, 0.15)
                counter += 1
                send(fd, build_report(ident, counter, False))
                taps += 1
                next_tap += args.every
                print("\r  START taps sent: %d " % taps, end="", flush=True)
            else:
                counter += 1
                send(fd, build_report(ident, counter, False))  # idle report
                pump(fd, stats, min(0.25, max(next_tap - time.monotonic(), 0)))
    except (KeyboardInterrupt, Stop):
        pass
    finally:
        destroy(fd)
        os.close(fd)
        remove_rule()
        events = ", ".join("%s %d" % kv for kv in sorted(stats.items())) or "none"
        print("\nDONE  START taps %d   events: %s" % (taps, events))
        print("Virtual guitar and udev rule removed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
