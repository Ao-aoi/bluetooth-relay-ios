"""iPhoneアプリの心電図と解析結果(心拍数・RiR)をPCのウィンドウに表示する。複数のiPhone・複数の心電計を同時に表示できる。
ウィンドウの上に心電図を横長に出し、その下に (iPhone名, 心電計) ごとに1行で心拍数とRiRを出す。
PCでは解析しない。iPhoneが計算した値をそのまま描く(心電図は見やすいよう、基線のゆれだけを取って描く)。

心電図の切り替え:
    上の「全部」「1」「2」…をクリックする。キーなら 0 または a = 全部、1〜9 = その台、← → = 順に切り替え。
    「全部」で心電図をクリックするとその台だけを大きく出し、もう一度クリックすると「全部」に戻る。
    下の行の名前をクリックしても、その台に切り替わる。

R波の検出の設定(T波・U波をR波と数えてしまうとき):
    1台を選ぶと、ウィンドウの下の端に設定が出る。[−] [+] などを押すと、その心電計のiPhoneに指示が届き、
    その後に見つかるR波から効く(心電図の▼で確かめる)。iPhoneの接続タブの「R波の検出」と同じ設定。
        最短      R波どうしの最短の間隔。T波を拾うときは 360〜400 ms に上げる(数えられる最大の心拍数が下がる)
        小さい波  直近のR波のこの割合より小さい山を捨てる。T波を拾うときは 50〜60% に
        しきい値  上げると小さな山を拾いにくくなる
        向き      R波が下向きに見えるときは「下」に

使い方:
    pip install websockets zeroconf matplotlib cryptography
    python pc_monitor.py            (表示する時間を変えるとき: python pc_monitor.py --minutes 30 --ecg-seconds 10)
iPhoneアプリの「接続」タブでこのPCを選び、「PCに解析結果を表示」を始める。

通信: WebSocket(TLSで暗号化、relay_tls.py)、ポート9751。初回はiPhoneに出る確認コードが、ウィンドウのコードと同じか確かめる。
生データ(iPhoneの「PCへの送信」、ポート9750)もこのプログラムで受け取り、pc_receiver.py と同じ形式で
relay_日付_時刻.jsonl に保存する。pc_receiver を別に起動する必要はない(起動していれば、生データはそちらが受け取る)。
注意: iPhoneは心電計のデータがあるときだけ解析結果を送る。心電計をiPhoneにつなぐまでは、つながっていても台は出ない。
iPhoneは1秒に1回、JSONの文字メッセージを1つ送る。
    name      iPhoneの名前
    device    心電計の製造番号(読めるまでは名前)。1台のiPhoneに複数の心電計をつなぐと、心電計ごとに届く
    elapsed   測定開始からの経過秒
    hr, rir   最新の心拍数[bpm]とRiR(まだ無ければ null)
    validSec, validSpan   RiRが出るまでに溜まった秒数と、必要な秒数
    quality   信号品質 0=良好 / 1=注意 / 2=不良(まだ無ければ null)
    state     安静 / 軽い動き / 運動 / 不明
    from      beats の先頭が何拍目か。PCは、持っている拍のうち from 以降をこの beats で置き換える
    beats     [経過秒, 心拍数, RiRまたはnull] の並び
    fs        心電図のサンプリング周波数[Hz](250)
    waveStart wave の先頭のサンプルの通し番号(測定開始から数える)
    wave      前回の後に届いた心電図(記録値そのまま)。つながった直後は直近10秒ぶん
    peaks     直近3秒に見つかったR波のサンプルの通し番号
    detect    R波の検出の設定 {minRR(ミリ秒), threshold, polarity(up/down/both), ampGate(0〜0.9), default, dropped}
PCからは、R波の検出の設定を変える指示を送る(1台を選んで、下の端のボタンを押したとき)。
    {"cmd": "detect", "device": 心電計の製造番号, "detect": {変える項目だけ。"reset": true で既定に戻す}}
古いiPhoneアプリからは fs / waveStart / wave / peaks / detect が届かない。そのときは心電図の欄や下の端に、その旨を出す。
"""
import argparse
import asyncio
import collections
import json
import os
import socket
import sys
import threading
import time

import relay_tls

PORT = 9751
RELAY_PORT = 9750     # 生データ(BLEパケットそのまま)の受け口。pc_receiver.py と同じ
QUALITY = {0: ("良好", "green"), 1: ("注意", "darkorange"), 2: ("不良", "red")}
STATE_COLORS = {"安静": "green", "軽い動き": "darkorange", "運動": "red"}
UNIT_COLORS = ["#d62728", "#1f77b4", "#2ca02c", "#9467bd", "#ff7f0e", "#8c564b", "#e377c2", "#17becf", "#7f7f7f"]
WAVE_KEEP = 15.0      # 心電図を手元に持つ長さ[秒]
ECG_DELAY = 1.3       # 心電図を何秒遅れで流すか。iPhoneは1秒ごとにまとめて送るので、少し遅らせて途切れなく流す
FAST_MS = 200         # 心電図を動かす間隔[ミリ秒]
FULL_EVERY = 5        # この回数に1回、ウィンドウ全体を描き直す(=1秒に1回)
POLARITY = {"up": "上", "down": "下", "both": "上下とも"}


def unit_color(i):
    return UNIT_COLORS[i % len(UNIT_COLORS)]


class Phone:
    """心電計1台ぶん(iPhone名と心電計の組)の受信内容。"""

    def __init__(self, name):
        self.name = name
        self.base = 0            # beats[0] が何拍目か
        self.beats = []          # [経過秒, 心拍数, RiRまたはNone]
        self.last = {}           # 最後に受け取ったメッセージ(beats を除く)
        self.connected = True
        self.received = time.time()
        self.device = ""         # いちばん新しい心電計の識別子そのまま(PCからの指示はこれで送る)
        self.fs = 250
        self.wave = collections.deque(maxlen=int(WAVE_KEEP * self.fs))
        self.wave_end = None     # wave の最後のサンプルの次の通し番号(まだ届いていなければ None)
        self.wave_time = 0.0     # wave_end のサンプルが届いた時刻
        self.peaks = collections.deque(maxlen=200)
        self.rejected = {}       # R波と数えなかった山: 通し番号 → 理由(interval / small / threshold)
        self.sent_detect = None  # PCから送ったR波の検出の設定(iPhoneの返事が届くまで、これを出す)
        self.sent_time = 0.0

    def add_wave(self, start, samples, fs):
        """心電図のかたまりを足す。つながり直しで重なった分は捨て、続かないときは持ち直す。"""
        if fs != self.fs:
            self.fs = fs
            self.wave = collections.deque(maxlen=int(WAVE_KEEP * fs))
            self.wave_end = None
        end = start + len(samples)
        if self.wave_end is None or end < self.wave_end or start - self.wave_end > self.wave.maxlen:
            self.wave.clear()        # 初めて届いた、iPhoneで測定をやり直した、など
            self.peaks.clear()
            self.wave.extend(samples)
        elif start >= self.wave_end:
            self.wave.extend([float("nan")] * (start - self.wave_end))   # 届かなかった分は空ける
            self.wave.extend(samples)
        else:
            self.wave.extend(samples[self.wave_end - start:])
        self.wave_end = end
        self.wave_time = time.time()

    def update(self, msg):
        wave, start = msg.pop("wave", None), msg.pop("waveStart", None)
        peaks = msg.pop("peaks", None) or []
        rejected = msg.pop("rejected", None)
        if wave is not None and start is not None:
            self.add_wave(int(start), [float(v) for v in wave], int(msg.get("fs") or 250))
            for pk in peaks:
                if not self.peaks or pk > self.peaks[-1]:
                    self.peaks.append(int(pk))
            if rejected is not None and self.wave_end is not None:
                # 直近3秒ぶんは毎回送り直してくるので、その範囲は置き換える
                cut = self.wave_end - 3 * self.fs
                old = self.wave_end - len(self.wave)
                self.rejected = {g: r for g, r in self.rejected.items() if old <= g < cut}
                for item in rejected:
                    try:
                        self.rejected[int(item[0])] = str(item[1])
                    except (TypeError, ValueError, IndexError):
                        pass
        new = msg.pop("beats", [])
        i = int(msg.get("from", 0)) - self.base
        if 0 <= i <= len(self.beats):
            self.beats[i:] = new
        else:                    # つながり直した後など、手元の拍と続かないとき
            self.base = int(msg.get("from", 0))
            self.beats = list(new)
        self.last = msg
        self.received = time.time()


STALE_SEC = 10   # この秒数データが届かなければ、スマホとの接続が残っていても「切断」として出す
HOLD_SEC = 15    # 製造番号が読める前の仮の枠(kokologECGなど)は、この秒数データが来なければ消す


def is_placeholder(device):
    """製造番号が読める前の、仮の識別子か。スマホは製造番号を読むまで心電計の名前(kokologECG)を送ってくる。"""
    d = device.strip()
    return not d or ("SN" not in d and d.lower().startswith("kokolog"))


class Monitor:
    """受信した内容を (iPhone名, 心電計) ごとに持つ。受信は別スレッド、描画はメインスレッド。"""

    def __init__(self):
        self.phones = {}
        self.conns = {}          # (iPhone名, 心電計) → (WebSocket, そのイベントループ)。PCからの指示を送るのに使う
        self.lock = threading.Lock()
        # iPhoneとのつながり。心電計のデータが届く前でも「つながった」ことを画面に出すのに使う
        self.links = {}          # 解析結果の接続 → [経路("wifi"/"usb"/"ble"), iPhone名]
        self.relay_links = 0     # 生データ(9750)でつながっているiPhoneの数
        self.relay_count = 0     # 保存した生データの件数
        self.relay_path = None   # 生データの保存先
        self.relay_note = ""     # 生データを受け取れないときの理由
        self.empty = {}          # 接続 → iPhone名。つながったが心電計のデータがまだ届いていないiPhone(空の枠を出す)
        self.seen = {}           # (iPhone名, 心電計) → (送り元の印, 最後の番号)。経路を切り替えたときの重複を捨てる
        self.side_notes = {}     # USB・Bluetoothの補助が使えないときの理由

    @property
    def mirror_links(self):
        """解析結果でつながっている接続の数(Wi-Fi・USB・Bluetoothの合計)。"""
        return len(self.links)

    def link_open(self, link, kind, name="スマホ"):
        with self.lock:
            self.links[link] = [kind, name]
            self.empty[link] = name   # 名前が届くまでは「iPhone」

    def link_close(self, link):
        with self.lock:
            self.links.pop(link, None)
            self.empty.pop(link, None)

    def route_note(self):
        """Wi-Fiの代わりの経路でつながっている数。無ければ空文字(画面の上に添える)。"""
        with self.lock:
            kinds = [k for k, _ in self.links.values()]
        parts = [f"{label} {kinds.count(k)}台" for k, label in (("usb", "USB"), ("ble", "Bluetooth")) if k in kinds]
        return " / ".join(parts)

    def side_note(self, kind, text):
        with self.lock:
            if text:
                self.side_notes[kind] = text
            else:
                self.side_notes.pop(kind, None)

    def empty_items(self):
        """空の枠に出すiPhone(接続, 名前)。同じiPhoneが2つの経路でつながっていても1つにし、
        心電計のデータが届いているiPhoneは出さない。呼ぶ側で lock を取っておく。"""
        names = {k[0] for k, p in self.phones.items() if self.alive(p)}
        out, seen = [], set()
        for link, name in self.empty.items():
            if name in names or name in seen:
                continue
            seen.add(name)
            out.append((link, name))
        return out

    def link_status(self):
        """待機中の画面に出す、iPhoneとのつながりの説明。"""
        with self.lock:
            m = len({name for _, name in self.links.values()})
            routes = {}
            for kind, _ in self.links.values():
                routes[kind] = routes.get(kind, 0) + 1
            r, c, note = self.relay_links, self.relay_count, self.relay_note
            side = [t for t in self.side_notes.values()]
        lines = []
        if m:
            lines.append(f"スマホ {m}台とつながりました。心電計をスマホにつなぐと、ここに表示されます")
            via = [f"{label} {routes[k]}台" for k, label in (("usb", "USBケーブル"), ("ble", "Bluetooth")) if routes.get(k)]
            if via:
                lines.append("Wi-Fiの代わりに使っている経路: " + " / ".join(via))
        if r or c:
            lines.append(f"生データを受信中({c}件を保存)" if r else f"生データ {c}件を保存しました")
        if note:
            lines.append(note)
        if not m:
            lines += side
        return lines

    def attach(self, key, ws, loop):
        with self.lock:
            self.conns[key] = (ws, loop)

    def detect_of(self, i):
        """i台目のR波の検出の設定。送ったばかりならその値、届いていなければ None。"""
        with self.lock:
            ps = list(self.phones.values())
            if i >= len(ps):
                return None
            p = ps[i]
            if p.sent_detect is not None and time.time() - p.sent_time < 3:
                return dict(p.sent_detect)
            d = p.last.get("detect")
            return dict(d) if isinstance(d, dict) else None

    def send_detect(self, i, change):
        """i台目の心電計のiPhoneへ、R波の検出の設定を変える指示を送る。送れたら True。"""
        import asyncio as aio
        with self.lock:
            keys = list(self.phones.keys())
            if i >= len(keys):
                return False
            key = keys[i]
            p = self.phones[key]
            conn = self.conns.get(key)
            if conn is None or not self.alive(p) or not key[1]:
                return False
            cur = p.sent_detect if (p.sent_detect is not None and time.time() - p.sent_time < 3) else p.last.get("detect")
            if isinstance(cur, dict):
                if change.get("reset"):
                    p.sent_detect = dict(minRR=261.0, threshold=4.0, polarity="up", ampGate=0.0, default=True, dropped=0)
                else:
                    p.sent_detect = {**cur, **change, "default": False}
                p.sent_time = time.time()
        ws, loop = conn
        text = json.dumps({"cmd": "detect", "device": p.device or key[1], "detect": change})
        aio.run_coroutine_threadsafe(ws.send(text), loop)
        return True

    def on_message(self, text, link=None):
        msg = json.loads(text)
        name = str(msg.get("name") or "スマホ")
        device = str(msg.get("device") or "")
        # 識別子には電池残量なども入っていて、つなぎ直すと変わる。製造番号だけで1台とみなし、同じ枠に戻す
        key = (name, device if is_placeholder(device) else serial_of(device))
        with self.lock:
            if msg.get("hello"):   # つながった知らせ(名前だけ)。心電計のデータが届くまで空の枠を出す
                if link is not None and link in self.empty:
                    self.empty[link] = name
                if link in self.links:
                    self.links[link][1] = name
                return None
            self.empty.pop(link, None)
            sid, seq = msg.get("sid"), msg.get("seq")
            if sid is not None and isinstance(seq, int):
                last = self.seen.get(key)
                if last and last[0] == sid and seq <= last[1]:
                    return key      # 別の経路で先に届いた分。もう反映してあるので捨てる
                self.seen[key] = (sid, seq)
            p = self.phones.get(key)
            if p is None:
                p = self.phones[key] = Phone(name)
            p.name = f"{name} / {device}" if device else name
            p.device = device
            p.connected = True
            p.update(msg)
            if not is_placeholder(device):
                self._prune(name)
        return key

    def _prune(self, name=None):
        """製造番号が読める前の仮の枠を片付ける。同じスマホから製造番号つきで届き始めたら、少し待って消す。
        どのスマホでも、しばらく届かない仮の枠は消す。呼ぶ側で lock を取っておく。"""
        now = time.time()
        for k, p in list(self.phones.items()):
            if not is_placeholder(k[1]):
                continue
            idle = now - p.received
            if idle > HOLD_SEC or (k[0] == name and idle > 3):
                self._drop(k)

    def _drop(self, k):
        self.phones.pop(k, None)
        self.conns.pop(k, None)
        self.seen.pop(k, None)

    def alive(self, p, now=None):
        """その心電計のデータが今も届いているか。スマホとの接続が残っていても、しばらく届かなければ切断とみなす。"""
        return p.connected and (now or time.time()) - p.received < STALE_SEC

    def clear_disconnected(self):
        """切断した心電計の枠をまとめて消す。消した数を返す。"""
        with self.lock:
            now = time.time()
            gone = [k for k, p in self.phones.items() if not self.alive(p, now)]
            for k in gone:
                self._drop(k)
            return len(gone)

    def disconnected_count(self):
        with self.lock:
            now = time.time()
            return sum(1 for p in self.phones.values() if not self.alive(p, now))

    def on_close(self, keys, link=None):
        """接続が切れた。その心電計が、もう別の経路(いまの送り先)に移っていれば、つながったままにする。"""
        with self.lock:
            for k in keys:
                conn = self.conns.get(k)
                if link is not None and conn is not None and conn[0] is not link:
                    continue
                if k in self.phones:
                    self.phones[k].connected = False

    def snapshot(self):
        with self.lock:
            self._prune()
            now = time.time()
            out = [(p.name, list(p.beats), dict(p.last), self.alive(p, now)) for p in self.phones.values()]
            # 心電計のデータがまだ無いiPhoneは空の枠(古い画面でも同じ)
            out += [(name, [], {"empty": True}, True) for _, name in self.empty_items()]
            return out

    def units(self):
        """新しい画面(monitor_app.py)用に、1台ぶんの内容をまとめて写す。"""
        with self.lock:
            self._prune()
            now = time.time()
            out = []
            for (name, device), p in self.phones.items():
                out.append(dict(key=(name, device), name=name, device=p.device or device, beats=list(p.beats), last=dict(p.last),
                                connected=self.alive(p, now), wave=list(p.wave), wave_end=p.wave_end, wave_time=p.wave_time,
                                fs=p.fs, peaks=list(p.peaks), rejected=dict(p.rejected)))
            # 心電計のデータがまだ無いiPhoneは、製造番号も信号も空の枠にする(後ろに足すので、上の番号はずれない)
            for link, name in self.empty_items():
                out.append(dict(key=("", "empty", id(link)), name=name, device="", beats=[], last={}, connected=True,
                                wave=[], wave_end=None, wave_time=0.0, fs=130, peaks=[], rejected={}, empty=True))
            return out

    def waves(self):
        """心電図を描くのに要る分だけを写す。[(心電図, 最後の通し番号, 届いた時刻, fs, R波, つながっているか)]"""
        with self.lock:
            now = time.time()
            return [(list(p.wave), p.wave_end, p.wave_time, p.fs, list(p.peaks), self.alive(p, now))
                    for p in self.phones.values()] + [([], None, 0.0, 130, [], True) for _ in self.empty_items()]


def local_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def parse_relay(msg):
    """生データ1件を (種類, 心電計の識別子, BLEパケット) に分ける(pc_receiver.py と同じ)。壊れていれば (None, None, None)。"""
    if not msg:
        return None, None, None
    if msg[0] & 0x80:   # 複数台対応の形式
        if len(msg) < 2 or len(msg) < 2 + msg[1]:
            return None, None, None
        n = msg[1]
        return msg[0] & 0x7F, msg[2:2 + n].decode("utf-8", "replace"), msg[2 + n:]
    return msg[0], "", msg[1:]   # 旧形式(1台だけのころ)


async def serve_relay(monitor, ctx, port=RELAY_PORT):
    """iPhoneの「PCへの送信」(生データ)を受け取り、pc_receiver.py と同じ形式で保存する。"""
    import websockets
    out = None

    async def handler(ws):
        nonlocal out
        with monitor.lock:
            monitor.relay_links += 1
        try:
            async for msg in ws:
                if isinstance(msg, str):
                    if "buffered=" in msg and not msg.endswith("=0"):
                        await ws.send("pull")   # ためてあるデータを全部送らせる
                    continue
                kind, device, packet = parse_relay(msg)
                if kind is None:
                    continue
                if out is None:
                    path = os.path.abspath(time.strftime("relay_%Y%m%d_%H%M%S.jsonl"))
                    out = open(path, "a", encoding="utf-8")
                    with monitor.lock:
                        monitor.relay_path = path
                    print("生データの保存先:", path)
                out.write(json.dumps({"t": time.time(), "kind": kind, "device": device, "hex": packet.hex()}) + "\n")
                with monitor.lock:
                    monitor.relay_count += 1
                    n = monitor.relay_count
                if n % 100 == 0:
                    out.flush()
        except websockets.ConnectionClosed:
            pass
        finally:
            if out:
                out.flush()
            with monitor.lock:
                monitor.relay_links -= 1

    try:
        server = await websockets.serve(handler, "0.0.0.0", port, ssl=ctx)
    except OSError:   # pc_receiver が動いている、など
        with monitor.lock:
            monitor.relay_note = f"生データ(ポート{port})は別のプログラム(pc_receiverなど)が受け取っています"
        print(monitor.relay_note)
        return None
    return server


async def serve(monitor, port, ready=None, relay=True, side=True):
    import websockets

    async def handler(ws):
        keys = set()   # この接続で届いた (iPhone名, 心電計)。1つの接続に複数の心電計が載る
        loop = asyncio.get_running_loop()
        monitor.link_open(ws, "wifi")
        try:
            async for text in ws:
                if isinstance(text, str):
                    key = monitor.on_message(text, ws)
                    if key is None:
                        continue
                    monitor.attach(key, ws, loop)   # 毎回: 別の経路から戻ってきたとき、指示の送り先をこちらにする
                    keys.add(key)
        except websockets.ConnectionClosed:
            pass
        finally:
            monitor.link_close(ws)
            monitor.on_close(keys, ws)

    zc = None
    try:  # iPhoneアプリの「PCを探す」に出るようにする(Bonjour)
        from zeroconf import ServiceInfo
        from zeroconf.asyncio import AsyncZeroconf
        zc = AsyncZeroconf()
        await zc.async_register_service(ServiceInfo(
            "_btrelay._tcp.local.", f"{socket.gethostname()} monitor._btrelay._tcp.local.",
            addresses=[socket.inet_aton(local_ip())], port=port))
    except Exception as e:  # zeroconf が無い、ネットワークが無い、など
        print("PCを探す機能は使えません(IPアドレスの手入力は使えます):", e)
    ctx = relay_tls.server_context()
    relay_server = await serve_relay(monitor, ctx) if relay else None
    if side:   # Wi-Fiでつながらないときの、USBケーブルとBluetoothの受け口(止まらないよう参照を持っておく)
        import side_link
        monitor.side_tasks = side_link.start(monitor)
    async with websockets.serve(handler, "0.0.0.0", port, ssl=ctx):
        if ready:
            ready.set()
        try:
            await asyncio.Future()
        finally:
            if relay_server:
                relay_server.close()
            if zc:
                await zc.async_close()


def serial_of(device):
    """心電計の識別子から、製造番号だけを取り出す。
    kokologは「FW01.01 / SNMD990318 / Mode.. / Mem100 / Bat92」のような複数行で届くので、SNの後ろ(MD990318)だけにする。
    SNが無ければ、改行や読めない文字を除いて1行にする。"""
    import re
    m = re.search(r"SN\s*([A-Za-z0-9-]+)", device)
    if m:
        return m.group(1)
    return " ".join(re.sub(r"[\x00-\x1f\x7f]", " ", device).split())


def full_device(device):
    """カーソルを合わせたときに出す、心電計の識別子そのもの(読めない文字だけ除く)。"""
    import re
    lines = [" ".join(re.sub(r"[\x00-\x1f\x7f\ufffd]", " ", ln).split()) for ln in device.splitlines()]
    return "\n".join(ln for ln in lines if ln)


def short_name(name):
    """切り替えボタンに出す短い名前。製造番号があればそれを出す。"""
    return serial_of(name.split(" / ", 1)[1]) if " / " in name else name


def detect_summary(d):
    """R波の検出の設定を短く書く(既定と違う項目だけ)。"""
    out = []
    if abs(float(d.get("minRR", 261)) - 261) >= 1:
        out.append(f"最短{float(d['minRR']):.0f}ms")
    if float(d.get("ampGate", 0)) > 0:
        out.append(f"小{float(d['ampGate']) * 100:.0f}%")
    if abs(float(d.get("threshold", 4)) - 4) > 1e-9:
        out.append(f"しきい{float(d['threshold']):.1f}")
    if d.get("polarity", "up") != "up":
        out.append("向き" + POLARITY.get(d["polarity"], d["polarity"]))
    return "・".join(out) or "既定"


def clean_ecg(x, fs):
    """表示用に、5点移動平均と基線のゆれ(0.8秒の移動平均)を取る。"""
    import numpy as np
    x = np.asarray(x, dtype=float)
    if len(x) < 10:
        return x - (np.nanmean(x) if len(x) else 0)
    x = np.convolve(x, np.ones(5) / 5, mode="same")
    k = max(5, int(0.8 * fs))
    if len(x) > k:
        base = np.convolve(x, np.ones(k) / k, mode="same")
        # 両端は平均の取れる幅が足りないので、端の値で延ばす
        h = k // 2
        base[:h] = base[h]
        base[-h:] = base[-h - 1]
        return x - base
    return x - np.nanmean(x)


class Display:
    """ウィンドウの描画。上に心電図(全部 / 1台ずつ)、下に心電計ごとの数値・心拍数・RiR。
    全体の描き直しは1秒に1回。心電図だけは 0.2 秒ごとに少しずつ流す(心電図の欄だけを描き直して軽くする)。"""

    def __init__(self, fig, monitor, minutes, ecg_seconds):
        self.fig = fig
        self.monitor = monitor
        self.minutes = minutes
        self.ecg_seconds = ecg_seconds
        self.mode = 0            # 0 = 全部、k = k台目
        self.count = 0
        self.lanes = []          # [(何台目(0始まり), 軸, 波形の線, R波の印, 注記)]
        self.bgs = []            # 心電図の欄の、線を除いた背景(心電図だけを描き直すのに使う)
        self.tabs = []           # [(文字, mode)]
        self.rows = []           # [(名前の欄の軸, 何台目)]。心電図の左の名前は -1-何台目
        self.ctrls = []          # 下の端のR波の検出の設定のボタン [(文字, 押したときの変更)]
        self.heads = {}          # 何台目 → いま右端に出しているサンプルの通し番号
        self.ylims = {}
        self.last_fast = time.time()
        fig.canvas.mpl_connect("key_press_event", self.on_key)
        fig.canvas.mpl_connect("button_press_event", self.on_click)
        fig.canvas.mpl_connect("draw_event", self.on_draw)

    # ---- 切り替え ----
    def set_mode(self, mode):
        mode = max(0, min(self.count, mode))
        if mode != self.mode:
            self.mode = mode
            self.full()
            self.fig.canvas.draw()
            self.fast()

    def on_key(self, ev):
        k = ev.key or ""
        if k in ("0", "a"):
            self.set_mode(0)
        elif k.isdigit():
            if 1 <= int(k) <= self.count:
                self.set_mode(int(k))
        elif k == "right":
            self.set_mode((self.mode + 1) % (self.count + 1))
        elif k == "left":
            self.set_mode((self.mode - 1) % (self.count + 1))

    def on_click(self, ev):
        for t, change in self.ctrls:
            if t.contains(ev)[0]:
                if self.mode > 0 and self.monitor.send_detect(self.mode - 1, change):
                    self.full()
                    self.fig.canvas.draw()
                    self.fast()
                return
        for t, mode in self.tabs:
            if t.contains(ev)[0]:
                self.set_mode(mode)
                return
        for i, ax, *_ in self.lanes:
            if ev.inaxes is ax:   # 全部のときは押した台を大きく、1台のときは全部に戻す
                self.set_mode(i + 1 if self.mode == 0 else 0)
                return
        for ax, i in self.rows:
            if ev.inaxes is ax:
                if i < 0:                    # 心電図の左の名前
                    i = -1 - i
                    self.set_mode(i + 1 if self.mode == 0 else 0)
                else:
                    self.set_mode(i + 1)
                return

    # ---- 大きさ ----
    @staticmethod
    def strip_height(n):
        return max(2.4, 1.2 * n)

    def fig_height(self, n):
        if n == 0:
            return 4.0
        return min(10.5, 0.9 + self.strip_height(n) + 2.6 * n)   # 画面に収まるよう上限を付ける

    # ---- 文字を重ならないように並べる ----
    def box_pt(self, ax):
        """軸の幅と高さ[ポイント]。"""
        pos = ax.get_position()
        w, h = self.fig.get_size_inches()
        return pos.width * w * 72, pos.height * h * 72

    @staticmethod
    def fit(text, size, width_pt):
        """幅に収まらない文字は「…」で切る(日本語は1文字=字の大きさ、英数字は約0.6文字ぶんで見積もる)。"""
        out, used = "", 0.0
        for ch in text:
            used += size * (1.0 if ord(ch) > 0x2E80 else 0.62)
            if used > width_pt:
                return out.rstrip() + "…"
            out += ch
        return out

    def stack(self, ax, items, highlight=False):
        """上から順に1行ずつ置く。欄の高さに収まらないときは、全部の字を同じ割合で小さくする。
        items: [(文字, 大きさ, 色, 太字か)]"""
        width, height = self.box_pt(ax)
        need = sum(size * 1.35 for _, size, _, _ in items)
        scale = max(0.5, min(1.0, height / need)) if need else 1.0
        y = 0.0
        for k, (text, size, color, bold) in enumerate(items):
            s = size * scale
            ax.annotate(self.fit(text, s, width - 4), xy=(0, 1), xycoords="axes fraction",
                        xytext=(2, -y), textcoords="offset points", va="top", ha="left", fontsize=s,
                        color=color, fontweight="bold" if bold else "normal", annotation_clip=False,
                        bbox=dict(boxstyle="round,pad=0.2", fc="#fff3c4", ec="none") if (highlight and k == 0) else None)
            y += s * 1.35

    # ---- 全体を描き直す(1秒に1回) ----
    def full(self):
        fig = self.fig
        phones = self.monitor.snapshot()
        self.count = len(phones)
        self.mode = min(self.mode, self.count)
        fig.clf()
        self.lanes, self.tabs, self.rows, self.ctrls = [], [], [], []
        if not phones:
            fig.text(0.5, 0.55, "スマホからの接続を待っています", ha="center", va="center", fontsize=16)
            fig.text(0.5, 0.40, "確認コード " + relay_tls.code(), ha="center", va="center", fontsize=20)
            for k, line in enumerate(self.monitor.link_status()):   # iPhoneとつながったが、心電計のデータがまだ無いとき
                fig.text(0.5, 0.25 - 0.08 * k, line, ha="center", va="center", fontsize=12, color="green")
            return
        n = len(phones)
        W, H = fig.get_size_inches()
        strip_h, rows_h = self.strip_height(n), 2.6 * n
        # 左の文字の欄・心拍数・RiR の3列。心電図の欄も同じ列の幅にそろえる(左に名前、右2列ぶんに波形)
        cols = dict(width_ratios=[1.25, 3, 3], wspace=0.12)
        top, bottom = 1 - 0.6 / H, 0.55 / H
        gap = 0.6                                  # 心電図の欄と下の行の間[インチ]
        avg = (H * (top - bottom) - gap) / 2
        outer = fig.add_gridspec(2, 1, height_ratios=[strip_h, rows_h], hspace=gap / max(avg, 0.1),
                                 left=0.02, right=0.985, top=top, bottom=bottom)
        gray = "gray"

        # 切り替えボタン(上の端)
        x = 0.02
        y = 1 - 0.3 / H
        renderer = fig.canvas.get_renderer()
        names = ["--" if p[2].get("empty") else short_name(p[0]) for p in phones]   # 心電計がまだ無い枠は製造番号を空に
        self.empty_rows = {i for i, p in enumerate(phones) if p[2].get("empty")}
        # ボタンが横に収まらないときは、製造番号の末尾6文字だけを出す
        approx = sum(11 * 0.62 * (len(t) + 4) for t in names) + 60
        if approx > fig.bbox.width * 0.95 * 72 / fig.dpi:
            names = [t if len(t) <= 6 else "…" + t[-6:] for t in names]
        for mode, label in [(0, "全部")] + [(i + 1, f"{i + 1} {t}") for i, t in enumerate(names)]:
            on = mode == self.mode
            color = "black" if mode == 0 else unit_color(mode - 1)
            t = fig.text(x, y, label, fontsize=11, va="center", ha="left", fontweight="bold" if on else "normal",
                         color="white" if on else color,
                         bbox=dict(boxstyle="round,pad=0.35", fc=color if on else "white", ec=color, lw=1.2))
            self.tabs.append((t, mode))
            try:
                x += t.get_window_extent(renderer).width / fig.bbox.width + 0.01
            except Exception:
                x += 0.012 + 0.012 * (len(label) + 2)
        # 下の端: 1台を選んでいればR波の検出の設定、全部のときは操作の説明(ボタンと重ならないように)
        if self.mode > 0:
            self.detect_controls(phones[self.mode - 1], self.mode - 1, 0.16 / H, renderer)
        else:
            fig.text(0.02, 0.16 / H, "切り替え: 上のボタン / 心電図か左の名前をクリック / キー 0=全部 1〜9=各台 ←→"
                     "  (1台を選ぶと、ここでR波の検出の設定を変えられます)",
                     fontsize=9, color=gray, va="center", ha="left")

        # 心電図
        show = list(range(n)) if self.mode == 0 else [self.mode - 1]
        sub = outer[0].subgridspec(len(show), 3, hspace=0.1, **cols)
        for j, i in enumerate(show):
            name, beats, last, connected = phones[i]
            color = unit_color(i) if connected else gray
            ax_l = fig.add_subplot(sub[j, 0]); ax_l.axis("off")
            ax = fig.add_subplot(sub[j, 1:])
            line, = ax.plot([], [], color=color, lw=1.1, animated=True)
            marks, = ax.plot([], [], "v", color=color, ms=5, alpha=0.7, animated=True)
            ax.set_xlim(-self.ecg_seconds, 0)
            ax.set_yticks([])
            ax.set_xticks(range(-int(self.ecg_seconds), 1))
            ax.set_xticks([k * 0.2 for k in range(-int(self.ecg_seconds * 5), 1)], minor=True)
            ax.grid(which="major", color="#f2a0a0", alpha=0.6, lw=0.8)
            ax.grid(which="minor", color="#f2a0a0", alpha=0.25, lw=0.5)
            ax.tick_params(which="minor", length=0)
            ax.tick_params(labelsize=8, pad=1)
            if j < len(show) - 1:
                ax.tick_params(labelbottom=False)
            else:
                ax.set_xlabel("秒(右端がいま)", fontsize=8, labelpad=1)
            hr = last.get("hr")
            items = [(f"{i + 1}  {short_name(name)}", 12, color, True),
                     ("--" if hr is None else f"{hr:.0f} bpm", 16, "red" if connected else gray, False)]
            if " / " in name:
                items.append((name.split(" / ", 1)[0], 9, gray, False))
            d = last.get("detect")
            if isinstance(d, dict) and not d.get("default", True):
                items.append(("R波 " + detect_summary(d), 9, "darkorange", False))
            if not connected:
                items.append(("切断", 10, gray, False))
            if last.get("empty"):   # iPhoneとつながったが、心電計のデータがまだ無い: 空の枠
                items = [(f"{i + 1}  --", 12, gray, True), ("--", 16, gray, False), (name, 9, gray, False),
                         ("スマホとつながりました", 10, "green", False)]
            self.stack(ax_l, items)
            note = ax.text(0.5, 0.5, "", transform=ax.transAxes, ha="center", va="center", fontsize=11,
                           color=gray, animated=True)
            self.lanes.append((i, ax, line, marks, note))
            self.rows.append((ax_l, -1 - i))     # 負の数: 心電図の左の名前(押すと全部 ⇄ その台)

        # 数値・心拍数・RiR
        grid = outer[1].subgridspec(n, 3, hspace=0.35, **cols)
        for row, (name, beats, last, connected) in enumerate(phones):
            ax_t = fig.add_subplot(grid[row, 0]); ax_t.axis("off")
            ax_hr = fig.add_subplot(grid[row, 1])
            ax_rir = fig.add_subplot(grid[row, 2], sharex=ax_hr)
            self.rows.append((ax_t, row))
            minutes = self.minutes
            end = max(float(last.get("elapsed") or 0.0) / 60.0, minutes)
            start = end - minutes
            t = [b[0] / 60.0 for b in beats]
            ax_hr.plot(t, [b[1] for b in beats], color="red", lw=1.0)
            ax_rir.plot(t, [float("nan") if b[2] is None else b[2] for b in beats], color="blue", lw=1.0)
            ax_hr.set_xlim(start, end)
            shown = [b[1] for b in beats if b[0] / 60.0 >= start]
            ax_hr.set_ylim(min([50] + shown) - 5, max([120] + shown) + 5)
            ax_rir.set_ylim(0, 1)
            # 縦軸の名前は軸の中の左上に置く(左の文字の欄と重ならないように)
            for ax, label in ((ax_hr, "心拍数 [bpm]"), (ax_rir, "RiR")):
                ax.text(0.01, 0.97, label, transform=ax.transAxes, fontsize=9, va="top", ha="left", color="dimgray",
                        bbox=dict(boxstyle="round,pad=0.15", fc="white", ec="none", alpha=0.8))
                ax.grid(alpha=0.3)
                ax.tick_params(labelsize=8, pad=1)
                if row == n - 1:
                    ax.set_xlabel("時間 [分]", fontsize=9, labelpad=1)
                else:
                    ax.tick_params(labelbottom=False)

            hr, rir, q = last.get("hr"), last.get("rir"), last.get("quality")
            if rir is not None:
                rir_text = f"RiR {rir:.3f}"
            elif hr is None:
                rir_text = "RiR --"
            else:
                rir_text = f"RiR 準備中 {min(last.get('validSec', 0), last.get('validSpan', 0)):.0f}/{last.get('validSpan', 0):.0f}秒"
            qt, qc = QUALITY.get(q, ("--", gray))
            state = str(last.get("state", "不明"))
            items = [(f"{row + 1}  {short_name(name)}", 14, unit_color(row) if connected else gray, True)]
            if " / " in name:
                items.append((name.split(" / ", 1)[0], 9, gray, False))
            items += [("--" if hr is None else f"{hr:.0f} bpm", 20, "red" if connected else gray, False),
                      (rir_text, 13, "blue" if connected else gray, False),
                      ("信号品質: " + qt, 11, qc if connected else gray, False),
                      (state, 11, STATE_COLORS.get(state, gray) if connected else gray, False)]
            if not connected:
                items.append(("切断", 11, gray, False))
            if last.get("empty"):   # 心電計がまだ無いiPhoneの空の枠
                items = [(f"{row + 1}  --", 14, gray, True), (name, 9, gray, False), ("--", 20, gray, False),
                         ("RiR --", 13, gray, False), ("信号品質: --", 11, gray, False), ("心電計を待っています", 11, gray, False)]
            self.stack(ax_t, items, highlight=self.mode == row + 1)

    # ---- R波の検出の設定(1台を選んでいるとき、下の端) ----
    def detect_controls(self, phone, i, y, renderer):
        fig = self.fig
        name, beats, last, connected = phone
        d = self.monitor.detect_of(i)
        x = 0.02

        def put(text, change=None, color="black", bold=False):
            nonlocal x
            if change is None:
                t = fig.text(x, y, text, fontsize=10, va="center", ha="left", color=color,
                             fontweight="bold" if bold else "normal")
            else:
                t = fig.text(x, y, text, fontsize=10, va="center", ha="left", color="black",
                             bbox=dict(boxstyle="round,pad=0.25", fc="#eef3ff", ec="#5b7bd5", lw=1))
                self.ctrls.append((t, change))
            try:
                x += t.get_window_extent(renderer).width / fig.bbox.width + (0.012 if change else 0.006)
            except Exception:
                x += 0.012 * (len(text) + 1)

        put(f"R波の検出({i + 1} {short_name(name)}):", color=unit_color(i), bold=True)
        if d is None:
            put("スマホのアプリを新しくすると、ここで変えられます(T波をR波と数えるとき用)", color="gray")
            return
        if not connected:
            put("スマホとつながっていないため変えられません", color="gray")
            return
        rr = float(d.get("minRR", 261))
        gate = float(d.get("ampGate", 0))
        thr = float(d.get("threshold", 4))
        pol = str(d.get("polarity", "up"))
        put(f"最短 {rr:.0f} ms")
        put("−", {"minRR": max(200.0, rr - 20)})
        put("+", {"minRR": min(600.0, rr + 20)})
        put("小さい波 " + ("切" if gate <= 0 else f"{gate * 100:.0f}%未満"))
        put("−", {"ampGate": max(0.0, round(gate - 0.1, 1))})
        put("+", {"ampGate": min(0.9, round(gate + 0.1, 1))})
        put(f"しきい値 {thr:.1f}")
        put("−", {"threshold": max(1.5, thr - 0.5)})
        put("+", {"threshold": min(15.0, thr + 0.5)})
        nxt = {"up": "down", "down": "both", "both": "up"}.get(pol, "up")
        put("向き " + POLARITY.get(pol, pol))
        put("切替", {"polarity": nxt})
        put("既定に戻す", {"reset": True})
        if gate > 0:
            put(f"除いた山 {int(d.get('dropped', 0))}", color="gray")

    # ---- 心電図の欄だけを描き直す ----
    def on_draw(self, ev):
        """ウィンドウ全体が描かれた(大きさが変わったときも)。心電図の欄の背景を取っておき、線を重ねる。"""
        canvas = self.fig.canvas
        try:
            self.bgs = [canvas.copy_from_bbox(ax.bbox) for _, ax, *_ in self.lanes]
        except Exception:
            self.bgs = []
        self.paint(blit=False)

    def paint(self, blit=True):
        canvas = self.fig.canvas
        if not self.bgs or len(self.bgs) != len(self.lanes):
            if blit:
                canvas.draw_idle()
            return
        for (i, ax, line, marks, note), bg in zip(self.lanes, self.bgs):
            canvas.restore_region(bg)
            for a in (line, marks, note):
                ax.draw_artist(a)
            if blit:
                canvas.blit(ax.bbox)

    # ---- 心電図だけを流す(0.2秒ごと) ----
    def fast(self):
        import numpy as np
        now = time.time()
        dt = min(1.0, now - self.last_fast)
        self.last_fast = now
        waves = self.monitor.waves()
        for i, ax, line, marks, note in self.lanes:
            if i >= len(waves):
                continue
            wave, wave_end, wave_time, fs, peaks, connected = waves[i]
            if wave_end is None:
                line.set_data([], [])
                marks.set_data([], [])
                note.set_text("心電計をスマホにつなぐと、ここに心電図が出ます" if i in getattr(self, "empty_rows", ())
                              else "心電図はまだ届いていません(スマホのアプリが古いと出ません)")
                continue
            note.set_text("")
            # 右端の位置: 届いた分より ECG_DELAY 秒手前を、時計どおりに進める
            target = wave_end - ECG_DELAY * fs + (now - wave_time) * fs
            head = self.heads.get(i)
            if head is None or abs(target - head) > 3 * fs:
                head = target
            else:
                head += dt * fs
                head += 0.2 * (target - head)        # 届く間隔のずれは少しずつ合わせる
            head = min(head, wave_end)
            self.heads[i] = head
            first = wave_end - len(wave)             # wave[0] の通し番号
            w = int(self.ecg_seconds * fs)
            pad = int(0.8 * fs)
            a = int(head) - w - pad
            b = min(int(head) + pad, wave_end)
            seg = wave[max(0, a - first):max(0, b - first)]
            seg_start = max(a, first)
            if len(seg) < 2:
                line.set_data([], [])
                marks.set_data([], [])
                continue
            y = clean_ecg(seg, fs)
            idx = np.arange(len(y)) + seg_start
            keep = (idx > head - w) & (idx <= head)
            xs = (idx[keep] - head) / fs
            ys = y[keep]
            line.set_data(xs, ys)
            vals = ys[np.isfinite(ys)]
            if len(vals) > 10:
                lo, hi = np.percentile(vals, [0.5, 99.5])
                span = max(hi - lo, 1.0)
                want = (lo - 0.15 * span, hi + 0.25 * span)
                old = self.ylims.get(i)
                lim = want if old is None else tuple(o + 0.3 * (n_ - o) for o, n_ in zip(old, want))
                self.ylims[i] = lim
                ax.set_ylim(*lim)
                pk = [p for p in peaks if head - w < p <= head]
                top = lim[1] - 0.08 * (lim[1] - lim[0])
                marks.set_data([(p - head) / fs for p in pk], [top] * len(pk))
            else:
                marks.set_data([], [])
        self.paint()


def japanese_fonts():
    """文字化けしないよう、日本語フォントを選ぶ。
    まず同梱のフォント(fonts/ipaexg.ttf、IPAexゴシック)を使い、足りない字はこのPCの日本語フォントで補う。
    無いフォントを指定すると警告が出続けるため、あるものだけを並べる。"""
    import os
    import sys
    from matplotlib import font_manager
    names = []
    here = os.path.dirname(os.path.abspath(__file__))
    for base in (here, os.path.dirname(os.path.abspath(sys.argv[0]))):
        path = os.path.join(base, "fonts", "ipaexg.ttf")
        if os.path.exists(path):
            try:
                font_manager.fontManager.addfont(path)
                names.append(font_manager.FontProperties(fname=path).get_name())
                break
            except Exception as e:
                print("同梱フォントを読めませんでした:", e)
    have = {f.name for f in font_manager.fontManager.ttflist}
    for name in ["Yu Gothic", "Meiryo", "BIZ UDGothic", "MS Gothic", "Hiragino Sans", "Noto Sans CJK JP", "Noto Sans JP", "IPAGothic"]:
        if name in have and name not in names:
            names.append(name)
    if not names:
        print("日本語フォントが見つかりません。fonts フォルダの ipaexg.ttf を、このプログラムと同じ場所に置いてください。")
    return names + ["DejaVu Sans"]


def main():
    ap = argparse.ArgumentParser(description="スマホのアプリの解析結果をPCに表示する")
    if "--check-ble" in sys.argv:   # exe に Bluetooth の部品が入っているか(CIで確かめる)
        import side_link
        side_link.check_ble()
        print("BLE OK")
        return
    ap.add_argument("--minutes", type=float, default=10.0, help="グラフに表示する時間[分](既定10)")
    ap.add_argument("--ecg-seconds", type=float, default=6.0, help="心電図に表示する長さ[秒](既定6)")
    ap.add_argument("--port", type=int, default=PORT)
    args = ap.parse_args()
    relay_tls.console_utf8()

    import matplotlib
    import matplotlib.pyplot as plt
    matplotlib.rcParams["font.family"] = japanese_fonts()
    matplotlib.rcParams["axes.unicode_minus"] = False   # 日本語フォントに「−」が無いことがある
    matplotlib.rcParams["keymap.back"] = []       # ← → は心電図の切り替えに使う
    matplotlib.rcParams["keymap.forward"] = []

    monitor = Monitor()
    threading.Thread(target=lambda: asyncio.run(serve(monitor, args.port)), daemon=True).start()
    relay_tls.server_context()   # 鍵と証明書が無ければここで作る
    print(f"待機中。このPCのIPアドレス: {local_ip()}  ポート: {args.port}  確認コード: {relay_tls.code()}")

    fig = plt.figure("心電図と解析結果の表示", figsize=(12, 4))
    disp = Display(fig, monitor, args.minutes, args.ecg_seconds)
    seen = 0
    ticks = 0

    def tick():
        nonlocal seen, ticks
        with monitor.lock:
            n = len(monitor.phones) + len(monitor.empty_items())   # 心電計がまだ無いiPhoneの空の枠も数える
        if n != seen:                              # 台数が変わったらウィンドウの高さを合わせる
            seen = n
            fig.set_size_inches(12, disp.fig_height(n), forward=True)
            ticks = 0
        if ticks % FULL_EVERY == 0:
            disp.full()
            fig.canvas.draw()                      # この中で心電図の欄の背景を取り直す
        ticks += 1
        disp.fast()                                # 心電図の欄だけを描き直す

    timer = fig.canvas.new_timer(interval=FAST_MS)
    timer.add_callback(tick)
    timer.start()
    tick()
    plt.show()


if __name__ == "__main__":
    main()
