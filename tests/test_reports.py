# What the virtual PS4 Riffmaster reports: input report translation, the
# --solo-as-frets and --swap-blue-yellow options, the HID descriptor, the
# feature reports answered through /dev/uhid, and the status overview.
import importlib.util, os, socket, struct, tempfile, threading, collections

spec = importlib.util.spec_from_file_location(
    "rb", os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "riff_bridge.py"))
rb = importlib.util.module_from_spec(spec); spec.loader.exec_module(rb)
ok = 0


def check(cond, what):
    global ok
    assert cond, what
    ok += 1


def xbox_payload(b0=0, b1=0, tilt=0, whammy=0, pickup=0, upper=0, lower=0, jx=0, jy=0):
    p = bytearray(28)
    p[0], p[1], p[2], p[3], p[4], p[5], p[6] = b0, b1, tilt, whammy, pickup, upper, lower
    struct.pack_into("<hh", p, 10, jx, jy)
    return bytes(p)


# ---- Xbox input report -> PS4 input report --------------------------------
st = rb.GuitarState("guitar")
st.set_gip_input(xbox_payload(upper=0x01, b1=0x01, whammy=200, tilt=40, pickup=0x30, b0=0x04,
                              jx=32767, jy=32767))
r = rb.ps4_report(st, 5)
check(len(r) == 64 and r[0] == 0x01, "report id 1, 64 bytes")
check(r[5] == 0x20, "green -> cross, strum up -> hat 0")
check(r[46] == 0x01 and r[47] == 0, "upper fret row")
check(r[44] == 200 and r[45] == 40 and r[43] == 3, "whammy, tilt, pickup")
check(r[6] & 0x20, "Menu -> Options")
check(r[1] == 255 and r[2] == 0, "joystick right/up")
check(r[7] >> 2 == 5, "report counter")
check(r[30] == 0x0A, "battery level of a charged guitar")
st.set_gip_input(xbox_payload(lower=0x02, b1=0x02))
r = rb.ps4_report(st, 0)
check(r[47] == 0x02 and r[5] == 0x44 and r[6] & 0x40, "solo red -> circle + L3, strum down -> hat 4")
st.set_gip_input(xbox_payload(tilt=200))
check(rb.ps4_report(st, 0, tilt_gain=1.5)[45] == 255, "tilt gain clamps at 255")

# ---- options ---------------------------------------------------------------
st.set_gip_input(xbox_payload(upper=0x04))                       # yellow
a = rb.ps4_report(st, 0)
b = rb.ps4_report(st, 0, swap_blue_yellow=True)
check(a[46] == 0x04 and a[5] & 0xF0 == 0x80, "yellow -> triangle normally")
check(b[46] == 0x08 and b[5] & 0xF0 == 0x10, "yellow reported as blue when swapped")
st.set_gip_input(xbox_payload(upper=0x1B))                       # G R B O
check(rb.ps4_report(st, 0, swap_blue_yellow=True)[46] == 0x17, "other frets untouched by the swap")
st.set_gip_input(xbox_payload(lower=0x05))                       # solo green + yellow
r = rb.ps4_report(st, 0, solo_as_frets=True)
check(r[46] == 0x05 and r[47] == 0 and not r[6] & 0x40, "solo frets act as normal frets")
opts = collections.namedtuple("Opts", "tilt_gain solo_as_frets swap_blue_yellow")(1.0, True, True)
st.set_gip_input(xbox_payload(upper=0x13, lower=0x08))
check(rb.report_for(st, 0, opts)[46] == 0x17, "solo blue merged, then swapped to yellow")

# ---- HID descriptor --------------------------------------------------------


def report_sizes(desc):
    """Bytes (including the report id) of each report the descriptor declares."""
    i = size = count = rid = depth = 0
    bits = collections.Counter()
    while i < len(desc):
        item = desc[i]; n = item & 3; n = 4 if n == 3 else n; tag = item & 0xFC
        val = int.from_bytes(desc[i + 1:i + 1 + n], "little")
        if tag == 0x74: size = val
        elif tag == 0x94: count = val
        elif tag == 0x84: rid = val
        elif tag in (0x80, 0x90, 0xB0):
            bits[({0x80: "in", 0x90: "out", 0xB0: "feat"}[tag], rid)] += size * count
        elif tag == 0xA0: depth += 1
        elif tag == 0xC0: depth -= 1
        i += 1 + n
    check(depth == 0, "descriptor collections balanced")
    return {k: v // 8 + 1 for k, v in bits.items()}


sz = report_sizes(rb.PS4_DESCRIPTOR)
check(sz[("in", 1)] == 64 and sz[("out", 5)] == 32, "input and output report sizes")
check(sz[("feat", 3)] == 48 and sz[("feat", 0x12)] == 16, "feature report sizes")
check(len(rb.ps4_capabilities_report()) == 48 and len(rb.ps4_pairing_report(1)) == 16,
      "answers match the declared sizes")

# ---- feature reports through the uhid request path -------------------------
a_end, b_end = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
vg = object.__new__(rb.VirtualGuitar)
logs = []
vg.fd, vg.lock, vg.stopping, vg.log, vg.asked, vg.slot = (
    a_end.fileno(), threading.Lock(), threading.Event(), logs.append, set(), 2)
t = threading.Thread(target=vg._serve, daemon=True); t.start()


def ask(req, rnum):
    b_end.send(struct.pack("<IIBB", rb.UHID_GET_REPORT, req, rnum, 0).ljust(rb.UHID_EVENT_SIZE, b"\0"))
    reply = b_end.recv(5000)
    typ, rq, err, n = struct.unpack_from("<IIHH", reply)
    check(typ == rb.UHID_GET_REPORT_REPLY and rq == req, "reply to request %d" % req)
    return err, reply[12:12 + n]


err, data = ask(1, 0x03)
check(err == 0 and data[2] == 0x27 and data[5] == 0x01 and data[24] == 0x07,
      "capabilities: guitar with whammy, tilt and pickup switch")
err, data = ask(2, 0x12)
check(err == 0 and data[1:7] == bytes([2, 0x66, 0x66, 0x69, 0x52, 0x02]), "pairing report carries the MAC")
check(ask(3, 0x02)[0] == rb.errno.EIO, "unknown reports refused")
ask(4, 0x03)
vg.stopping.set(); t.join(2)
check(len(logs) == 3, "each requested report logged once: %s" % logs)

# ---- status overview on a fake sysfs ---------------------------------------
root = tempfile.mkdtemp()
rb.SYSFS_HIDRAW = os.path.join(root, "hidraw")
dev = os.path.join(root, "devices", "virtual", "misc", "uhid", "0003:0E6F:024A.0009")
inp = os.path.join(dev, "input", "input77")
os.makedirs(os.path.join(inp, "event21")); os.makedirs(os.path.join(inp, "capabilities"))
os.makedirs(os.path.join(root, "drivers", "sony"))
os.symlink(os.path.join(root, "drivers", "sony"), os.path.join(dev, "driver"))
open(os.path.join(dev, "uevent"), "w").write(
    "DRIVER=sony\nHID_ID=0003:00000E6F:0000024A\nHID_NAME=PDP RiffMaster Guitar for PS4\n"
    "HID_PHYS=riffbridge-1\nHID_UNIQ=02:52:69:66:66:01\n")
open(os.path.join(inp, "name"), "w").write("PDP RiffMaster Guitar for PS4\n")
open(os.path.join(inp, "capabilities", "key"), "w").write("7fff000000000000 0\n")
open(os.path.join(inp, "capabilities", "abs"), "w").write("3003f\n")
os.makedirs(os.path.join(rb.SYSFS_HIDRAW, "hidraw5"))
os.symlink(dev, os.path.join(rb.SYSFS_HIDRAW, "hidraw5", "device"))
lines = rb.describe_virtual_guitars()
check(lines[0].startswith("Virtual guitar 1: hidraw5, bus usb, driver sony"), lines[0])
check(any("event21" in l for l in lines), "lists the input device")
print("all %d checks passed" % ok)
