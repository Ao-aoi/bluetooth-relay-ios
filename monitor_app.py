"""心電図モニター(新しい画面)。iPhoneアプリの心電図と解析結果(心拍数・RiR)を、PCのウィンドウに表示する。
複数のiPhone・複数の心電計を同時に表示できる。PCでは解析しない(iPhoneが計算した値をそのまま描く)。

pc_monitor.py と同じ通信(WebSocket・TLS・ポート9751・確認コード)で受け取る。画面だけを PySide6 + pyqtgraph で作り直したもの。

画面:
    上のボタン「全部」「1」「2」…で、全台 ⇄ 1台を切り替える。行(名前や心電図)をクリックしても切り替わる。
    キー: 0 または A = 全部、1〜9 = その台、← → = 順に切り替え、V = 表示の切り替え、L = ライト・ダークの切り替え。
    右上の「心電図を大きく」「心拍数・RiRを大きく」で表示を切り替える。後者は心電図を細い帯にして、心拍数とRiRの数字とグラフを大きく出す。
    選んだ表示は次に開いたときも続く(--view ecg / vitals で始めの表示を決めることもできる)。
    右上の「ライト」「ダーク」で配色を切り替える。明るい部屋や画面の撮影にはライトが見やすい(--theme light / dark でも決められる)。
    1台を選ぶと、右に「R波の検出」の設定が出る。▼がT波・U波に付いていたら、見ながら設定を変える(すぐ効く)。
    心電図の印: ▼ = R波として数えた山、× = 間隔で除外、○ = 小さい波で除外、△ = しきい値に届かず。

使い方:
    pip install PySide6-Essentials pyqtgraph numpy websockets zeroconf cryptography
    python monitor_app.py                  (表示する時間を変えるとき: --minutes 30 --ecg-seconds 10)
    python monitor_app.py --demo           (iPhoneが無くても、作り物の心電図で画面を試せる)
"""
import argparse
import asyncio
import json
import math
import os
import sys
import threading
import time

import numpy as np

import pc_monitor as core
import relay_tls

# ---- 見た目 ----
# ダーク(暗い部屋や長時間の監視向け)とライト(明るい部屋・スクショ・資料向け)。右上のボタンか L キーで切り替える
THEMES = {
    "dark": dict(
        BG="#0f1419", PANEL="#182029", PANEL_HI="#1f2a36", LINE="#2a3644", TEXT="#e6edf3", SUB="#8b98a7",
        HINT="#5c6773", ACCENT="#4c9ffe", BTN="#243140", BTN_HOVER="#2d3d4f", BTN_DOWN="#35495e", BTN_OFF="#1b232c",
        BADGE_TEXT="#0f1419", HR="#ff6b6b", RIR="#74c0fc", WARN="#ffa94d", GOOD="#51cf66", BAD="#ff6b6b",
        UNIT_COLORS=["#ff6b6b", "#4dabf7", "#51cf66", "#cc5de8", "#ffa94d", "#20c997", "#f783ac", "#94d82d", "#adb5bd"],
        REJECT_COLORS=["#ffa94d", "#adb5bd", "#cc5de8"]),
    "light": dict(
        BG="#f3f5f8", PANEL="#ffffff", PANEL_HI="#eef5ff", LINE="#d5dbe3", TEXT="#1b2430", SUB="#5f6b7a",
        HINT="#9aa4b1", ACCENT="#1c6fe0", BTN="#f1f3f6", BTN_HOVER="#e6eaf0", BTN_DOWN="#d9dfe7", BTN_OFF="#f6f7f9",
        BADGE_TEXT="#ffffff", HR="#e03131", RIR="#1971c2", WARN="#d9480f", GOOD="#2b8a3e", BAD="#e03131",
        UNIT_COLORS=["#e03131", "#1971c2", "#2b8a3e", "#9c36b5", "#d9480f", "#0c8599", "#c2255c", "#5c940d", "#495057"],
        REJECT_COLORS=["#d9480f", "#868e96", "#9c36b5"]),
}


# 色の名前(中身は apply_theme が入れる)
BG = PANEL = PANEL_HI = LINE = TEXT = SUB = HINT = ACCENT = BTN = BTN_HOVER = BTN_DOWN = BTN_OFF = None
BADGE_TEXT = HR = RIR = WARN = GOOD = BAD = THEME = None
UNIT_COLORS, REJECT_COLORS, QUALITY, STATE_COLORS, REJECT = [], [], {}, {}, {}


def apply_theme(name):
    """配色を切り替える。画面の部品は作るときにこの色を読むので、切り替えたらウィンドウを作り直す。"""
    global THEME, QUALITY, STATE_COLORS, REJECT
    THEME = name if name in THEMES else "dark"
    globals().update(THEMES[THEME])
    QUALITY = {0: ("良好", GOOD), 1: ("注意", WARN), 2: ("不良", BAD)}
    STATE_COLORS = {"安静": GOOD, "軽い動き": WARN, "運動": BAD}
    REJECT = {  # 理由 → (印, 色, 説明)
        "interval": ("x", REJECT_COLORS[0], "間隔で除外"),
        "small": ("o", REJECT_COLORS[1], "小さい波で除外"),
        "threshold": ("t1", REJECT_COLORS[2], "しきい値に届かず"),
    }


apply_theme("dark")
POLARITY = {"up": "上", "down": "下", "both": "上下とも"}
PRESETS = [  # iPhoneアプリの DetectSettings.presets と同じ
    ("T波よけ(間隔 380ms)", {"minRR": 380.0}),
    ("T波よけ(小さい波 50%)", {"ampGate": 0.5}),
    ("R波が下向き", {"polarity": "down"}),
]
ECG_FPS_MS = 40         # 心電図を動かす間隔[ミリ秒]
ECG_DELAY = core.ECG_DELAY


def unit_color(i):
    return UNIT_COLORS[i % len(UNIT_COLORS)]


def short_name(device, name):
    """画面に出す心電計の名前。製造番号(例 MD990318)だけにする。長い元の名前はカーソルを合わせると出る。"""
    return core.serial_of(device) if device else name


def tab_name(name, n):
    """上のタブの名前。台数が多いと横に並びきらないので、製造番号の末尾4桁だけにする(5台以上は番号だけ)。"""
    if n >= 5:
        return ""
    return name if n <= 3 or len(name) <= 6 else "…" + name[-4:]


def style():
    return f"""
QWidget {{ background: {BG}; color: {TEXT}; font-size: 13px; }}
QLabel {{ background: transparent; }}
QFrame#card {{ background: {PANEL}; border: 1px solid {LINE}; border-radius: 12px; }}
QFrame#card[selected="true"] {{ background: {PANEL_HI}; border: 1px solid {ACCENT}; }}
QFrame#panel {{ background: {PANEL}; border: 1px solid {LINE}; border-radius: 12px; }}
QFrame#bar {{ background: {PANEL}; border-bottom: 1px solid {LINE}; }}
QPushButton {{ background: {BTN}; border: 1px solid {LINE}; border-radius: 8px; padding: 5px 12px; color: {TEXT}; }}
QPushButton:hover {{ background: {BTN_HOVER}; }}
QPushButton:pressed {{ background: {BTN_DOWN}; }}
QPushButton:disabled {{ color: {HINT}; background: {BTN_OFF}; }}
QPushButton[tab="true"] {{ border-radius: 13px; padding: 5px 16px; font-weight: 600; }}
QPushButton[tab="true"][on="true"] {{ background: {ACCENT}; border-color: {ACCENT}; color: white; }}
QPushButton[seg="true"][on="true"] {{ background: {ACCENT}; border-color: {ACCENT}; color: white; }}
QPushButton[small="true"] {{ padding: 2px 0px; min-width: 30px; max-width: 30px; font-size: 15px; font-weight: 700; }}
QPushButton[preset="true"] {{ text-align: left; padding: 7px 12px; }}
QScrollArea {{ border: none; }}
QScrollArea#tabs, QScrollArea#tabs > QWidget > QWidget {{ background: transparent; }}
QScrollArea#tabs QScrollBar:horizontal {{ height: 6px; background: transparent; margin: 1px 0 0 0; }}
QScrollArea#tabs QScrollBar::handle:horizontal {{ background: {LINE}; border-radius: 3px; min-width: 24px; }}
QScrollArea#tabs QScrollBar::add-line, QScrollArea#tabs QScrollBar::sub-line {{ width: 0px; }}
QToolTip {{ background: {PANEL_HI}; color: {TEXT}; border: 1px solid {LINE}; }}
"""


def setup_fonts(QtGui, app):
    """日本語が化けないよう、同梱のフォント(fonts/ipaexg.ttf)を登録し、このPCにある読みやすい日本語フォントを選ぶ。"""
    here = os.path.dirname(os.path.abspath(__file__))
    for base in (here, os.path.dirname(os.path.abspath(sys.argv[0]))):
        path = os.path.join(base, "fonts", "ipaexg.ttf")
        if os.path.exists(path):
            QtGui.QFontDatabase.addApplicationFont(path)
            break
    have = set(QtGui.QFontDatabase.families())
    for name in ["Yu Gothic UI", "Meiryo UI", "BIZ UDPGothic", "Hiragino Sans", "Noto Sans CJK JP", "IPAexGothic"]:
        if name in have:
            f = QtGui.QFont(name, 10)
            app.setFont(f)
            return name
    return None


def run(args):
    from PySide6 import QtCore, QtGui, QtWidgets
    import pyqtgraph as pg

    pg.setConfigOptions(antialias=True, background=PANEL, foreground=SUB)

    def label(text="", size=13, color=None, bold=False):
        color = color or TEXT
        w = QtWidgets.QLabel(text)
        w.setStyleSheet(f"color: {color}; font-size: {size}px; font-weight: {700 if bold else 400};")
        return w

    def recolor(w, color, size, bold=False):
        w.setStyleSheet(f"color: {color}; font-size: {size}px; font-weight: {700 if bold else 400};")

    def rgba(color, a):
        # Qtの「#RRGGBBAA」は #AARRGGBB と読まれるので、透けた色は rgba() で書く
        c = QtGui.QColor(color)
        return f"rgba({c.red()}, {c.green()}, {c.blue()}, {a})"

    def chip(text, color):
        w = QtWidgets.QLabel(text)
        rechip(w, color)
        return w

    def rechip(w, color):
        w.setStyleSheet(f"color: {color}; background: {rgba(color, 0.13)}; border: 1px solid {rgba(color, 0.4)};"
                        f" border-radius: 8px; padding: 1px 8px; font-size: 12px;")

    def set_prop(w, name, value):
        w.setProperty(name, value)
        w.style().unpolish(w)
        w.style().polish(w)

    def plot_widget(minutes_axis=True):
        p = pg.PlotWidget()
        p.setMenuEnabled(False)
        p.setMouseEnabled(False, False)
        p.hideButtons()
        p.getPlotItem().setContentsMargins(2, 2, 6, 2)
        for ax in ("left", "bottom"):
            a = p.getAxis(ax)
            a.setPen(pg.mkPen(LINE))
            a.setTextPen(pg.mkPen(SUB))
            a.setStyle(tickFont=QtGui.QFont(QtWidgets.QApplication.font().family(), 8))
        p.showGrid(x=True, y=True, alpha=0.12)
        return p

    def fit_ticks(p, lo, hi, steps):
        """縦軸の目盛りを、グラフの高さに収まる数だけにする(小さいグラフで文字が重ならないように)。"""
        room = max(2, int(p.getPlotItem().getViewBox().height() / 22))
        for step in steps:
            if (hi - lo) / step <= room:
                break
        first = math.ceil(lo / step) * step
        ticks = []
        v = first
        while v <= hi + 1e-9:
            ticks.append((v, f"{v:g}"))
            v += step
        p.getAxis("left").setTicks([ticks, []])

    class Clickable(QtWidgets.QFrame):
        clicked = QtCore.Signal()

        def mousePressEvent(self, ev):
            self.clicked.emit()
            super().mousePressEvent(ev)

    # ---- 1台ぶんの表示 ----
    class Unit:
        """心電計1台ぶんのウィジェット。big=True は1台を大きく出すとき。"""

        def __init__(self, win, i, big):
            self.win, self.i, self.big = win, i, big
            vitals = win.view == "vitals"
            self.vitals = vitals
            # 数字の大きさ。「心拍数・RiRを大きく」では、心拍数とRiRの数字とグラフを大きくする
            many = not big and len(win.units) >= (5 if vitals else 4)    # 多くの台を並べるときは、画面に収まるよう少し小さく
            self.hr_size = (96 if big else 44 if many else 64) if vitals else (46 if big else 40)
            self.rir_size = (52 if big else 24 if many else 34) if vitals else 16
            color = unit_color(i)
            self.color = color
            # 左のカード
            self.card = Clickable()
            self.card.setObjectName("card")
            self.card.setCursor(QtCore.Qt.PointingHandCursor)
            self.card.clicked.connect(lambda: win.set_mode(0 if win.mode == i + 1 else i + 1))
            v = QtWidgets.QVBoxLayout(self.card)
            v.setContentsMargins(14, 10, 14, 10)
            v.setSpacing(2)
            head = QtWidgets.QHBoxLayout()
            self.badge = label(str(i + 1), 12, "white", True)
            self.badge.setAlignment(QtCore.Qt.AlignCenter)
            self.badge.setFixedSize(22, 22)
            self.badge.setStyleSheet(f"background: {color}; color: {BADGE_TEXT}; border-radius: 10px; font-weight: 700; font-size: 12px;")
            self.name = label("", 15, color, True)
            head.addWidget(self.badge)
            head.addWidget(self.name, 1)
            v.addLayout(head)
            self.phone = label("", 11, SUB)
            v.addWidget(self.phone)
            hr_row = QtWidgets.QHBoxLayout()
            self.hr = label("--", self.hr_size, TEXT, True)
            unit_l = label("bpm", 13, SUB)
            hr_row.addWidget(self.hr)
            hr_row.addWidget(unit_l, 0, QtCore.Qt.AlignBottom)
            hr_row.addStretch(1)
            v.addLayout(hr_row)
            self.rir = label("RiR --", self.rir_size, RIR, True)
            v.addWidget(self.rir)
            chips = QtWidgets.QHBoxLayout()
            chips.setSpacing(6)
            self.q_chip = chip("信号 --", SUB)
            self.s_chip = chip("--", SUB)
            chips.addWidget(self.q_chip)
            chips.addWidget(self.s_chip)
            chips.addStretch(1)
            v.addLayout(chips)
            self.det = label("", 12, WARN)
            # 折り返すと、ます目に並べたときに行の高さがそろわなくなるので、4台以上を並べる「心拍数・RiRを大きく」では折り返さない
            self.det.setWordWrap(big or not vitals or len(win.units) < 4)
            v.addWidget(self.det)
            v.addStretch(1)
            if not many:
                v.addWidget(label("クリックで全部に戻る" if big else "クリックでこの台だけを大きく表示", 11, HINT))
            self.card.setMinimumWidth(230)
            self.card.setMaximumWidth(380 if (big and vitals) else 290)

            # 心電図
            self.ecg = plot_widget()
            self.ecg.setXRange(-win.ecg_seconds, 0, padding=0)
            self.ecg.getAxis("left").setStyle(showValues=False)
            self.ecg.getAxis("left").setWidth(6)
            self.ecg.getPlotItem().getViewBox().setDefaultPadding(0)
            self.ecg.scene().sigMouseClicked.connect(lambda ev: win.set_mode(0 if win.mode == i + 1 else i + 1))
            self.line = self.ecg.plot([], [], pen=pg.mkPen(color, width=1.6))
            self.marks = pg.ScatterPlotItem(symbol="t", size=11, brush=pg.mkBrush(color), pen=pg.mkPen(None))
            self.ecg.addItem(self.marks)
            self.rej = {}
            for why, (sym, col, _) in REJECT.items():
                it = pg.ScatterPlotItem(symbol=sym, size=11, brush=pg.mkBrush(col if sym != "o" else None),
                                        pen=pg.mkPen(col, width=2))
                self.ecg.addItem(it)
                self.rej[why] = it
            self.note = pg.TextItem("", color=SUB, anchor=(0.5, 0.5))
            self.ecg.addItem(self.note)
            self.head = None
            self.ylim = None

            # 心拍数・RiR
            self.hr_plot = plot_widget()
            self.rir_plot = plot_widget()
            self.rir_plot.setXLink(self.hr_plot)
            lw = 2.6 if vitals else 1.6
            self.hr_curve = self.hr_plot.plot([], [], pen=pg.mkPen(HR, width=lw))
            self.rir_curve = self.rir_plot.plot([], [], pen=pg.mkPen(RIR, width=lw), connect="finite")
            if vitals:
                # 心電図は細い帯にするので、時間の目盛りは出さない
                self.ecg.hideAxis("bottom")
                self.ecg.setMaximumHeight(140 if big else 80)
                for p in (self.hr_plot, self.rir_plot):
                    p.getAxis("left").setStyle(tickFont=QtGui.QFont(QtWidgets.QApplication.font().family(), 11))
                    p.getAxis("bottom").setStyle(tickFont=QtGui.QFont(QtWidgets.QApplication.font().family(), 10))
            self.rir_plot.setYRange(0, 0.4, padding=0.02)
            self.hr_plot.setTitle("心拍数 [bpm]", color=SUB, size="9pt", justify="left")
            self.rir_plot.setTitle("RiR (横軸は分)", color=SUB, size="9pt", justify="left")
            self.hr_plot.getAxis("bottom").setStyle(showValues=False)
            self.hr_plot.getAxis("left").setWidth(34)
            self.rir_plot.getAxis("left").setWidth(34)

        def set_selected(self, on):
            set_prop(self.card, "selected", "true" if on else "false")

        def update_info(self, u):
            last, connected = u["last"], u["connected"]
            gray = SUB
            empty = u.get("empty")   # iPhoneとつながったが、心電計のデータがまだ無い: 製造番号も信号も空の枠
            self.name.setText("--" if empty else short_name(u["device"], u["name"]))
            tip = "" if empty else core.full_device(u["device"])
            if self.name.toolTip() != tip:
                self.name.setToolTip(tip)
            self.phone.setText(u["name"] + ("" if connected else "  ・ 切断"))
            hr, rir, q = last.get("hr"), last.get("rir"), last.get("quality")
            self.hr.setText("--" if hr is None else f"{hr:.0f}")
            recolor(self.hr, TEXT if connected else gray, self.hr_size, True)
            recolor(self.rir, RIR if connected else gray, self.rir_size if rir is not None else min(self.rir_size, 18), True)
            if rir is not None:
                self.rir.setText(f"RiR {rir:.3f}")
            elif hr is None:
                self.rir.setText("RiR --")
            else:
                vs, sp = last.get("validSec", 0) or 0, last.get("validSpan", 0) or 0
                self.rir.setText(f"RiR 準備中 {min(vs, sp):.0f}/{sp:.0f}秒")
            qt, qc = QUALITY.get(q, ("--", gray))
            st = "心電計を待っています" if empty else str(last.get("state", "不明"))
            sc = STATE_COLORS.get(st, gray) if connected else gray
            if not connected:
                qc = gray
            self.q_chip.setText("信号 " + qt)
            rechip(self.q_chip, qc)
            self.s_chip.setText(st)
            rechip(self.s_chip, sc)
            d = last.get("detect")
            if isinstance(d, dict) and not d.get("default", True):
                self.det.setText("R波の検出: " + core.detect_summary(d))
            else:
                self.det.setText("")
            # 心拍数・RiR のグラフ
            beats = u["beats"]
            minutes = self.win.minutes
            end = max(float(last.get("elapsed") or 0.0) / 60.0, minutes)
            start = end - minutes
            if beats:
                t = np.array([b[0] for b in beats], dtype=float) / 60.0
                hrv = np.array([b[1] for b in beats], dtype=float)
                rv = np.array([np.nan if b[2] is None else b[2] for b in beats], dtype=float)
                self.hr_curve.setData(t, hrv)
                self.rir_curve.setData(t, rv)
                shown = hrv[t >= start]
                lo = min(50.0, float(np.nanmin(shown)) if len(shown) else 50.0) - 5
                hi = max(120.0, float(np.nanmax(shown)) if len(shown) else 120.0) + 5
                self.hr_plot.setYRange(lo, hi, padding=0)
                fit_ticks(self.hr_plot, lo, hi, (10, 20, 40, 80))
                # RiRは安静や軽い運動では0.1前後と小さいので、0〜0.4を基本にして、上がったら広げる
                rshown = rv[(t >= start) & np.isfinite(rv)]
                rtop = float(np.max(rshown)) if len(rshown) else 0.0
                self.rir_top = 0.4 if rtop <= 0.32 else min(1.0, math.ceil(rtop * 1.25 * 10) / 10)
            else:
                self.hr_curve.setData([], [])
                self.rir_curve.setData([], [])
                self.hr_plot.setYRange(45, 125, padding=0)
            self.hr_plot.setXRange(start, end, padding=0)
            top = getattr(self, "rir_top", 0.4)
            self.rir_plot.setYRange(0, top, padding=0.02)
            fit_ticks(self.rir_plot, 0, top, (0.1, 0.2, 0.5))

        def update_ecg(self, u, now, dt):
            fs = u["fs"]
            wave, wave_end = u["wave"], u["wave_end"]
            color = self.color if u["connected"] else SUB
            self.line.setPen(pg.mkPen(color, width=1.6))
            if wave_end is None:
                self.line.setData([], [])
                self.marks.setData([], [])
                for it in self.rej.values():
                    it.setData([], [])
                self.note.setText("心電計をスマホにつなぐと、ここに心電図が出ます" if u.get("empty")
                                  else "心電図はまだ届いていません(スマホのアプリが古いと出ません)")
                self.note.setPos(-self.win.ecg_seconds / 2, 0)
                self.ecg.setYRange(-1, 1)
                return
            self.note.setText("")
            target = wave_end - ECG_DELAY * fs + (now - u["wave_time"]) * fs
            head = self.head
            if head is None or abs(target - head) > 3 * fs:
                head = target
            else:
                head += dt * fs
                head += 0.1 * (target - head)
            head = min(head, wave_end)
            self.head = head
            first = wave_end - len(wave)
            w = int(self.win.ecg_seconds * fs)
            pad = int(0.8 * fs)
            a = int(head) - w - pad
            b = min(int(head) + pad, wave_end)
            seg = wave[max(0, a - first):max(0, b - first)]
            seg_start = max(a, first)
            if len(seg) < 2:
                self.line.setData([], [])
                return
            seg = np.asarray(seg, dtype=float)
            if np.isfinite(seg).any():
                seg = seg - np.nanmedian(seg)   # 端の平均の取り方で線が跳ねないよう、先に0付近へ寄せる
            y = core.clean_ecg(seg, fs)
            idx = np.arange(len(y)) + seg_start
            keep = (idx > head - w) & (idx <= head)
            xs = (idx[keep] - head) / fs
            ys = y[keep]
            self.line.setData(xs, ys, connect="finite")
            vals = ys[np.isfinite(ys)]
            if len(vals) <= 10:
                return
            lo, hi = np.percentile(vals, [0.5, 99.5])
            span = max(hi - lo, 1.0)
            want = (lo - 0.15 * span, hi + 0.35 * span)
            lim = want if self.ylim is None else tuple(o + 0.15 * (n - o) for o, n in zip(self.ylim, want))
            self.ylim = lim
            self.ecg.setYRange(*lim, padding=0)
            top = lim[1] - 0.09 * (lim[1] - lim[0])
            pk = [p for p in u["peaks"] if head - w < p <= head]
            self.marks.setData([(p - head) / fs for p in pk], [top] * len(pk))

            def height(g):
                k = int(g - seg_start)
                if 0 <= k < len(y) and np.isfinite(y[k]):
                    return y[max(0, k - 3):k + 4].max() + 0.08 * (lim[1] - lim[0])
                return top
            for why, it in self.rej.items():
                gs = [g for g, r in u["rejected"].items() if r == why and head - w < g <= head]
                it.setData([(g - head) / fs for g in gs], [min(top, height(g)) for g in gs])

    # ---- R波の検出の設定(1台を選んだとき、右に出す) ----
    class DetectPanel(QtWidgets.QFrame):
        def __init__(self, win):
            super().__init__()
            self.win = win
            self.setObjectName("panel")
            self.setFixedWidth(330)
            v = QtWidgets.QVBoxLayout(self)
            v.setContentsMargins(16, 14, 16, 14)
            v.setSpacing(8)
            v.addWidget(label("R波の検出", 17, TEXT, True))
            self.who = label("", 12, SUB)
            v.addWidget(self.who)
            hint = label("▼がT波・U波(R波の後のなだらかな山)に付いたら変えます。押すとすぐ効きます。"
                         "×○△が本物のR波に付いたら戻してください。", 12, SUB)
            hint.setWordWrap(True)
            v.addWidget(hint)
            v.addSpacing(4)
            v.addWidget(label("よく使う変え方", 12, SUB, True))
            self.presets = []
            for name, change in PRESETS:
                b = QtWidgets.QPushButton(name)
                set_prop(b, "preset", "true")
                b.clicked.connect(lambda _=False, c=change: self.send(c))
                v.addWidget(b)
                self.presets.append(b)
            v.addSpacing(6)
            v.addWidget(label("細かく変える", 12, SUB, True))
            self.rows = {}
            for key, title in (("minRR", "最短間隔"), ("ampGate", "小さい波を除く"), ("threshold", "しきい値")):
                h = QtWidgets.QHBoxLayout()
                t = label(title, 13)
                val = label("", 14, TEXT, True)
                val.setMinimumWidth(92)
                val.setAlignment(QtCore.Qt.AlignRight | QtCore.Qt.AlignVCenter)
                minus, plus = QtWidgets.QPushButton("−"), QtWidgets.QPushButton("+")
                for b in (minus, plus):
                    set_prop(b, "small", "true")
                minus.clicked.connect(lambda _=False, k=key: self.step(k, -1))
                plus.clicked.connect(lambda _=False, k=key: self.step(k, +1))
                h.addWidget(t, 1)
                h.addWidget(val)
                h.addWidget(minus)
                h.addWidget(plus)
                v.addLayout(h)
                sub = label("", 11, SUB)
                v.addWidget(sub)
                self.rows[key] = (val, minus, plus, sub)
            h = QtWidgets.QHBoxLayout()
            h.addWidget(label("R波の向き", 13), 1)
            self.pol = {}
            for key in ("up", "down", "both"):
                b = QtWidgets.QPushButton(POLARITY[key])
                set_prop(b, "seg", "true")
                b.clicked.connect(lambda _=False, k=key: self.send({"polarity": k}))
                h.addWidget(b)
                self.pol[key] = b
            v.addLayout(h)
            self.reset = QtWidgets.QPushButton("既定に戻す")
            self.reset.clicked.connect(lambda: self.send({"reset": True}))
            v.addWidget(self.reset)
            v.addSpacing(6)
            v.addWidget(label("心電図の印", 12, SUB, True))
            leg = QtWidgets.QGridLayout()
            leg.setHorizontalSpacing(8)
            leg.setVerticalSpacing(2)
            items = [("▼", "R波として数えた山", TEXT)] + [
                ({"x": "×", "o": "○", "t1": "△"}[sym], text, col) for sym, col, text in REJECT.values()]
            self.counts = []
            for r, (mark, text, col) in enumerate(items):
                m = label(mark, 14, col, True)
                leg.addWidget(m, r, 0)
                leg.addWidget(label(text, 12, SUB), r, 1)
                c = label("", 12, SUB)
                c.setAlignment(QtCore.Qt.AlignRight)
                leg.addWidget(c, r, 2)
                self.counts.append(c)
            leg.setColumnStretch(1, 1)
            v.addLayout(leg)
            self.status = label("", 11, WARN)
            self.status.setWordWrap(True)
            v.addWidget(self.status)
            v.addStretch(1)
            self.d = None
            self.i = None

        def send(self, change):
            if self.i is None:
                return
            if self.win.monitor.send_detect(self.i, change):
                self.status.setText("")
                self.refresh()
            else:
                self.status.setText("スマホとつながっていないため、送れませんでした")

        def step(self, key, sign):
            d = self.d or {}
            if key == "minRR":
                cur = float(d.get("minRR", 261))
                new = min(600.0, max(200.0, round((cur + 20 * sign) / 20) * 20.0))
            elif key == "ampGate":
                new = min(0.9, max(0.0, round(float(d.get("ampGate", 0)) + 0.1 * sign, 1)))
            else:
                new = min(15.0, max(1.5, float(d.get("threshold", 4)) + 0.5 * sign))
            self.send({key: new})

        def refresh(self):
            u = self.win.current_unit()
            if u is None:
                return
            self.i = self.win.mode - 1
            self.who.setText(f"{self.win.mode}  {short_name(u['device'], u['name'])}  ・ {u['name']}")
            d = self.win.monitor.detect_of(self.i)
            self.d = d
            ok = d is not None and u["connected"] and bool(u["device"])
            for b in self.presets + list(self.pol.values()) + [self.reset]:
                b.setEnabled(ok)
            for val, minus, plus, sub in self.rows.values():
                minus.setEnabled(ok)
                plus.setEnabled(ok)
            if d is None:
                for val, _, _, sub in self.rows.values():
                    val.setText("--")
                    sub.setText("")
                self.status.setText("このスマホのアプリは古いため、PCから変えられません。新しい版を入れてください。")
                return
            if not u["connected"]:
                self.status.setText("スマホとつながっていないため、変えられません")
            elif not self.status.text().startswith("スマホとつながっていない"):
                self.status.setText("")
            rr, gate, thr = float(d.get("minRR", 261)), float(d.get("ampGate", 0)), float(d.get("threshold", 4))
            self.rows["minRR"][0].setText(f"{rr:.0f} ms")
            self.rows["minRR"][3].setText(f"数えられる心拍数は {60000 / rr:.0f} bpm まで")
            self.rows["ampGate"][0].setText("切" if gate <= 0 else f"{gate * 100:.0f}% 未満")
            self.rows["ampGate"][3].setText("直近のR波の大きさに対する割合" + (f" ・ 除いた山 {int(d.get('dropped', 0))}" if gate > 0 else ""))
            self.rows["threshold"][0].setText(f"{thr:.1f}")
            self.rows["threshold"][3].setText("上げると小さな山を拾いにくい(上げすぎるとR波も落とす)")
            pol = str(d.get("polarity", "up"))
            for k, b in self.pol.items():
                set_prop(b, "on", "true" if k == pol else "false")
            self.reset.setEnabled(ok and not d.get("default", True))
            # 表示中の心電図の印の数
            fs = u["fs"]
            end = u["wave_end"] or 0
            lo = end - self.win.ecg_seconds * fs
            n_pk = sum(1 for p in u["peaks"] if p > lo)
            rej = [r for g, r in u["rejected"].items() if g > lo]
            for c, n in zip(self.counts, [n_pk] + [rej.count(k) for k in REJECT]):
                c.setText(str(n))

    # 1台ぶんの枠の、これより小さくすると文字やグラフが潰れる大きさ。窓に入りきらなければスクロールにする
    MIN_CELL_H = 300      # 4台以上を、ます目に並べるときの1マスの高さ
    MIN_PLOT_H = 120      # 心拍数・RiRのグラフ
    MIN_ECG_SMALL = 60    # 細い心電図
    MIN_ROW_H = 190       # 「全部・心電図を大きく」の1台ぶんの段
    TAB_BAR_H = 7         # タブが入りきらないときに出す、細い横のスクロールバー

    # ---- ウィンドウ ----
    class Window(QtWidgets.QWidget):
        def __init__(self, monitor, minutes, ecg_seconds, ip, port, view=None, mode=0):
            super().__init__()
            self.monitor, self.minutes, self.ecg_seconds = monitor, minutes, ecg_seconds
            self.mode = 0
            self.settings = QtCore.QSettings("btrelay", "monitor_app")
            self.view = view or str(self.settings.value("view", "ecg"))   # ecg = 心電図を大きく、vitals = 心拍数・RiRを大きく
            if self.view not in ("ecg", "vitals"):
                self.view = "ecg"
            self.units = []
            self.widgets = []
            self.layout_key = None
            self.last_fast = time.time()
            self.setWindowTitle("心電図モニター")
            self.resize(1400, 860)
            root = QtWidgets.QVBoxLayout(self)
            root.setContentsMargins(0, 0, 0, 0)
            root.setSpacing(0)
            # 上のバー
            bar = QtWidgets.QFrame()
            bar.setObjectName("bar")
            hb = QtWidgets.QHBoxLayout(bar)
            hb.setContentsMargins(18, 10, 18, 10)
            hb.setSpacing(8)
            title = label("心電図モニター", 17, TEXT, True)
            hb.addWidget(title)
            hb.addSpacing(16)
            # 台数が多くてタブが入りきらないときは、詰めずに横にスクロールする
            tabs = QtWidgets.QWidget()
            self.tabs_box = QtWidgets.QHBoxLayout(tabs)
            self.tabs_box.setContentsMargins(0, 0, 0, 0)
            self.tabs_box.setSpacing(6)
            self.tabs_box.addStretch(1)
            self.tabs_scroll = QtWidgets.QScrollArea()
            self.tabs_scroll.setWidget(tabs)
            self.tabs_scroll.setWidgetResizable(True)
            self.tabs_scroll.setFrameShape(QtWidgets.QFrame.NoFrame)
            self.tabs_scroll.setVerticalScrollBarPolicy(QtCore.Qt.ScrollBarAlwaysOff)
            self.tabs_scroll.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarAsNeeded)
            self.tabs_scroll.setSizePolicy(QtWidgets.QSizePolicy.Expanding, QtWidgets.QSizePolicy.Fixed)
            self.tabs_scroll.setObjectName("tabs")
            self.tabs = tabs
            hb.addWidget(self.tabs_scroll, 1)
            # 切断した心電計の枠をまとめて消す(切断した枠があるときだけ出す)
            self.clear_btn = QtWidgets.QPushButton("")
            self.clear_btn.setToolTip("データが届かなくなった心電計の枠を消します。つなぎ直すと、また出てきます")
            self.clear_btn.setCursor(QtCore.Qt.PointingHandCursor)
            self.clear_btn.clicked.connect(self.clear_disconnected)
            self.clear_btn.hide()
            hb.addWidget(self.clear_btn)
            # 表示の切り替え(V キーでも切り替わる。次に開いたときも同じ表示で始まる)
            self.view_btns = {}
            for key, text in (("ecg", "心電図を大きく"), ("vitals", "心拍数・RiRを大きく")):
                b = QtWidgets.QPushButton(text)
                set_prop(b, "seg", "true")
                set_prop(b, "on", "true" if key == self.view else "false")
                b.setCursor(QtCore.Qt.PointingHandCursor)
                b.clicked.connect(lambda _=False, k=key: self.set_view(k))
                hb.addWidget(b)
                self.view_btns[key] = b
            self.theme_btn = QtWidgets.QPushButton("ライト" if THEME == "dark" else "ダーク")
            self.theme_btn.setToolTip("明るい配色と暗い配色を切り替える(L キー)")
            self.theme_btn.setCursor(QtCore.Qt.PointingHandCursor)
            self.theme_btn.clicked.connect(self.switch_theme)
            hb.addWidget(self.theme_btn)
            hb.addSpacing(12)
            self.conn = chip("待機中", SUB)
            hb.addWidget(self.conn)
            hb.addWidget(label(f"{ip}:{port}", 12, SUB))
            hb.addWidget(chip("確認コード " + relay_tls.code(), ACCENT))
            for i in range(hb.count()):   # 上のバーの部品は、バーの高さに引き伸ばさず縦の真ん中にそろえる
                w = hb.itemAt(i).widget()
                if w is not None and w is not self.tabs_scroll:
                    hb.setAlignment(w, QtCore.Qt.AlignVCenter)
            root.addWidget(bar)
            self.body = QtWidgets.QWidget()
            root.addWidget(self.body, 1)
            self.body_layout = QtWidgets.QHBoxLayout(self.body)
            self.body_layout.setContentsMargins(14, 12, 14, 12)
            self.body_layout.setSpacing(12)
            self.content = None
            self.panel = DetectPanel(self)
            self.panel.hide()
            self.ip, self.port = ip, port

            self.t_full = QtCore.QTimer(self)
            self.t_full.timeout.connect(self.full)
            self.t_full.start(1000)
            self.t_fast = QtCore.QTimer(self)
            self.t_fast.timeout.connect(self.fast)
            self.t_fast.start(ECG_FPS_MS)
            QtGui.QShortcut(QtGui.QKeySequence("0"), self, lambda: self.set_mode(0))
            QtGui.QShortcut(QtGui.QKeySequence("A"), self, lambda: self.set_mode(0))
            for k in range(1, 10):
                QtGui.QShortcut(QtGui.QKeySequence(str(k)), self, lambda k=k: self.set_mode(k))
            QtGui.QShortcut(QtGui.QKeySequence("Right"), self, lambda: self.set_mode((self.mode + 1) % (len(self.units) + 1)))
            QtGui.QShortcut(QtGui.QKeySequence("Left"), self, lambda: self.set_mode((self.mode - 1) % (len(self.units) + 1)))
            QtGui.QShortcut(QtGui.QKeySequence("L"), self, self.switch_theme)
            QtGui.QShortcut(QtGui.QKeySequence("V"), self, lambda: self.set_view("vitals" if self.view == "ecg" else "ecg"))
            self.mode = min(mode, len(self.monitor.units()))
            self.full()

        def current_unit(self):
            if 1 <= self.mode <= len(self.units):
                return self.units[self.mode - 1]
            return None

        def switch_theme(self):
            theme = "light" if THEME == "dark" else "dark"
            self.settings.setValue("theme", theme)
            self.t_full.stop()
            self.t_fast.stop()
            new = open_window(theme, self.view, self.mode)
            new.setGeometry(self.geometry())
            if self.isMaximized():
                new.showMaximized()
            else:
                new.show()
            self.close()
            self.deleteLater()

        def set_view(self, view):
            if view != self.view:
                self.view = view
                self.settings.setValue("view", view)
                for k, b in self.view_btns.items():
                    set_prop(b, "on", "true" if k == view else "false")
                self.layout_key = None
                self.full()

        def set_mode(self, mode):
            mode = max(0, min(len(self.units), mode))
            if mode != self.mode:
                self.mode = mode
                self.layout_key = None
                self.full()

        # 台数や表示の切り替えが変わったら、作り直す
        def rebuild(self):
            n = len(self.units)
            if self.content is not None:
                self.body_layout.removeWidget(self.scroll)
                self.scroll.hide()           # 消えるのは次のイベント処理なので、それまで前の画面が残って見えないようにする
                self.scroll.deleteLater()
            self.body_layout.removeWidget(self.panel)
            self.panel.hide()
            # タブ
            while self.tabs_box.count() > 1:     # 最後の伸び縮み(stretch)は残す
                w = self.tabs_box.takeAt(0).widget()
                if w:
                    w.hide()
                    w.deleteLater()
            if n:
                for m, text in [(0, "全部")] + [(k + 1, f"{k + 1}  {'--' if u.get('empty') else tab_name(short_name(u['device'], u['name']), n)}")
                                               for k, u in enumerate(self.units)]:
                    b = QtWidgets.QPushButton(text)
                    if m and self.units[m - 1]["device"]:
                        b.setToolTip(core.full_device(self.units[m - 1]["device"]))   # 長い元の名前
                    set_prop(b, "tab", "true")
                    set_prop(b, "on", "true" if m == self.mode else "false")
                    if m:
                        c = unit_color(m - 1)
                        if m != self.mode:
                            b.setStyleSheet(f"QPushButton {{ color: {c}; border-color: {rgba(c, 0.55)}; }}")
                    b.setCursor(QtCore.Qt.PointingHandCursor)
                    b.clicked.connect(lambda _=False, m=m: self.set_mode(m))
                    self.tabs_box.insertWidget(self.tabs_box.count() - 1, b)
            # 台数が多くて文字やグラフが潰れそうなときは、詰め込まずに縦にスクロールする
            self.fit_tabs()
            self.content = QtWidgets.QWidget()
            self.scroll = QtWidgets.QScrollArea()
            self.scroll.setWidget(self.content)
            self.scroll.setWidgetResizable(True)
            self.scroll.setFrameShape(QtWidgets.QFrame.NoFrame)
            self.scroll.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarAlwaysOff)
            self.body_layout.insertWidget(0, self.scroll, 1)
            self.widgets = []
            if n == 0:
                v = QtWidgets.QVBoxLayout(self.content)
                v.addStretch(1)
                for text, size, color in (("スマホからの接続を待っています", 22, TEXT),
                                          (f"このPCのIPアドレス {self.ip}  ポート {self.port}", 15, SUB),
                                          ("確認コード " + relay_tls.code(), 30, ACCENT),
                                          ("スマホのアプリの「接続」タブでこのPCを選び、「PCに解析結果を表示」を始めてください", 13, SUB)):
                    w = label(text, size, color, size >= 22)
                    w.setAlignment(QtCore.Qt.AlignCenter)
                    v.addWidget(w)
                    v.addSpacing(8)
                    if size == 22:
                        self.wait_title = w
                # iPhoneとつながったが心電計のデータがまだ無いとき、その旨をここに出す
                self.wait_note = label("", 15, GOOD, True)
                self.wait_note.setAlignment(QtCore.Qt.AlignCenter)
                self.wait_note.setWordWrap(True)
                v.addSpacing(8)
                v.addWidget(self.wait_note)
                v.addStretch(1)
                self.update_wait()
                return
            g = QtWidgets.QGridLayout(self.content)
            g.setContentsMargins(0, 0, 0, 0)
            g.setHorizontalSpacing(10)
            g.setVerticalSpacing(10)
            if self.view == "vitals" and self.mode == 0 and n >= 4:
                # 全部・心拍数とRiRを大きく(4台以上): 横に長くなりすぎないよう、ます目に並べる。
                # 4台は横2×縦2、5〜6台は横3×縦2、7台以上は横3で縦に増やす。
                # 1台ぶんのます目は、左にカード、右に心拍数とRiRのグラフを上下に、下に細い心電図
                cols = 2 if n == 4 else 3
                for k in range(n):
                    u = Unit(self, k, big=False)
                    cell = QtWidgets.QWidget()
                    cell.setSizePolicy(QtWidgets.QSizePolicy.Ignored, QtWidgets.QSizePolicy.Ignored)   # ます目を同じ大きさにそろえる
                    cg = QtWidgets.QGridLayout(cell)
                    cg.setContentsMargins(0, 0, 0, 0)
                    cg.setHorizontalSpacing(8)
                    cg.setVerticalSpacing(6)
                    u.card.setMinimumWidth(190 if cols == 3 else 230)
                    u.card.setMaximumWidth(210 if cols == 3 else 250)
                    cg.addWidget(u.card, 0, 0, 2, 1)
                    cg.addWidget(u.hr_plot, 0, 1)
                    cg.addWidget(u.rir_plot, 1, 1)
                    cg.addWidget(u.ecg, 2, 0, 1, 2)
                    cg.setRowStretch(0, 3)
                    cg.setRowStretch(1, 3)
                    cg.setRowStretch(2, 1)
                    cg.setColumnStretch(1, 1)
                    cell.setMinimumHeight(max(MIN_CELL_H, u.card.minimumSizeHint().height() + MIN_ECG_SMALL))
                    g.addWidget(cell, k // cols, k % cols)
                    self.widgets.append(u)
                g.setHorizontalSpacing(16)
                g.setVerticalSpacing(14)
                for r in range((n + cols - 1) // cols):
                    g.setRowStretch(r, 1)
                for c in range(cols):
                    g.setColumnStretch(c, 1)
            elif self.view == "vitals" and self.mode == 0:
                # 全部・心拍数とRiRを大きく: 1台1段(カード | 心拍数 | RiR)、その下に細い心電図
                for k in range(n):
                    u = Unit(self, k, big=False)
                    g.addWidget(u.card, 2 * k, 0, 2, 1)
                    g.addWidget(u.hr_plot, 2 * k, 1)
                    g.addWidget(u.rir_plot, 2 * k, 2)
                    g.addWidget(u.ecg, 2 * k + 1, 1, 1, 2)
                    u.hr_plot.setMinimumHeight(MIN_PLOT_H)
                    u.rir_plot.setMinimumHeight(MIN_PLOT_H)
                    u.ecg.setMinimumHeight(MIN_ECG_SMALL)
                    g.setRowStretch(2 * k, 4)
                    g.setRowStretch(2 * k + 1, 1)
                    self.widgets.append(u)
                g.setColumnStretch(1, 1)
                g.setColumnStretch(2, 1)
            elif self.view == "vitals":
                # 1台・心拍数とRiRを大きく: 左に大きな数字、右に心拍数とRiRのグラフ、下に細い心電図
                k = self.mode - 1
                u = Unit(self, k, big=True)
                u.set_selected(True)
                g.addWidget(u.card, 0, 0, 2, 1)
                g.addWidget(u.hr_plot, 0, 1)
                g.addWidget(u.rir_plot, 1, 1)
                g.addWidget(u.ecg, 2, 0, 1, 2)
                g.setRowStretch(0, 3)
                g.setRowStretch(1, 3)
                g.setRowStretch(2, 1)
                g.setColumnStretch(1, 1)
                self.widgets.append(u)
                self.body_layout.addWidget(self.panel)
                self.panel.show()
            elif self.mode == 0:
                # 全部: 1台1行(カード | 心電図 | 心拍数・RiR)
                for k in range(n):
                    u = Unit(self, k, big=False)
                    g.addWidget(u.card, 2 * k, 0, 2, 1)
                    g.addWidget(u.ecg, 2 * k, 1, 2, 1)
                    g.addWidget(u.hr_plot, 2 * k, 2)
                    g.addWidget(u.rir_plot, 2 * k + 1, 2)
                    u.ecg.setMinimumHeight(MIN_ROW_H)
                    u.hr_plot.setMinimumHeight(MIN_ROW_H // 2 - 5)
                    u.rir_plot.setMinimumHeight(MIN_ROW_H // 2 - 5)
                    self.widgets.append(u)
                g.setColumnStretch(1, 5)
                g.setColumnStretch(2, 2)
            else:
                # 1台: 上に大きな心電図、下にカードと心拍数・RiR、右にR波の検出の設定
                k = self.mode - 1
                u = Unit(self, k, big=True)
                u.set_selected(True)
                g.addWidget(u.ecg, 0, 0, 1, 3)
                g.addWidget(u.card, 1, 0)
                g.addWidget(u.hr_plot, 1, 1)
                g.addWidget(u.rir_plot, 1, 2)
                g.setRowStretch(0, 5)
                g.setRowStretch(1, 3)
                g.setColumnStretch(1, 1)
                g.setColumnStretch(2, 1)
                self.widgets.append(u)
                self.body_layout.addWidget(self.panel)
                self.panel.show()

        def full(self):
            self.units = self.monitor.units()
            n = len(self.units)
            self.mode = min(self.mode, n)
            key = (n, self.mode, self.view, tuple(u["key"] for u in self.units))
            if key != self.layout_key:
                self.layout_key = key
                self.rebuild()
            real = [u for u in self.units if not u.get("empty")]
            live = sum(1 for u in real if u["connected"])
            via = self.monitor.route_note()   # USB・Bluetoothでつながっている分(Wi-Fiだけなら空)
            via = f"  ({via})" if via else ""
            if n and not real:   # iPhoneとはつながったが、心電計のデータはまだ無い(空の枠だけ)
                self.conn.setText("スマホと接続中" + via)
            elif n == 0:
                self.conn.setText("スマホと接続中" + via if self.monitor.mirror_links else "待機中")
                self.update_wait()
            else:
                self.conn.setText(f"受信中 {live}/{len(real)}台" + via)
            gone = sum(1 for u in real if not u["connected"])
            self.clear_btn.setVisible(gone > 0)
            self.clear_btn.setText(f"切断した{gone}台の枠を消す")
            for w in self.widgets:
                w.update_info(self.units[w.i])
            if self.mode:
                self.panel.refresh()

        def fit_tabs(self):
            """タブの欄の大きさを合わせる。全部入れば横幅いっぱいまで広げ、入りきらなければ細いスクロールバーを付ける。"""
            self.tabs.adjustSize()
            want = self.tabs.sizeHint()
            self.tabs_scroll.setMinimumWidth(min(want.width(), 180))
            self.tabs_scroll.setFixedHeight(want.height() + (TAB_BAR_H if want.width() > self.tabs_scroll.width() else 0))

        def resizeEvent(self, e):
            super().resizeEvent(e)
            if hasattr(self, "tabs"):
                QtCore.QTimer.singleShot(0, self.fit_tabs)

        def clear_disconnected(self):
            self.monitor.clear_disconnected()
            self.mode = 0
            self.layout_key = None
            self.full()

        def update_wait(self):
            """待機中の画面の、iPhoneとのつながりの説明を書き直す。"""
            note = getattr(self, "wait_note", None)
            if note is None or self.units:
                return
            try:
                lines = self.monitor.link_status()
                note.setText("\n".join(lines))
                self.wait_title.setText("心電計のデータを待っています" if self.monitor.mirror_links else "スマホからの接続を待っています")
            except RuntimeError:   # 画面を作り直した直後
                pass

        def fast(self):
            now = time.time()
            dt = min(1.0, now - self.last_fast)
            self.last_fast = now
            if not self.widgets:
                return
            units = self.monitor.units()
            for w in self.widgets:
                if w.i < len(units):
                    w.update_ecg(units[w.i], now, dt)

    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication(sys.argv)
    setup_fonts(QtGui, app)
    def open_window(theme, view=None, mode=0):
        apply_theme(theme)
        pg.setConfigOptions(background=PANEL, foreground=SUB)
        app.setStyleSheet(style())
        return Window(args.monitor, args.minutes, args.ecg_seconds, args.ip, args.port, view, mode)

    saved = QtCore.QSettings("btrelay", "monitor_app").value("theme", "dark")
    win = open_window(getattr(args, "theme", None) or str(saved), getattr(args, "view", None))
    return app, win


# ---- 作り物のデータ(--demo) ----
# 1人ぶんの心拍数とRiRの動き。値は、2026年12月8日の消防学校の消火訓練で測った結果(暫定)に合わせた:
#   訓練前の心拍数は中央値で約95 bpm、訓練中は100〜115 bpm。そのあいだのRiRは0.05前後でほとんど変わらない。
#   心拍数がいちばん高い時間帯(中央値で約140 bpm)にだけ、RiRが中央値で約0.18まで上がる(高い人はさらに上がる)。
# (訓練前の心拍数, 負荷が上がりきったときの心拍数, 訓練前のRiR, 上がりきったときのRiR, 上がり始め[秒], 上がりきるまで[秒])
DEMO_PROFILES = [
    (95, 152, 0.05, 0.34, 40, 360),    # RiRがはっきり上がる人
    (100, 113, 0.045, 0.06, 40, 300),  # 心拍数は上がるが、RiRはほとんど上がらない人
    (97, 138, 0.05, 0.19, 120, 330),   # 遅れて、中くらいに上がる人(中央値くらい)
    (104, 115, 0.05, 0.065, 60, 300),  # RiRがほとんど上がらない人
    (92, 146, 0.06, 0.27, 20, 300),    # 早めに上がる人
    (99, 118, 0.05, 0.08, 90, 320),    # 少しだけ上がる人
]
DEMO_CYCLE = 960     # 16分で1回り(上がる → 高いまま → 下がる → 休む)。デモを長く流しても動き続ける
DEMO_HOLD_END = 600
DEMO_RECOVER = 180


def demo_level(t, onset, ramp):
    """負荷の大きさ(0〜1)。t秒のときの、訓練前から上がりきったときまでの割合。"""
    x = t % DEMO_CYCLE
    if x < onset:
        return 0.0
    if x < DEMO_HOLD_END:
        a = min(1.0, (x - onset) / ramp)
        return a * a * (3 - 2 * a)
    a = min(1.0, (x - DEMO_HOLD_END) / DEMO_RECOVER)
    return 1.0 - a * a * (3 - 2 * a)


class DemoFeeder:
    """iPhoneの代わりに、作り物の心電図と解析結果を1秒ごとに流す。R波の検出の設定も受け付ける(T波の扱いだけを真似る)。
    心拍数とRiRは、実際の訓練の測定結果に合わせて、少しずつ上がる人と上がらない人を作る(DEMO_PROFILES)。"""

    def __init__(self, monitor, units=2):
        self.monitor = monitor
        self.fs = 250
        self.units = []
        rng = np.random.default_rng(7)
        for k in range(units):
            prof = DEMO_PROFILES[k % len(DEMO_PROFILES)]
            self.units.append(dict(name=["あおいのiPhone", "研究室のiPhone", "隊員3のiPhone", "隊員4のiPhone", "隊員5のiPhone", "隊員6のiPhone"][k % 6],
                                   device=f"KK-00{12345678 + 1111111 * k}", hr=prof[0], prof=prof, t_amp=0.75 if k == 0 else 0.35,
                                   detect=dict(minRR=261.0, threshold=4.0, polarity="up", ampGate=0.0, default=True, dropped=0),
                                   beats=[], r=[], next_r=1.0, hr_noise=0.0, rir_noise=0.0,
                                   rng=np.random.default_rng(int(rng.integers(1 << 30)))))
        self.n = 0
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True).start()

    class WS:
        def __init__(self, feeder, k):
            self.feeder, self.k = feeder, k

        async def send(self, text):
            m = json.loads(text)
            u = self.feeder.units[self.k]
            d = u["detect"]
            ch = m.get("detect", {})
            if ch.get("reset"):
                d.update(minRR=261.0, threshold=4.0, polarity="up", ampGate=0.0)
            for key in ("minRR", "threshold", "ampGate", "polarity"):
                if key in ch:
                    d[key] = ch[key]
            d["default"] = (d["minRR"] == 261.0 and d["threshold"] == 4.0 and d["polarity"] == "up" and d["ampGate"] == 0)

    def step(self):
        """1秒ぶん進める。"""
        fs = self.fs
        n0 = self.n
        n1 = n0 + fs
        t = np.arange(n0, n1) / fs
        for k, u in enumerate(self.units):
            hr0, hr1, rir0, rir1, onset, ramp = u["prof"]
            lv = demo_level(n1 / fs, onset, ramp)
            # ゆっくりした揺らぎ(心拍数は数bpm、RiRは0.01ほど)
            u["hr_noise"] = 0.97 * u["hr_noise"] + u["rng"].normal(0, 0.35)
            u["rir_noise"] = 0.97 * u["rir_noise"] + u["rng"].normal(0, 0.0015)
            u["hr"] = hr0 + (hr1 - hr0) * lv + u["hr_noise"]
            rir_true = max(0.01, rir0 + (rir1 - rir0) * lv + u["rir_noise"] * (1 + lv))
            y = 40 * np.sin(2 * math.pi * 0.25 * t) + 6 * np.sin(2 * math.pi * 31 * t)
            rr = 60.0 / u["hr"]
            toff, poff = min(0.3, 0.4 * rr), min(0.16, 0.2 * rr)   # 心拍数が高いと、T波・P波はR波に近づく
            while u["next_r"] < n1 / fs + 1:
                u["r"].append(u["next_r"])
                u["next_r"] += rr * (1 + 0.04 * math.sin(u["next_r"] / 7 + k))
            for c in u["r"]:
                for off, amp, sig in ((-poff, 60, 0.025), (0.0, 900, 0.011), (0.035, -220, 0.01), (toff, 900 * u["t_amp"], 0.03)):
                    cc = c + off
                    if n0 / fs - 0.3 < cc < n1 / fs + 0.3:
                        y += amp * np.exp(-0.5 * ((t - cc) / sig) ** 2)
            u["r"] = [c for c in u["r"] if c > n0 / fs - 5]
            d = u["detect"]
            t_rejected = d["minRR"] >= 340 or d["ampGate"] >= 0.4 or u["t_amp"] < 0.5
            why = "interval" if d["minRR"] >= 340 else "small"
            recent = [c for c in u["r"] if n1 / fs - 3 - 0.6 < c < n1 / fs - 0.6]
            peaks = [int(c * fs) for c in recent]
            rejected = []
            for c in recent:
                g = int((c + toff) * fs)
                if c + toff > n1 / fs - 0.6:
                    continue
                if t_rejected:
                    if u["t_amp"] >= 0.5:
                        rejected.append([g, why])
                else:
                    peaks.append(g)
            peaks.sort()
            if t_rejected and u["t_amp"] >= 0.5 and why == "small":
                d["dropped"] = d.get("dropped", 0) + 1
            hr_now = u["hr"] * (1 if t_rejected else 2)
            elapsed = n1 / fs
            u["beats"].append([elapsed, hr_now, rir_true if elapsed > 30 else None])
            key = self.monitor.on_message(json.dumps(dict(
                name=u["name"], device=u["device"], elapsed=elapsed, hr=hr_now,
                rir=u["beats"][-1][2], validSec=min(elapsed, 120), validSpan=120, quality=0 if k != 1 else 1,
                state="運動" if lv > 0.6 else "軽い動き" if lv > 0.15 else "安静", **{"from": len(u["beats"]) - 1}, beats=[u["beats"][-1]],
                fs=fs, waveStart=n0, wave=[int(v + 8192) for v in y], peaks=peaks, rejected=rejected, detect=dict(d))))
            self.monitor.attach(key, DemoFeeder.WS(self, k), self.loop)
        self.n = n1

    def prefill(self, seconds):
        for _ in range(seconds):
            self.step()


def main():
    if "--check-ble" in sys.argv:   # exe に Bluetooth の部品が入っているか(CIで確かめる)
        import side_link
        side_link.check_ble()
        print("BLE OK")
        return
    ap = argparse.ArgumentParser(description="スマホのアプリの心電図と解析結果をPCに表示する(新しい画面)")
    ap.add_argument("--minutes", type=float, default=10.0, help="心拍数・RiRのグラフに表示する時間[分](既定10)")
    ap.add_argument("--ecg-seconds", type=float, default=6.0, help="心電図に表示する長さ[秒](既定6)")
    ap.add_argument("--port", type=int, default=core.PORT)
    ap.add_argument("--theme", choices=["dark", "light"], help="配色(dark = 暗い、light = 明るい)。省くと前回の配色")
    ap.add_argument("--view", choices=["ecg", "vitals"], help="始めの表示(ecg = 心電図を大きく、vitals = 心拍数・RiRを大きく)。省くと前回の表示")
    ap.add_argument("--demo", type=int, nargs="?", const=2, default=0, help="作り物のデータで試す(台数。既定2)")
    ap.add_argument("--demo-from", type=int, default=12, help="作り物のデータを何秒目から見せるか(既定12。240にすると、RiRが上がり始めたところから)")
    args = ap.parse_args()
    relay_tls.console_utf8()

    monitor = core.Monitor()
    args.monitor = monitor
    args.ip = core.local_ip()
    relay_tls.server_context()   # 鍵と証明書が無ければここで作る
    if args.demo:
        feeder = DemoFeeder(monitor, args.demo)
        feeder.prefill(args.demo_from)
    else:
        threading.Thread(target=lambda: asyncio.run(core.serve(monitor, args.port)), daemon=True).start()
    try:   # exeをダブルクリックで開いたときは黒い画面が無いので、出せなくても続ける
        print(f"待機中。このPCのIPアドレス: {args.ip}  ポート: {args.port}  確認コード: {relay_tls.code()}")
    except Exception:
        pass
    app, win = run(args)
    if args.demo:
        from PySide6 import QtCore
        t0 = time.time()
        timer = QtCore.QTimer(app)   # 配色を切り替えるとウィンドウを作り直すので、アプリに付けておく

        def tick():
            while feeder.n / feeder.fs < args.demo_from + (time.time() - t0):
                feeder.step()
        timer.timeout.connect(tick)
        timer.start(250)
    win.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
