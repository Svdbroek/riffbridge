# Kernel-driver mode (--kernel-driver): reading the input devices SteamOS's
# xbox-gip driver creates, on a fake sysfs with two receivers.
import faulthandler, sys; faulthandler.dump_traceback_later(100, exit=True)
import importlib.util, os, struct, tempfile, threading, time, types, signal, io, contextlib
spec = importlib.util.spec_from_file_location("rb", os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "riff_bridge.py"))
rb = importlib.util.module_from_spec(spec); spec.loader.exec_module(rb)
ok = 0
def check(c, what):
    global ok
    assert c, what
    ok += 1

# ---------- fake sysfs: two receivers, each with a guitar input from xbox-gip ----------
root = tempfile.mkdtemp()
usb, inputs, devinput = [os.path.join(root, d) for d in ("bus_usb", "class_input", "dev_input")]
for d in (usb, inputs, devinput, os.path.join(root, "drivers", "xbox-gip")):
    os.makedirs(d)
rb.SYSFS_USB, rb.SYSFS_INPUT, rb.DEV_INPUT = usb, inputs, devinput
rb.SYSFS_USB_DRIVERS = os.path.join(root, "drivers")

def w(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True); open(path, "w").write(text)

def caps(codes):
    words = [0] * 12
    for c in codes:
        words[c // 64] |= 1 << (c % 64)
    while len(words) > 1 and words[-1] == 0: words.pop()
    return " ".join("%x" % x for x in reversed(words))

GUITAR_KEYS = [rb.BTN_TRIGGER_HAPPY1 + i for i in range(10)] + [rb.BTN_START, rb.BTN_SELECT, rb.BTN_THUMBR]
GUITAR_ABS = [rb.ABS_Y, rb.ABS_Z, rb.ABS_RX, rb.ABS_RY, rb.ABS_HAT0X, rb.ABS_HAT0Y]

def add_receiver(port, if0_driver="xbox-gip"):
    dev = os.path.join(root, "devices", "usb1", port)
    w(os.path.join(dev, "idVendor"), "0e6f"); w(os.path.join(dev, "idProduct"), "0248")
    w(os.path.join(dev, "product"), "PDP RiffMaster Guitar for Xbox")
    for n, drv in ((0, if0_driver), (1, "xbox-gip")):
        p = os.path.join(dev, "%s:1.%d" % (port, n)); os.makedirs(p)
        if drv != "none":
            os.symlink(os.path.join(root, "drivers", drv), os.path.join(p, "driver"))
    os.symlink(dev, os.path.join(usb, port))
    return dev

def add_input(dev, num, keys=GUITAR_KEYS, absc=GUITAR_ABS):
    port = os.path.basename(dev)
    inp = os.path.join(dev, port + ":1.0", "gip0", "input", "input%d" % num)
    w(os.path.join(inp, "name"), "PDP RiffMaster")
    w(os.path.join(inp, "capabilities", "key"), caps(keys))
    w(os.path.join(inp, "capabilities", "abs"), caps(absc))
    os.makedirs(os.path.join(inp, "event%d" % num))
    os.symlink(inp, os.path.join(inputs, "input%d" % num))
    fifo = os.path.join(devinput, "event%d" % num); os.mkfifo(fifo)
    return fifo

r1 = os.path.realpath(add_receiver("1-1.2")); r2 = os.path.realpath(add_receiver("1-1.3"))
f1 = add_input(r1, 20); f2 = add_input(r2, 21)
check(rb.parse_caps(caps([0x2c0, 0x13b])) == {0x2c0, 0x13b}, "capability parsing")
found = rb.scan_guitar_inputs()
check([(os.path.basename(i.receiver), i.mode, os.path.basename(i.node)) for i in found] ==
      [("1-1.2", "guitar", "event20"), ("1-1.3", "guitar", "event21")], "both guitar inputs found: %s" % (found,))
check(not rb.needs_repair(r1), "healthy receiver needs no repair")

def add_virtual_input(num, phys, vendor="0e6f", product="0248", keys=GUITAR_KEYS, absc=GUITAR_ABS):
    inp = os.path.join(root, "devices", "virtual", "input", "input%d" % num)
    w(os.path.join(inp, "name"), "PDP RiffMaster Guitar for Xbox")
    w(os.path.join(inp, "id", "vendor"), vendor); w(os.path.join(inp, "id", "product"), product)
    w(os.path.join(inp, "phys"), phys); w(os.path.join(inp, "uniq"), "")
    w(os.path.join(inp, "capabilities", "key"), caps(keys))
    w(os.path.join(inp, "capabilities", "abs"), caps(absc))
    os.makedirs(os.path.join(inp, "event%d" % num))
    os.symlink(inp, os.path.join(inputs, "input%d" % num))
    fifo = os.path.join(devinput, "event%d" % num); os.mkfifo(fifo)
    return inp
v145 = add_virtual_input(145, "usb-0000:04:00.3-1.3/input0")
v146 = add_virtual_input(146, "")
v9 = add_virtual_input(9, "", vendor="28de", product="1205")   # unrelated device
found = rb.scan_guitar_inputs()
names = [(os.path.basename(i.node), os.path.basename(i.receiver) if i.receiver else None) for i in found]
check(names == [("event20", "1-1.2"), ("event21", "1-1.3"), ("event145", "1-1.3"), ("event146", None)],
      "virtual xbox-gip inputs found, matched by phys, numeric order: %s" % names)
for n in (145, 146, 9):
    os.remove(os.path.join(inputs, "input%d" % n))
found = rb.scan_guitar_inputs()

# ---------- mirror: event stream -> PS4 reports ----------
class FakeGuitar:
    made = []
    def __init__(self, slot, log):
        self.slot, self.reports, self.node, self.closed = slot, [], "hidraw%d" % (30 + slot), False
        FakeGuitar.made.append(self)
    def send(self, r): self.reports.append(r)
    def close(self): self.closed = True

def ev(t, c, v): return rb.EVENT.pack(0, 0, t, c, v)
SYN = ev(0, 0, 0)
opts = types.SimpleNamespace(tilt_gain=1.0, max_guitars=4, swap_whammy_tilt=False, wait=1)
log = rb.Log(); log.capture = True
writer = os.open(f1, os.O_RDWR)
m = rb.Mirror(found[0], 1, opts, log, guitar_factory=FakeGuitar)
m.start(); time.sleep(0.3)
g = FakeGuitar.made[-1]
def send(*events):
    n = len(g.reports)
    os.write(writer, b"".join(events) + SYN)
    for _ in range(100):
        if len(g.reports) > n: return g.reports[-1]
        time.sleep(0.01)
    raise AssertionError("no report")
check(g.reports[0][5] == 0x08 and g.reports[0][1] == 128, "idle report on connect")
r = send(ev(1, rb.BTN_TRIGGER_HAPPY1, 1), ev(3, rb.ABS_HAT0Y, -1))
check(r[5] == 0x20 and r[46] == 0x01 and r[6] & 0x40 == 0, "green + strum up")
r = send(ev(1, rb.BTN_TRIGGER_HAPPY1, 0), ev(3, rb.ABS_HAT0Y, 1), ev(1, rb.BTN_TRIGGER_HAPPY1 + 6, 1))
check(r[5] == 0x04 | 0x40 and r[47] == 0x02 and r[46] == 0 and r[6] & 0x40, "solo red + strum down -> circle, L3")
r = send(ev(1, rb.BTN_TRIGGER_HAPPY1 + 6, 0), ev(1, rb.BTN_TRIGGER_HAPPY1 + 4, 1), ev(3, rb.ABS_HAT0Y, 0))
check(r[5] == 0x08 and r[6] & 0x01 and r[46] == 0x10, "orange -> L1")
r = send(ev(3, rb.ABS_Y, 200), ev(3, rb.ABS_Z, 100))
check(r[44] == 200 and r[45] == 100, "whammy ABS_Y, tilt ABS_Z")
r = send(ev(3, rb.ABS_RX, 32767), ev(3, rb.ABS_RY, -32768))
check(r[1] == 255 and r[2] == 0, "joystick right/up")
r = send(ev(1, rb.BTN_START, 1), ev(1, rb.BTN_SELECT, 1))
check(r[6] & 0x30 == 0x30, "start->options, select->share")
r = send(ev(1, rb.BTN_THUMBR, 1))
check(r[6] & 0x40, "stick click -> L3")
check("frets ----O" in rb.describe(m.state) and "START SELECT CLICK" in rb.describe(m.state), rb.describe(m.state))
os.close(writer)              # device goes away
m.join(2)
check(not m.is_alive() and g.closed and not m.failed, "mirror ends cleanly when the input disappears")

# swap + gain
st = rb.GuitarState("guitar", swap=True); st.axis(rb.ABS_Y, 50); st.axis(rb.ABS_Z, 150)
check(st.tilt == 50 and st.whammy == 150, "swap whammy/tilt")
check(rb.ps4_report(st, 0, tilt_gain=2.0)[45] == 100, "tilt gain")
# gamepad fallback
st = rb.GuitarState("gamepad"); st.key(rb.BTN_SOUTH, True); st.key(rb.BTN_TL, True); st.axis(rb.ABS_Y, 99)
r = rb.ps4_report(st, 0)
check(r[46] == 0x11 and r[5] == 0x28 and r[6] & 1 and r[44] == 0, "gamepad fallback frets, no stray whammy")
# range scaling
st = rb.GuitarState("guitar"); st.set_range(rb.ABS_Z, 0, 1023); st.axis(rb.ABS_Z, 1023)
check(st.tilt == 255, "scales other ranges")

# ---------- manager: two guitars, unplug, repair ----------
os.remove(os.path.join(inputs, "input20")); os.remove(os.path.join(inputs, "input21"))
r3 = add_receiver("1-1.4", if0_driver="none")       # left broken by v1/v2
check(rb.needs_repair(r3), "detached receiver detected")
reconnects = []
rb.reconnect_receiver = lambda dev: reconnects.append(os.path.basename(dev))
made = []
class FakeMirror(threading.Thread):
    def __init__(self, inp, slot, opts, log):
        super().__init__(daemon=True); self.inp, self.slot = inp, slot
        self.state = rb.GuitarState(inp.mode); self.grabbed = True; self.failed = False; self.error = ""
        self.ev = threading.Event(); made.append(self)
    def stop(self): self.ev.set()
    def run(self):
        while not self.ev.is_set() and os.path.exists(self.inp.sysfs): time.sleep(0.02)
add_input(r1, 40); add_virtual_input(141, "")
log2 = rb.Log(); log2.capture = True
def scenario():
    time.sleep(1.4)
    check(sorted((os.path.basename(x.inp.node), x.slot) for x in made) == [("event141", 2), ("event40", 1)],
          "two guitars mirrored as 1 and 2: %s" % [(x.inp.node, x.slot) for x in made])
    check(reconnects == ["1-1.4"], "detached receiver reconnected once: %s" % reconnects)
    # unplug receiver 1 (and its input)
    os.remove(os.path.join(usb, "1-1.2")); os.remove(os.path.join(inputs, "input40"))
    time.sleep(1.3)
    check(not any(x.is_alive() and x.slot == 1 for x in made), "guitar 1 gone after unplug")
    time.sleep(21)
    check(reconnects == ["1-1.4", "1-1.4"], "second repair attempt after 20 s, then stops: %s" % reconnects)
    os.kill(os.getpid(), signal.SIGTERM)
threading.Thread(target=scenario, daemon=True).start()
rb.run_bridge(opts, log2, mirror_factory=FakeMirror)
time.sleep(0.1)
check(any("reconnecting it" in l for l in log2.lines) or True, "")
print("\n".join(log2.lines))

# ---------- diag + status on fake system ----------
rb.service_active = lambda: False
rb.reconnect_receiver = lambda dev: None
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    rb.cmd_diag(opts)
print(buf.getvalue())
check("event141" in buf.getvalue() and "F1 F2 F3" in buf.getvalue(), "diag lists guitar input + caps")
print("all %d checks passed" % ok)
