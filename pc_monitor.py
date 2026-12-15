"""iPhoneアプリの心電図と解析結果(心拍数・RiR)をPCのウィンドウに表示する。複数のiPhone・複数の心電計を同時に表示できる。
ウィンドウの上に心電図を横長に出し、その下に (iPhone名, 心電計) ごとに1行で心拍数とRiRを出す。
PCでは解析しない。iPhoneが計算した値をそのまま描く(心電図は見やすいよう、基線のゆれだけを取って描く)。

心電図の切り替え:
    上の「全部」「1」「2」…をクリックする。キーなら 0 または a = 全部、1〜9 = その台、← → = 順に切り替え。
    「全部」で心電図をクリックするとその台だけを大きく出し、もう一度クリックすると「全部」に戻る。
    下の行の名前をクリックしても、その台に切り替わる。

使い方:
    pip install websockets zeroconf matplotlib cryptography
    python pc_monitor.py            (表示する時間を変えるとき: python pc_monitor.py --minutes 30 --ecg-seconds 10)
iPhoneアプリの「接続」タブでこのPCを選び、「PCに解析結果を表示」を始める。

通信: WebSocket(TLSで暗号化、relay_tls.py)、ポート9751。初回はiPhoneに出る確認コードが、ウィンドウのコードと同じか確かめる。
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
古いiPhoneアプリからは fs / waveStart / wave / peaks が届かない。そのときは心電図の欄に、その旨を出す。
"""
import argparse
import asyncio
import collections
import json
import socket
import threading
import time

import relay_tls

PORT = 9751
QUALITY = {0: ("良好", "green"), 1: ("注意", "darkorange"), 2: ("不良", "red")}
STATE_COLORS = {"安静": "green", "軽い動き": "darkorange", "運動": "red"}
UNIT_COLORS = ["#d62728", "#1f77b4", "#2ca02c", "#9467bd", "#ff7f0e", "#8c564b", "#e377c2", "#17becf", "#7f7f7f"]
WAVE_KEEP = 15.0      # 心電図を手元に持つ長さ[秒]
ECG_DELAY = 1.3       # 心電図を何秒遅れで流すか。iPhoneは1秒ごとにまとめて送るので、少し遅らせて途切れなく流す
FAST_MS = 200         # 心電図を動かす間隔[ミリ秒]
FULL_EVERY = 5        # この回数に1回、ウィンドウ全体を描き直す(=1秒に1回)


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
        self.fs = 250
        self.wave = collections.deque(maxlen=int(WAVE_KEEP * self.fs))
        self.wave_end = None     # wave の最後のサンプルの次の通し番号(まだ届いていなければ None)
        self.wave_time = 0.0     # wave_end のサンプルが届いた時刻
        self.peaks = collections.deque(maxlen=200)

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
        if wave is not None and start is not None:
            self.add_wave(int(start), [float(v) for v in wave], int(msg.get("fs") or 250))
            for pk in peaks:
                if not self.peaks or pk > self.peaks[-1]:
                    self.peaks.append(int(pk))
        new = msg.pop("beats", [])
        i = int(msg.get("from", 0)) - self.base
        if 0 <= i <= len(self.beats):
            self.beats[i:] = new
        else:                    # つながり直した後など、手元の拍と続かないとき
            self.base = int(msg.get("from", 0))
            self.beats = list(new)
        self.last = msg
        self.received = time.time()


class Monitor:
    """受信した内容を (iPhone名, 心電計) ごとに持つ。受信は別スレッド、描画はメインスレッド。"""

    def __init__(self):
        self.phones = {}
        self.lock = threading.Lock()

    def on_message(self, text):
        msg = json.loads(text)
        name = str(msg.get("name") or "iPhone")
        device = str(msg.get("device") or "")
        key = (name, device)
        with self.lock:
            p = self.phones.get(key)
            if p is None:
                p = self.phones[key] = Phone(f"{name} / {device}" if device else name)
            p.connected = True
            p.update(msg)
        return key

    def on_close(self, keys):
        with self.lock:
            for k in keys:
                if k in self.phones:
                    self.phones[k].connected = False

    def snapshot(self):
        with self.lock:
            return [(p.name, list(p.beats), dict(p.last), p.connected) for p in self.phones.values()]

    def waves(self):
        """心電図を描くのに要る分だけを写す。[(心電図, 最後の通し番号, 届いた時刻, fs, R波, つながっているか)]"""
        with self.lock:
            return [(list(p.wave), p.wave_end, p.wave_time, p.fs, list(p.peaks), p.connected)
                    for p in self.phones.values()]


def local_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


async def serve(monitor, port, ready=None):
    import websockets

    async def handler(ws):
        keys = set()   # この接続で届いた (iPhone名, 心電計)。1つの接続に複数の心電計が載る
        try:
            async for text in ws:
                if isinstance(text, str):
                    keys.add(monitor.on_message(text))
        except websockets.ConnectionClosed:
            pass
        finally:
            monitor.on_close(keys)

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
    async with websockets.serve(handler, "0.0.0.0", port, ssl=ctx):
        if ready:
            ready.set()
        try:
            await asyncio.Future()
        finally:
            if zc:
                await zc.async_close()


def short_name(name):
    """切り替えボタンに出す短い名前。製造番号があればそれを出す。"""
    return name.split(" / ", 1)[1] if " / " in name else name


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
        self.lanes, self.tabs, self.rows = [], [], []
        if not phones:
            fig.text(0.5, 0.55, "iPhoneからの接続を待っています", ha="center", va="center", fontsize=16)
            fig.text(0.5, 0.40, "確認コード " + relay_tls.code(), ha="center", va="center", fontsize=20)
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
        names = [short_name(p[0]) for p in phones]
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
        # 操作の説明は下の端に(ボタンと重ならないように)
        fig.text(0.02, 0.16 / H, "切り替え: 上のボタン / 心電図か左の名前をクリック / キー 0=全部 1〜9=各台 ←→",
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
            if not connected:
                items.append(("切断", 10, gray, False))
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
            self.stack(ax_t, items, highlight=self.mode == row + 1)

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
                note.set_text("心電図はまだ届いていません(iPhoneアプリが古いと出ません)")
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
    ap = argparse.ArgumentParser(description="iPhoneアプリの解析結果をPCに表示する")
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
        n = len(monitor.phones)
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
