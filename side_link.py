"""Wi-Fiでつながらないときの補助の経路。iPhoneの解析結果を、USBケーブルかBluetoothで直接受け取る(pc_monitor から使う)。

順番は iPhone アプリが決める: Wi-Fi(9751) → USBケーブル → Bluetooth。Wi-Fiでつながっている間は、
iPhoneはUSBもBluetoothも使わない(待ち受けもしない)。PCはどの経路でも同じ画面に出す。

- USB: Appleのドライバ(Windowsでは「Appleデバイス」アプリかiTunes)が入っていれば、そのしくみ(usbmux)で
  iPhoneアプリの待ち受け(9753)につなぐ。テザリングは使わない。iPhoneで「このコンピュータを信頼」が要る。
- Bluetooth: iPhoneアプリが周辺機器として知らせを出すので、PCがそれを見つけてつなぐ(bleak を使う)。

どちらの経路も、中身は暗号化する(Wi-FiのTLSと同じPCの証明書を使う)。
1. つながると、iPhoneが一時的な鍵(ECDH P-256)と乱数を送る。
2. PCは自分の一時的な鍵と、PCの証明書、それらへの署名(PCの秘密鍵 ~/.btrelay/key.pem)を返す。
3. iPhoneは証明書の指紋が覚えたPCかを確かめ(初めてなら確認コードを出す)、署名を確かめる。
4. 両方で同じ共通鍵を作り(ECDH → HKDF-SHA256)、以後のメッセージは AES-GCM で暗号化する。

メッセージの形(1つ分):
- b"J" + JSON              手順1・2(暗号化しない。秘密は入っていない)
- b"E" + 番号(8バイト) + 暗号文   以後全部。中身は JSON を raw deflate で縮めたもの。
  番号は送るたびに1ずつ増やし、受け取る側は前より大きいものだけを受け付ける(同じものの送り直しを防ぐ)。
Bluetoothでは1回に送れる長さが短いので、先頭1バイト(1=始まり, 2=終わり)を付けて分ける。
USBでは長さ(4バイト)を前に付ける。
"""
import asyncio
import base64
import json
import os
import plistlib
import struct
import sys
import zlib

import relay_tls

SERVICE = "8e3f1a00-5d6b-4c7e-9a21-6f0b2c4d7e01"   # iPhoneアプリが出す知らせ
DATA = "8e3f1a01-5d6b-4c7e-9a21-6f0b2c4d7e01"      # iPhone → PC(通知)
CMD = "8e3f1a02-5d6b-4c7e-9a21-6f0b2c4d7e01"       # PC → iPhone(書き込み)
USB_PORT = 9753                                     # iPhoneアプリの待ち受け(USBケーブル経由でだけ使う)
INFO = b"btrelay-link-v1"
TO_PC, TO_PHONE = 1, 2
MAX_MESSAGE = 4 * 1024 * 1024


def b64(b):
    return base64.b64encode(b).decode()


def deflate(b):
    c = zlib.compressobj(6, zlib.DEFLATED, -15)
    return c.compress(b) + c.flush()


def inflate(b):
    return zlib.decompress(b, -15)


class Session:
    """1本のつながりの暗号化。PCの秘密鍵で名乗り、iPhoneと共通鍵を作る。"""

    def __init__(self):
        from cryptography.hazmat.primitives import serialization
        import ssl
        relay_tls.server_context()   # 鍵と証明書が無ければ作る
        self.cert = ssl.PEM_cert_to_DER_cert(relay_tls.CERT.read_text())
        self.key = serialization.load_pem_private_key(relay_tls.KEY.read_bytes(), None)
        self.aes = None
        self.tx = 0
        self.rx = 0

    def answer(self, hello):
        """iPhoneの最初のメッセージ(hello)への返事を作り、共通鍵を用意する。"""
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        from cryptography.hazmat.primitives.kdf.hkdf import HKDF
        nonce = base64.b64decode(hello["nonce"])
        phone = base64.b64decode(hello["eph"])
        if len(nonce) != 16 or len(phone) != 65:
            raise ValueError("hello の形が違います")
        mine = ec.generate_private_key(ec.SECP256R1())
        pub = mine.public_key().public_bytes(serialization.Encoding.X962,
                                              serialization.PublicFormat.UncompressedPoint)
        sig = self.key.sign(INFO + nonce + phone + pub, ec.ECDSA(hashes.SHA256()))
        shared = mine.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), phone))
        key = HKDF(algorithm=hashes.SHA256(), length=32, salt=nonce, info=INFO).derive(shared)
        self.aes = AESGCM(key)
        return b"J" + json.dumps({"type": "auth", "cert": b64(self.cert), "eph": b64(pub), "sig": b64(sig)}).encode()

    @staticmethod
    def _nonce(direction, n):
        return bytes([direction, 0, 0, 0]) + n.to_bytes(8, "big")

    def open(self, msg):
        """iPhoneからの暗号化されたメッセージを開く。開けない・古い番号なら None。"""
        if self.aes is None or len(msg) < 9 + 16 or msg[:1] != b"E":
            return None
        n = int.from_bytes(msg[1:9], "big")
        if n <= self.rx:
            return None
        try:
            plain = self.aes.decrypt(self._nonce(TO_PC, n), msg[9:], None)
        except Exception:
            return None
        self.rx = n
        return inflate(plain).decode("utf-8")

    def seal(self, text):
        self.tx += 1
        body = self.aes.encrypt(self._nonce(TO_PHONE, self.tx), deflate(text.encode("utf-8")), None)
        return b"E" + self.tx.to_bytes(8, "big") + body


# Bluetooth の分け方: 先頭1バイト 1=始まり 2=終わり(1つで収まるときは3)

def chunks(msg, size):
    size = max(2, size)
    step = size - 1
    parts = [msg[i:i + step] for i in range(0, len(msg), step)] or [b""]
    out = []
    for i, p in enumerate(parts):
        flag = (1 if i == 0 else 0) | (2 if i == len(parts) - 1 else 0)
        out.append(bytes([flag]) + p)
    return out


class Reassembler:
    def __init__(self):
        self.buf = None

    def feed(self, chunk):
        """分けて届いたものをつなぐ。1つ分そろったらそれを返す。"""
        if not chunk:
            return None
        flag, body = chunk[0], chunk[1:]
        if flag & 1:
            self.buf = bytearray()
        if self.buf is None:
            return None       # 始まりを取りこぼした分は捨てる
        self.buf += body
        if len(self.buf) > MAX_MESSAGE:
            self.buf = None
            return None
        if flag & 2:
            out, self.buf = bytes(self.buf), None
            return out
        return None


class Link:
    """補助の経路の1本。pc_monitor からは WebSocket と同じように見える(send でPCからの指示を送る)。"""

    def __init__(self, kind, session, send_raw):
        self.kind = kind          # "usb" / "ble"
        self.session = session
        self.send_raw = send_raw

    async def send(self, text):
        await self.send_raw(self.session.seal(text))


async def serve_link(monitor, kind, recv, send_raw):
    """どちらの経路でも同じ手順。recv(秒) は次のメッセージ(届かなければ None)、send_raw はメッセージを送る。"""
    session = Session()
    msg = await recv(10)
    if not msg or msg[:1] != b"J":
        return
    try:
        hello = json.loads(msg[1:])
        if hello.get("type") != "hello":
            return
        reply = session.answer(hello)
    except (ValueError, KeyError, TypeError):
        return
    await send_raw(reply)
    link = Link(kind, session, send_raw)
    loop = asyncio.get_running_loop()
    opened = False
    keys = set()
    try:
        while True:
            # iPhoneが確認コードの照合を待っている間は長めに待つ。つながった後は5秒ごとに知らせが届く
            msg = await recv(20 if opened else 90)
            if msg is None:
                break
            text = session.open(msg)
            if text is None:
                continue
            if not opened:      # iPhoneがこのPCを確かめた。ここで「つながった」にする
                opened = True
                monitor.link_open(link, kind, str(hello.get("name") or "スマホ"))
            try:
                obj = json.loads(text)
            except ValueError:
                continue
            if obj.get("ping"):
                continue
            if obj.get("bye"):  # Wi-Fiなど別の経路に移った
                break
            key = monitor.on_message(text, link)
            if key is None:
                continue
            monitor.attach(key, link, loop)
            keys.add(key)
    finally:
        if opened:
            monitor.link_close(link)
            monitor.on_close(keys, link)


# ---- Bluetooth ----

def check_ble():
    """exe に Bluetooth の部品(bleak と Windows の winrt)が入っているか確かめる(CIで使う)。足りなければ ImportError。"""
    from bleak import BleakClient, BleakScanner  # noqa: F401
    if sys.platform == "win32":
        from bleak.backends.winrt.client import BleakClientWinRT  # noqa: F401
        from bleak.backends.winrt.scanner import BleakScannerWinRT  # noqa: F401
    return True


async def run_ble(monitor):
    """iPhoneアプリの知らせを探し続け、見つけたらつなぐ。bleak が無い・Bluetoothが無いPCでは何もしない。"""
    try:
        from bleak import BleakClient, BleakScanner
    except ImportError:
        monitor.side_note("ble", "Bluetoothの補助は使えません(bleak が入っていません)")
        return
    active = {}

    async def one(device):
        q = asyncio.Queue()
        re = Reassembler()
        lock = asyncio.Lock()

        def on_notify(_, data):
            m = re.feed(bytes(data))
            if m is not None:
                q.put_nowait(m)

        client = BleakClient(device, services=[SERVICE], disconnected_callback=lambda _c: q.put_nowait(None))
        try:
            await client.connect(timeout=15)
            await client.start_notify(DATA, on_notify)
            size = max(20, (getattr(client, "mtu_size", 23) or 23) - 3)

            async def recv(t):
                try:
                    return await asyncio.wait_for(q.get(), t)
                except asyncio.TimeoutError:
                    return None

            async def send_raw(msg):
                async with lock:   # 分けた分が他の送信と混ざらないように
                    for c in chunks(msg, size):
                        await client.write_gatt_char(CMD, c, response=True)

            await serve_link(monitor, "ble", recv, send_raw)
        except Exception as e:  # 途中で離れた、など。少し後にまた探す
            print("Bluetooth:", type(e).__name__, e)
        finally:
            try:
                await client.disconnect()
            except Exception:
                pass
            active.pop(device.address, None)

    while True:
        try:
            found = await BleakScanner.discover(timeout=4.0, service_uuids=[SERVICE])
            monitor.side_note("ble", "")
        except Exception as e:  # Bluetoothが無い・オフ
            monitor.side_note("ble", f"Bluetoothの補助は使えません({type(e).__name__}: {str(e)[:60]})")
            await asyncio.sleep(15)
            continue
        for d in found:
            if d.address not in active:
                active[d.address] = asyncio.create_task(one(d))
        await asyncio.sleep(1)


# ---- USB(usbmux) ----

class Usbmux:
    """Appleのドライバ(usbmuxd / Apple Mobile Device Service)と話す。WindowsではTCP 27015、mac/Linuxでは /var/run/usbmuxd。"""

    def __init__(self):
        self.tag = 0

    async def _open(self):
        if sys.platform == "win32":
            return await asyncio.open_connection("127.0.0.1", 27015)
        return await asyncio.open_unix_connection("/var/run/usbmuxd")

    async def _ask(self, reader, writer, msg):
        self.tag += 1
        body = plistlib.dumps({"ClientVersionString": "btrelay", "ProgName": "btrelay", **msg})
        writer.write(struct.pack("<IIII", 16 + len(body), 1, 8, self.tag) + body)
        await writer.drain()
        head = await reader.readexactly(16)
        length = struct.unpack("<IIII", head)[0]
        return plistlib.loads(await reader.readexactly(length - 16))

    async def devices(self):
        reader, writer = await self._open()
        try:
            r = await self._ask(reader, writer, {"MessageType": "ListDevices"})
        finally:
            writer.close()
        return [d["DeviceID"] for d in r.get("DeviceList", [])
                if d.get("Properties", {}).get("ConnectionType") == "USB"]

    async def connect(self, device_id, port):
        """iPhoneの port へつなぐ。つながれば (reader, writer)、iPhoneが待ち受けていなければ None。"""
        reader, writer = await self._open()
        swapped = ((port & 0xFF) << 8) | (port >> 8)   # 上位と下位のバイトを入れ替えて渡す決まり
        r = await self._ask(reader, writer, {"MessageType": "Connect", "DeviceID": device_id, "PortNumber": swapped})
        if r.get("Number") != 0:
            writer.close()
            return None
        return reader, writer


async def run_usb(monitor):
    """ケーブルでつながったiPhoneを探し続け、アプリが待ち受けていればつなぐ。ドライバが無ければ何もしない。"""
    mux = Usbmux()
    active = {}

    async def one(device_id, reader, writer):
        lock = asyncio.Lock()

        async def recv(t):
            try:
                head = await asyncio.wait_for(reader.readexactly(4), t)
                n = struct.unpack(">I", head)[0]
                if n > MAX_MESSAGE:
                    return None
                return await asyncio.wait_for(reader.readexactly(n), 30)
            except (asyncio.TimeoutError, asyncio.IncompleteReadError, ConnectionError, OSError):
                return None

        async def send_raw(msg):
            async with lock:
                writer.write(struct.pack(">I", len(msg)) + msg)
                await writer.drain()

        try:
            await serve_link(monitor, "usb", recv, send_raw)
        except Exception as e:
            print("USB:", type(e).__name__, e)
        finally:
            writer.close()
            active.pop(device_id, None)

    while True:
        try:
            ids = await mux.devices()
            monitor.side_note("usb", "")
        except (OSError, asyncio.IncompleteReadError):   # ドライバが無い・止まっている
            monitor.side_note("usb", "USBの補助は使えません(Appleのドライバが見つかりません)")
            await asyncio.sleep(15)
            continue
        for i in ids:
            if i in active:
                continue
            try:
                conn = await mux.connect(i, USB_PORT)
            except (OSError, asyncio.IncompleteReadError):
                conn = None
            if conn:
                active[i] = asyncio.create_task(one(i, *conn))
        await asyncio.sleep(3)


def start(monitor):
    """pc_monitor の受信用のイベントループの中で、両方の経路を探し始める。"""
    if os.environ.get("BTRELAY_NO_SIDE"):
        return []
    return [asyncio.create_task(run_usb(monitor)), asyncio.create_task(run_ble(monitor))]
