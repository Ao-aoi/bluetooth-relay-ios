"""中継アプリ(ios_relay)からのデータをPCで受け取り、生のまま保存する簡易受け口。
使い方: pip install websockets zeroconf cryptography ; python pc_receiver.py
通信は暗号化する(TLS、relay_tls.py)。初回はiPhoneに出る確認コードが、ここに表示するコードと同じか確かめる。
iPhoneアプリにこのPCのIPアドレスを入れて「PCへの送信を始める」を押す。
形式(複数台対応): 1バイトの種類(0x80 + 0x01=心電 / 0x02=動き / 0x03=5秒ごと) + 1バイトの長さL + 心電計の識別子(製造番号, L バイト) + BLEパケット
旧形式: 1バイトの種類(0x01〜0x03) + BLEパケット(realtime/ネットワーク中継の仕様.md)。先頭バイトの最上位ビットで区別する。
保存する1行: {"t": 受信時刻, "kind": 種類(1〜3), "device": 心電計の識別子(旧形式なら ""), "hex": BLEパケット}
pc_ble.py(PCが直接心電計につなぐ)も同じ形式で保存する。"""

import asyncio, socket, time, json
import websockets
import relay_tls

OUT = None   # 保存先。main() で開く

def local_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1)); return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()

def parse(msg):
    """受け取った1件を (種類, 心電計の識別子, BLEパケット) に分ける。壊れていれば (None, None, None)。"""
    if not msg:
        return None, None, None
    if msg[0] & 0x80:   # 複数台対応の形式
        if len(msg) < 2 or len(msg) < 2 + msg[1]:
            return None, None, None
        n = msg[1]
        return msg[0] & 0x7F, msg[2:2 + n].decode("utf-8", "replace"), msg[2 + n:]
    return msg[0], "", msg[1:]   # 旧形式(1台だけのころ)


async def handler(ws):
    print("iPhone接続")
    n = 0
    async for msg in ws:
        if isinstance(msg, str):
            print("iPhone:", msg)
            if "buffered=" in msg and not msg.endswith("=0"):
                await ws.send("pull")   # ためてあるデータを全部送らせる
            continue
        kind, device, packet = parse(msg)
        if kind is None:
            continue
        OUT.write(json.dumps({"t": time.time(), "kind": kind, "device": device, "hex": packet.hex()}) + "\n")
        n += 1
        if n % 100 == 0:
            OUT.flush(); print("受信", n)
        # TODO: NetworkSource へ (kind, device, packet) を渡す
    OUT.flush(); print("iPhone切断")

async def main():
    relay_tls.console_utf8()
    global OUT
    OUT = open(time.strftime("relay_%Y%m%d_%H%M%S.jsonl"), "a", encoding="utf-8")
    ip = local_ip()
    zc = None
    try:  # iPhoneアプリが自動でこのPCを見つけられるように知らせる(Bonjour)
        from zeroconf import ServiceInfo
        from zeroconf.asyncio import AsyncZeroconf
        zc = AsyncZeroconf()
        await zc.async_register_service(ServiceInfo(
            "_btrelay._tcp.local.", f"{socket.gethostname()}._btrelay._tcp.local.",
            addresses=[socket.inet_aton(ip)], port=9750))
    except ImportError:
        print("(自動検出には pip install zeroconf が必要です。IPの手入力は使えます)")
    ctx = relay_tls.server_context()
    async with websockets.serve(handler, "0.0.0.0", 9750, ssl=ctx):
        print("待機中。PCのIP:", ip, " 確認コード:", relay_tls.code())
        try:
            await asyncio.Future()
        finally:
            if zc:
                await zc.async_close()

if __name__ == "__main__":
    asyncio.run(main())
