"""PCが直接、心電計(kokolog)に Bluetooth でつなぎ、生データを保存する。複数台に同時につなげる。
iPhoneを中継に使わない場合の経路。通常(既定)は iPhone を中継機にする(pc_receiver.py / pc_monitor.py)。

使い方:
    pip install bleak
    python pc_ble.py                     近くの kokolog を探して、見つけた分すべてにつなぐ
    python pc_ble.py --list              探すだけ(名前と電波の強さを出して終わる)
    python pc_ble.py kokolog-0012 kokolog-0031   名前を指定してつなぐ
    python pc_ble.py --max 3             最大3台まで

注意:
- 心電計は同時に1つの機器にしかつながらない。iPhoneにつながっている心電計は、PCからは見えない。
  PCでつなぐ心電計は、iPhoneアプリで切断しておく。
- PCでは解析しない(心拍数・RiRは出さない)。受信数と欠落の目安を表示し、生データを保存する。
- 保存形式は pc_receiver.py と同じ(1行に1件の JSON):
    {"t": 受信時刻, "kind": 1=心電 / 2=動き / 3=5秒ごと, "device": 製造番号(読めるまでは名前), "hex": BLEパケット}
- 書き込みは一切しない(通知の購読と、機器情報 0031 の読み出しだけ)。
"""
import argparse
import asyncio
import json
import time


def uuid(s):
    return f"0e97{s}-ec52-42ce-9075-c027350fb893"


KINDS = {uuid("0011"): 1, uuid("0012"): 2, uuid("0021"): 3}   # 心電 / 動き / 5秒ごと
INFO = uuid("0031")                                            # 機器情報 "FW/製造番号/モード/メモリ/電池"


def serial_from_info(data):
    """0031 の読み出し値から製造番号を取り出す。"""
    text = bytes(data).decode("utf-8", "replace")
    parts = text.split("/")
    return (parts[1] if len(parts) > 1 else text).strip().strip("\x00")


class Saver:
    """全台の受信データを1つのファイルに書く。"""

    def __init__(self, path):
        self.f = open(path, "a", encoding="utf-8")
        self.n = 0

    def write(self, kind, device, data):
        self.f.write(json.dumps({"t": time.time(), "kind": kind, "device": device, "hex": bytes(data).hex()}) + "\n")
        self.n += 1
        if self.n % 200 == 0:
            self.f.flush()

    def close(self):
        self.f.flush()
        self.f.close()


class Kokolog:
    """心電計1台。切れたら、その1台だけつなぎ直す。"""

    def __init__(self, ble_device, saver):
        self.dev = ble_device
        self.name = ble_device.name or ble_device.address
        self.serial = ""
        self.saver = saver
        self.counts = {1: 0, 2: 0, 3: 0}
        self.status = "接続中"

    @property
    def key(self):
        return self.serial or self.name

    def on_notify(self, kind):
        def handler(_char, data):
            self.counts[kind] += 1
            self.saver.write(kind, self.key, data)
        return handler

    async def run(self, stop):
        from bleak import BleakClient

        while not stop.is_set():
            lost = asyncio.Event()
            try:
                async with BleakClient(self.dev, disconnected_callback=lambda _c: lost.set()) as c:
                    try:
                        self.serial = serial_from_info(await c.read_gatt_char(INFO)) or self.serial
                    except Exception:
                        pass   # 機器情報が読めなくても受信は続ける
                    for u, kind in KINDS.items():
                        await c.start_notify(u, self.on_notify(kind))
                    self.status = "受信中"
                    stop_task = asyncio.ensure_future(stop.wait())
                    lost_task = asyncio.ensure_future(lost.wait())
                    await asyncio.wait([stop_task, lost_task], return_when=asyncio.FIRST_COMPLETED)
                    stop_task.cancel(); lost_task.cancel()
            except Exception as e:
                self.status = f"接続に失敗({type(e).__name__})"
            if not stop.is_set():
                self.status = "切れました。再接続します"
                await asyncio.sleep(2)


async def scan(seconds):
    from bleak import BleakScanner

    found = await BleakScanner.discover(timeout=seconds, return_adv=True)
    out = []
    for d, adv in found.values():
        name = adv.local_name or d.name or ""
        if name.lower().startswith("kokolog"):
            out.append((d, name, adv.rssi))
    return sorted(out, key=lambda x: -x[2])


async def main():
    ap = argparse.ArgumentParser(description="PCから直接、心電計(kokolog)につないで生データを保存する")
    ap.add_argument("names", nargs="*", help="つなぐ心電計の名前(省略すると見つけた分すべて)")
    ap.add_argument("--list", action="store_true", help="探すだけ")
    ap.add_argument("--max", type=int, default=0, help="つなぐ最大台数(0 は制限なし)")
    ap.add_argument("--scan", type=float, default=6.0, help="探す時間[秒](既定6)")
    args = ap.parse_args()

    print(f"心電計を探しています({args.scan:.0f}秒)...")
    found = await scan(args.scan)
    for _d, name, rssi in found:
        print(f"  {name}  {rssi} dBm")
    if args.list:
        return
    if args.names:
        want = {n.lower() for n in args.names}
        found = [f for f in found if f[1].lower() in want]
    if args.max > 0:
        found = found[: args.max]
    if not found:
        print("心電計が見つかりません。電源と、iPhoneにつながっていないかを確かめてください。")
        return

    path = time.strftime("direct_%Y%m%d_%H%M%S.jsonl")
    saver = Saver(path)
    devs = [Kokolog(d, saver) for d, _n, _r in found]
    for k, (_d, name, _r) in zip(devs, found):
        k.name = name
    print(f"{len(devs)}台につなぎます。保存先: {path}  (Ctrl+C で終了)")

    stop = asyncio.Event()
    tasks = [asyncio.ensure_future(k.run(stop)) for k in devs]
    try:
        while True:
            await asyncio.sleep(5)
            print(time.strftime("%H:%M:%S"), " | ".join(
                f"{k.key}: {k.status} 心電{k.counts[1]} 動き{k.counts[2]} 5秒{k.counts[3]}" for k in devs))
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        stop.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        saver.close()
        print("終了しました。保存先:", path)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
