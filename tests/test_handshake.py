"""Simulated Xbox Riffmaster (device side of GIP + security handshake),
written independently of riff_bridge's framing where it matters, with real
crypto from the `cryptography` package. Drives riff_bridge.OwnReceiver."""
import hashlib, hmac, importlib.util, os, queue, struct, sys, threading, time, types
try:
    from cryptography.hazmat.primitives.asymmetric import rsa, padding, ec
    from cryptography.hazmat.primitives import serialization
except ImportError:
    print("skipped: this test needs the 'cryptography' package (pip install cryptography)")
    sys.exit(0)

spec = importlib.util.spec_from_file_location("rb", os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "riff_bridge.py"))
rb = importlib.util.module_from_spec(spec); spec.loader.exec_module(rb)
ok = 0
def check(c, what):
    global ok
    if not c:
        print("FAIL:", what); sys.exit(1)
    ok += 1

def prf(key, label, seed, n):          # independent TLS-1.2 P_SHA256
    label = label.encode(); a = hmac.new(key, label + seed, hashlib.sha256).digest(); out = b""
    while len(out) < n:
        out += hmac.new(key, a + label + seed, hashlib.sha256).digest()
        a = hmac.new(key, a, hashlib.sha256).digest()
    return out[:n]

# ---------------- crypto unit checks against the cryptography package ----------
key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
der = key.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.PKCS1)
check(len(der) == 270 and der[:4] == b"\x30\x82\x01\x0a", "test key has the 270-byte layout xone expects")
msg = os.urandom(48)
check(key.decrypt(rb.rsa_encrypt_pkcs1(der, msg), padding.PKCS1v15()) == msg, "RSA PKCS#1 v1.5 encryption")
peer = ec.generate_private_key(ec.SECP256R1())
pn = peer.public_key().public_numbers()
peer_xy = pn.x.to_bytes(32, "big") + pn.y.to_bytes(32, "big")
ours, secret_hash = rb.p256_ecdh(peer_xy)
ours_pub = ec.EllipticCurvePublicNumbers(int.from_bytes(ours[:32], "big"), int.from_bytes(ours[32:], "big"), ec.SECP256R1()).public_key()
check(hashlib.sha256(peer.exchange(ec.ECDH(), ours_pub)).digest() == secret_hash, "ECDH P-256 shared secret")
check(rb.gip_prf(b"k" * 48, "Master Secret", b"s" * 64, 48) == prf(b"k" * 48, "Master Secret", b"s" * 64, 48), "PRF")
# framing vs. hand-computed xone headers
check(rb.gip_encode(6, 0xF0, 9, bytes(58), chunk_offset=274)[:6] == bytes([6, 0xF0, 9, 0x3A, 0x92, 0x02]), "first chunk header")
check(rb.gip_encode(6, 0xA0, 9, bytes(58), chunk_offset=58)[:6] == bytes([6, 0xA0, 9, 0xBA, 0x00, 0x3A]), "padded chunk header")
check(rb.gip_encode(6, 0xA0, 9, b"", chunk_offset=274, length=0) == bytes([6, 0xA0, 9, 0x00, 0x92, 0x02]), "completion chunk")
check(rb.gip_encode(5, 0x20, 3, b"\x00") == bytes([5, 0x20, 3, 1, 0]), "power on")
check(len(rb.gip_encode(6, 0x30, 1, bytes(58))) == 62, "58-byte message fits one transfer")

# ---------------- the simulated guitar ----------------
def hdr(cmd, opts, seq, length, offset=None):
    """Device-side header writer (independent of rb.gip_encode)."""
    out = bytearray([cmd, opts, seq])
    def enc(v):
        b = bytearray()
        while True:
            x = v & 0x7F; v >>= 7; b.append(x | (0x80 if v else 0))
            if not v: return b
    lb = enc(length)
    n = 3 + len(lb) + (len(enc(offset)) if offset else 0)
    if n % 2: lb[-1] |= 0x80; lb.append(0)
    out += lb
    if opts & 0x80: out += enc(offset)
    return bytes(out)

class FakeRiffmaster:
    def __init__(self, version=1, stuck=None, upgrade=False):
        self.version, self.stuck, self.upgrade = version, stuck, upgrade
        self.out = queue.Queue(); self.seq = 0
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048) if version == 1 else None
        self.ec = ec.generate_private_key(ec.SECP256R1()) if version == 2 else None
        self.reset_auth()
        self.authed = False; self.powered = False; self.log = []
        self.in_buf = {}; self.out_chunk = None
    def reset_auth(self):
        self.t = hashlib.sha256(); self.hr = self.cr = self.master = b""
    def nseq(self):
        self.seq = self.seq % 255 + 1; return self.seq
    def emit(self, raw): self.out.put(raw)
    def send(self, cmd, opts, payload):
        seq = self.nseq()
        if len(payload) <= 58:
            self.emit(hdr(cmd, opts, seq, len(payload)) + payload); return
        self.emit(hdr(cmd, opts | 0xD0, seq, 58, len(payload)) + payload[:58])
        self.out_chunk = (cmd, (opts | 0x80) & ~0x50, seq, payload)
    def ack(self, cmd, seq, received, remaining=0):
        self.emit(hdr(1, 0x20, seq, 9) + bytes([0, cmd, 0x20]) + struct.pack("<HHH", received, 0, remaining))
    def auth_data(self, hs_cmd, data_cmd, payload):
        ver = 2 if data_cmd >= 0x21 else 1
        data = bytes([data_cmd, ver]) + struct.pack(">H", len(payload)) + payload
        if hs_cmd == data_cmd:
            self.t.update(data)
        self.send(6, 0x30, bytes([0, 0xC0, 0, hs_cmd]) + struct.pack(">H", len(data)) + data)
    def auth_ack(self):
        self.send(6, 0x30, bytes([0, 0xC1, 0, 0x01, 0, 0]))
    def write(self, raw):
        for m in rb.gip_decode(raw):      # host->device parsing (framing already unit-checked)
            self.handle(m)
    def handle(self, m):
        self.log.append(m.cmd)
        if m.opts & 0x80:                 # chunked from host
            if m.opts & 0x40:
                self.in_buf[m.cmd] = (bytearray(m.offset), m.offset); off = 0
            else:
                off = m.offset
            buf, total = self.in_buf[m.cmd]
            if m.length:
                buf[off:off + m.length] = m.payload
                if m.opts & 0x10:
                    self.ack(m.cmd, m.seq, off + m.length, total - off - m.length)
                return
            data = bytes(buf); del self.in_buf[m.cmd]
            return self.dispatch(m.cmd, data)
        if m.opts & 0x10 and m.cmd != 1:
            self.ack(m.cmd, m.seq, m.length)
        if m.cmd == 1:                    # host acks our chunked message
            if self.out_chunk is None or m.payload[1] != self.out_chunk[0]:
                return
            cmd, opts, seq, data = self.out_chunk
            got = struct.unpack_from("<H", m.payload, 3)[0]
            if got < len(data):
                left = len(data) - got
                while left > 0:
                    size = min(left, 58); start = len(data) - left
                    o = opts | (0x10 if left <= 58 else 0)
                    self.emit(hdr(cmd, o, seq, size, start) + data[start:start + size]); left -= size
            else:
                self.emit(hdr(cmd, opts, seq, 0, len(data))); self.out_chunk = None
            return
        self.dispatch(m.cmd, m.payload)
    def dispatch(self, cmd, p):
        if cmd == 5:
            self.powered = p[:1] == b"\x00"
            if p[:1] == b"\x07":          # power reset -> re-announce
                self.reset_auth(); self.stuck = None
                self.send(2, 0x20, bytes(28))
        elif cmd == 4:
            self.send(4, 0x30, b"PDP.Xbox.Guitar.Jaguar".ljust(150, b"\x00"))
        elif cmd == 6:
            self.auth(p)
    def auth(self, p):
        if p[0] == 1:                     # control
            if p[1] == 1:
                if self.stuck == "reset-auth": self.stuck = None
                self.reset_auth()
            elif p[1] == 0 and self.master:
                self.authed = True
            return
        if self.stuck:                    # ignores the handshake until unstuck
            return
        opts, cmd = p[1], p[3]
        if opts & 0x02:                   # request from host
            if cmd == 0x02:
                if self.version == 2:
                    self.auth_data(0x02, 0x22, bytes(172))    # tells host to upgrade
                else:
                    self.cr = os.urandom(32); self.auth_data(0x02, 0x02, self.cr + bytes(48))
            elif cmd == 0x03:
                der = self.key.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.PKCS1)
                self.auth_data(0x03, 0x03, os.urandom(300) + der + os.urandom(200))
            elif cmd == 0x22:
                self.cr = os.urandom(32); self.auth_data(0x22, 0x22, self.cr + bytes(140))
            elif cmd == 0x23:
                self.auth_data(0x23, 0x23, bytes(768))
            elif cmd == 0x24:
                n = self.ec.public_key().public_numbers()
                self.auth_data(0x24, 0x24, n.x.to_bytes(32, "big") + n.y.to_bytes(32, "big") + bytes(64))
            elif cmd in (0x08, 0x27):
                fin = prf(self.master, "Device Finished", self.t.copy().digest(), 32)
                self.auth_data(cmd, cmd, fin + bytes(32))
            return
        data_len = struct.unpack(">H", p[4:6])[0]
        data = p[6:6 + data_len]; dcmd = data[0]; payload = data[4:]
        if dcmd in (0x01, 0x21):
            self.reset_auth(); self.hr = payload[:32]
        elif dcmd == 0x05:
            pms = self.key.decrypt(payload[:256], padding.PKCS1v15())
            self.master = prf(pms, "Master Secret", self.hr + self.cr, 48)
        elif dcmd == 0x25:
            x, y = int.from_bytes(payload[:32], "big"), int.from_bytes(payload[32:64], "big")
            pub = ec.EllipticCurvePublicNumbers(x, y, ec.SECP256R1()).public_key()
            secret = hashlib.sha256(self.ec.exchange(ec.ECDH(), pub)).digest()
            self.master = prf(secret, "Master Secret", self.hr + self.cr, 48)
        elif dcmd in (0x07, 0x26):
            want = prf(self.master, "Host Finished", self.t.copy().digest(), 32)
            if payload[:32] != want:
                self.send(6, 0x30, bytes([0, 0xC1, 0, 0x05, 0, 0]))   # reject
                return
        self.t.update(data)
        self.auth_ack()
    def press(self, payload):
        if self.authed:
            self.send(0x20, 0x00, payload)

class FakeLink:
    def __init__(self, dev, log, device):
        self.d = device; self.taken_from = "xbox-gip"; self.closed = False; self.gone = False
    def read(self, timeout_ms):
        if self.gone: raise OSError(19, "No such device")
        try: return self.d.out.get(timeout=timeout_ms / 1000)
        except queue.Empty: return None
    def write(self, raw):
        check(len(raw) <= 64, "USB transfer fits 64 bytes (%d)" % len(raw))
        self.d.write(raw)
    def close(self): self.closed = True

class FakeGuitar:
    def __init__(self, slot, log): self.node = "hidraw9%d" % slot; self.reports = []; self.closed = False
    def send(self, r): self.reports.append(r)
    def close(self): self.closed = True

def run_scenario(name, device, expect_strategy=None, timeout=25):
    log = rb.Log(); log.capture = True; log.lines = __import__("collections").deque(maxlen=200)
    opts = types.SimpleNamespace(tilt_gain=1.0, swap_whammy_tilt=False, max_guitars=4)
    guitars = []
    def gf(slot, lg):
        g = FakeGuitar(slot, lg); guitars.append(g); return g
    links = []
    def lf(dev, lg):
        l = FakeLink(dev, lg, device); links.append(l); return l
    r = rb.OwnReceiver("/sys/devices/x/1-1.2", 1, opts, log, link_factory=lf, guitar_factory=gf)
    r.start()
    end = time.monotonic() + timeout
    while time.monotonic() < end and not device.authed:
        time.sleep(0.05)
    check(device.authed, "%s: handshake completed (log: %s)" % (name, list(log.lines)))
    # input after authentication
    p = bytearray(28); p[5] = 0x01; p[1] = 0x01; p[3] = 200; p[2] = 40; p[4] = 0x30; p[0] = 0x04
    struct.pack_into("<hh", p, 10, 32767, 32767)
    device.press(bytes(p))
    for _ in range(100):
        if r.connected and guitars and len(guitars[0].reports) > 1: break
        time.sleep(0.02)
    rep = guitars[0].reports[-1]
    check(r.connected and rep[46] == 1 and rep[5] == 0x20 and rep[44] == 200 and rep[45] == 40
          and rep[43] == 3 and rep[6] & 0x20 and rep[1] == 255 and rep[2] == 0,
          "%s: input translated %s" % (name, rep[:8].hex()))
    if expect_strategy:
        check(any(expect_strategy in l for l in log.lines), "%s: used %s" % (name, expect_strategy))
    links[0].gone = True; r.join(3)
    check(not r.is_alive() and guitars[0].closed and links[0].closed and not r.failed, "%s: clean unplug" % name)
    steps = [l.split(": ", 2)[-1] for l in log.lines if "security" in l or "retrying" in l or "announced" in l]
    print("  %-24s %s" % (name, " | ".join(steps)))

print("crypto/framing checks passed:", ok)
run_scenario("v1 RSA (Riffmaster)", FakeRiffmaster(version=1))
run_scenario("v2 ECDH upgrade", FakeRiffmaster(version=2))
run_scenario("stuck until auth reset", FakeRiffmaster(version=1, stuck="reset-auth"), "reset-auth")
run_scenario("stuck until power reset", FakeRiffmaster(version=1, stuck="power"), "power-reset", timeout=40)
print("all %d checks passed" % ok)
