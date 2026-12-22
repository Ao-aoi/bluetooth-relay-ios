"""補助の経路(USB・Bluetooth)のテスト。iPhone側の手順を Python で真似て、PC側(side_link)とやりとりする。
実機は要らない。python test_side_link.py で、最後に ALL OK と出れば通過。"""
import asyncio, base64, hashlib, json, os, struct, sys, tempfile, plistlib
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ["HOME"] = tempfile.mkdtemp()
import relay_tls
relay_tls.console_utf8()   # Windowsの黒い画面でも日本語を出せるように
from pathlib import Path
relay_tls.DIR = Path(os.environ["HOME"]) / ".btrelay"; relay_tls.CERT = relay_tls.DIR/"cert.pem"; relay_tls.KEY = relay_tls.DIR/"key.pem"
import side_link, pc_monitor
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography import x509

class FakePhone:
    def __init__(self, name="Ao iPhone"):
        self.name = name; self.nonce = os.urandom(16); self.eph = ec.generate_private_key(ec.SECP256R1())
        self.tx = 0; self.rx = 0
    def hello(self):
        pub = self.eph.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
        self.pub = pub
        return b"J" + json.dumps({"type":"hello","v":1,"nonce":base64.b64encode(self.nonce).decode(),"eph":base64.b64encode(pub).decode(),"name":self.name}).encode()
    def auth(self, msg):
        a = json.loads(msg[1:]); der = base64.b64decode(a["cert"]); pc = base64.b64decode(a["eph"])
        fp = hashlib.sha256(der).hexdigest().upper()
        assert fp == relay_tls.fingerprint()
        cert = x509.load_der_x509_certificate(der)
        cert.public_key().verify(base64.b64decode(a["sig"]), side_link.INFO + self.nonce + self.pub + pc, ec.ECDSA(hashes.SHA256()))
        shared = self.eph.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), pc))
        self.aes = AESGCM(HKDF(algorithm=hashes.SHA256(), length=32, salt=self.nonce, info=side_link.INFO).derive(shared))
    def seal(self, obj):
        self.tx += 1
        return b"E" + self.tx.to_bytes(8,"big") + self.aes.encrypt(bytes([1,0,0,0])+self.tx.to_bytes(8,"big"), side_link.deflate(json.dumps(obj).encode()), None)
    def open(self, msg):
        n = int.from_bytes(msg[1:9],"big"); assert n > self.rx; self.rx = n
        return json.loads(side_link.inflate(self.aes.decrypt(bytes([2,0,0,0])+msg[1:9], msg[9:], None)))

def beatmsg(name, seq, frm, n):
    return {"name":name,"device":"MD990318","elapsed":seq,"hr":70,"rir":1.0,"from":frm,"beats":[[i,70,1.0] for i in range(frm,frm+n)],
            "fs":250,"waveStart":seq*250,"wave":[0]*250,"peaks":[],"sid":"abcd","seq":seq}

async def main():
    m = pc_monitor.Monitor()
    # --- 経路を Queue で直結(BLE と同じく分けて送る) ---
    to_pc, to_phone = asyncio.Queue(), asyncio.Queue()
    re_pc, re_ph = side_link.Reassembler(), side_link.Reassembler()
    async def recv(t):
        try: return await asyncio.wait_for(to_pc.get(), t)
        except asyncio.TimeoutError: return None
    async def send_raw(msg):
        for c in side_link.chunks(msg, 20):
            r = re_ph.feed(c)
            if r is not None: await to_phone.put(r)
    def phone_send(msg):
        for c in side_link.chunks(msg, 185):
            r = re_pc.feed(c)
            if r is not None: to_pc.put_nowait(r)
    task = asyncio.create_task(side_link.serve_link(m, "ble", recv, send_raw))
    ph = FakePhone()
    phone_send(ph.hello())
    ph.auth(await to_phone.get())
    phone_send(ph.seal({"name":ph.name,"hello":True}))
    await asyncio.sleep(0.05)
    print("links", m.links.values(), "status", m.link_status())
    assert m.mirror_links == 1 and len(m.units()) == 1 and m.units()[0]["empty"]
    phone_send(ph.seal(beatmsg(ph.name, 1, 0, 5)))
    phone_send(ph.seal({"ping": True}))
    await asyncio.sleep(0.05)
    u = m.units(); print("units", [(x["name"], x["device"], len(x["beats"])) for x in u])
    assert len(u) == 1 and len(u[0]["beats"]) == 5
    # 同じ番号の送り直し(別経路)は捨てる
    old = beatmsg(ph.name, 1, 0, 2)
    m.on_message(json.dumps(old), "ws")
    assert len(m.units()[0]["beats"]) == 5, "dedupe"
    # 同じ暗号文の送り直しは受け付けない
    replay = ph.seal(beatmsg(ph.name, 2, 5, 1)); phone_send(replay); phone_send(replay)
    await asyncio.sleep(0.05); assert len(m.units()[0]["beats"]) == 6
    # PC → iPhone の指示
    assert m.send_detect(0, {"threshold": 5.0}) is True
    cmd = ph.open(await asyncio.wait_for(to_phone.get(), 2)); print("cmd", cmd)
    assert cmd["cmd"] == "detect" and cmd["detect"]["threshold"] == 5.0
    # 壊れた暗号文は無視
    bad = bytearray(ph.seal(beatmsg(ph.name, 3, 6, 1))); bad[-1] ^= 1; phone_send(bytes(bad))
    await asyncio.sleep(0.05); assert len(m.units()[0]["beats"]) == 6
    # Wi-Fiに移った: 同じiPhoneがWi-Fiでもつながる → 空の枠は増えない
    m.link_open("ws", "wifi"); m.on_message(json.dumps({"name":ph.name,"hello":True}), "ws")
    print("units after wifi hello", len(m.units()), m.link_status())
    assert len(m.units()) == 1
    m.on_message(json.dumps(beatmsg(ph.name, 4, 6, 1)), "ws"); m.attach((ph.name,"MD990318"), "ws", None)
    phone_send(ph.seal({"bye": True}))
    await asyncio.wait_for(task, 2)
    u = m.units(); print("after bye", [(x["connected"], len(x["beats"])) for x in u], m.links)
    assert u[0]["connected"], "BLEが切れてもWi-Fiに移った心電計はつながったまま"
    # 未知のhello → 何もしない
    to_pc2 = asyncio.Queue(); to_pc2.put_nowait(b"Jnot json")
    async def recv2(t):
        try: return await asyncio.wait_for(to_pc2.get(), t)
        except asyncio.TimeoutError: return None
    await side_link.serve_link(m, "usb", recv2, send_raw)
    print("chunks single", side_link.chunks(b"abc", 20))
    if sys.platform != "win32":   # 偽のドライバに UNIXソケットを使うため
        await usb_test()
    print("ALL OK")

async def usb_test():
    """偽の usbmuxd(UNIXソケット)と偽のiPhoneの待ち受けで、USBの経路を通しで試す。"""
    path = tempfile.mktemp()
    phone_srv = {}
    async def phone_conn(reader, writer):
        # usbmux の Connect のあとは、生の通り道になる。ここで iPhone の役をする
        ph = FakePhone("USB iPhone")
        def put(msg): writer.write(struct.pack(">I", len(msg)) + msg)
        async def get():
            n = struct.unpack(">I", await reader.readexactly(4))[0]; return await reader.readexactly(n)
        put(ph.hello()); await writer.drain()
        ph.auth(await get())
        put(ph.seal({"name": ph.name, "hello": True})); put(ph.seal(beatmsg(ph.name, 1, 0, 3))); await writer.drain()
        phone_srv["done"] = True
        await asyncio.sleep(0.3)
        put(ph.seal({"bye": True})); await writer.drain()
    async def mux(reader, writer):
        head = await reader.readexactly(16); ln, ver, typ, tag = struct.unpack("<IIII", head)
        msg = plistlib.loads(await reader.readexactly(ln-16))
        def answer(obj):
            b = plistlib.dumps(obj); writer.write(struct.pack("<IIII", 16+len(b), 1, 8, tag)+b)
        if msg["MessageType"] == "ListDevices":
            answer({"DeviceList":[{"DeviceID":7,"Properties":{"ConnectionType":"USB"}}, {"DeviceID":8,"Properties":{"ConnectionType":"Network"}}]})
            await writer.drain(); writer.close(); return
        assert msg["MessageType"] == "Connect" and msg["DeviceID"] == 7 and msg["PortNumber"] == ((9753 & 0xFF) << 8 | 9753 >> 8), msg
        answer({"MessageType":"Result","Number":0}); await writer.drain()
        await phone_conn(reader, writer)
    srv = await asyncio.start_unix_server(mux, path)
    orig = side_link.Usbmux._open
    async def _open(self): return await asyncio.open_unix_connection(path)
    side_link.Usbmux._open = _open
    m = pc_monitor.Monitor()
    t = asyncio.create_task(side_link.run_usb(m))
    for _ in range(30):
        await asyncio.sleep(0.1)
        if m.units() and not m.units()[0].get("empty"): break
    u = m.units(); print("usb units", [(x["name"], len(x["beats"])) for x in u], m.link_status())
    assert u and u[0]["name"] == "USB iPhone" and len(u[0]["beats"]) == 3
    await asyncio.sleep(0.5)
    print("usb after bye", m.links, [x["connected"] for x in m.units()])
    t.cancel(); srv.close(); side_link.Usbmux._open = orig

asyncio.run(main())
