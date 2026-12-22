# bluetooth_relay_ios: 心電計 → iPhone → PC 中継アプリ(案A)

iPhoneが心電計のBLE通知(0011心電/0012動き/0021)を受け取り、PCへ WebSocket(ws://PC:9750)で
**加工せずに**転送する。PCに繋がらない間はアプリ内にため、PCが `pull` を送ったら全部送る。

## 複数台(kokolog n台 + iPhone m台 → PC 1台)
- 既定の経路は **iPhoneを中継機にする**(心電計 → iPhone → PC)。iPhone 1台で複数の心電計に同時につなげる。
  接続タブの「心電計を探す」で見つけた心電計を押して1台ずつ、または「全部つなぐ」でつなぐ。
  切れた心電計は、その1台だけ自動で再接続する。解析と記録は心電計ごとに分かれ、解析タブの上で見る心電計を切り替える。
- PCへの生データは心電計の製造番号付きで送る(形式は `RelayClient.swift` と `pc_receiver.py` の先頭)。
  `pc_monitor.py` は (iPhone名, 心電計) ごとに1行で表示する。
- iPhoneを使わず、**PCから直接**心電計につなぐこともできる: `python pc_ble.py`(`pip install bleak`)。
  複数台に同時につなぎ、`pc_receiver.py` と同じ形式で保存する。PCでは解析しない。
  心電計は同時に1つの機器にしかつながらないので、PCでつなぐ心電計はiPhoneアプリで切断しておく。

## ビルド(Macなし)
GitHub Actions(macOS)でビルドし、署名なしの `BluetoothRelay.ipa` を成果物として取得する。
`.github/workflows/build.yml` → Actions の artifact `BluetoothRelay-ipa`。

## iPhoneへの入れ方
- 自分用: Windowsの Sideloadly(無料のApple IDで署名、7日ごとに入れ直し)。
- 複数のiPhone/期限なし: Apple Developer Program(年額約13,000円)+ TestFlight が必要。

## 対応するiPhone
iOS 15 以降(iPhone 6s / SE(第1世代) / 7 以降)。Swift Charts での描画は iOS 16 以降だけで、iOS 15 では Canvas で描く。

## Android版
`android/` にAndroid版がある(iPhone版と同じPC側にそのままつながる)。
APKは GitHub Actions の「android」の成果物 `BluetoothRelay-apk`。入れ方と試し方は `android/README.md`。

## アプリの画面
- 解析: 心拍数とRiRの時間推移、ΔHR と ΣRiR の散布図、信号品質、状態(安静 / 軽い動き / 運動)
- 接続: 心電計(複数台)との接続(心電計ごとの状態、波形と検出したR波)、PCへの送信、PCへの解析結果の表示
- 設定: グラフの時間範囲と描き方(Canvas / Swift Charts)、起動時に心電計・PCを探すかどうか、解析の設定

## PC側
- 生データを受け取る: `python pc_receiver.py`(`pip install websockets zeroconf`)。ポート9750。
  `pc_monitor`(新しい画面も前の画面も)も生データを受け取って同じ形式で `relay_日付_時刻.jsonl` に保存するので、表示するPCでは `pc_monitor` 1つを起動すればよい。
  iPhoneは心電計のデータがあるときだけ解析結果を送るので、心電計をiPhoneにつなぐまでPCの画面には台が出ない(「iPhoneとつながりました」とだけ出る)。
- iPhoneの解析結果を表示する: `python monitor_app.py`(新しい画面。`pip install websockets zeroconf cryptography PySide6-Essentials pyqtgraph numpy`)。ポート9751。
  iPhoneが無くても `python monitor_app.py --demo` で画面を試せる。前の画面は `python pc_monitor.py`(`pip install websockets zeroconf matplotlib`)。
  iPhoneが計算した心拍数とRiRを、iPhone 1台につき1行で表示する。複数のiPhoneを同時に表示できる。
  PCでは解析しない。通信の形式は `pc_monitor.py` の先頭に書いてある。
- Pythonが無いPCでは: GitHub Actions の「pc-monitor-exe」の成果物 `pc-tools-windows` を落として、`pc_monitor.exe`(新しい画面) / `pc_receiver.exe` / `pc_ble.exe` を開く。前の画面は `pc_monitor_classic.exe`。初回はWindowsのファイアウォールの確認が出るので「許可」を押す。
- 通信は暗号化している(TLS)。PC側の鍵と証明書は初回に自動で作り、ホームフォルダの `.btrelay` に置く(`relay_tls.py`)。
  iPhoneが初めてそのPCにつなぐときは確認コードが出るので、PCの画面(pc_receiver はコンソール、pc_monitor はウィンドウ)のコードと同じなら「信頼する」を押す。
  2回目からは自動でつながる。コードが前回と違うPCにはつながらない。`pip install cryptography` が必要。
- どちらも、動かしている間はアプリの「PCを探す」に出る。出ないときはPCのIPアドレスをアプリに入力する。

## 解析部(Analysis/)
心電図からRiRまでの計算(前処理、R波検出、RRIの補正、RiR・ΣRiR・La)をSwiftに書き写したもの。
元は `kokolog_test` の `realtime/pipeline.py`(逐次処理)と、`20261110_viewer_realtime.py` の解析部。
RiRの計算式(`RiRFilters.swift`)は基準プログラム Uef190901 のまま変えない。

- 読み方: `docs/解析部の読み方.md`(ファイルごとの説明とPython版との対応)
- テスト: `cd Analysis && swift test`(Python版の結果を正解として比べる。心電図とジャイロは計算で作った作り物)
- 状態(安静 / 軽い動き / 運動)の判定は `Activity.swift`。元は `realtime/activity.py`(Python版では「安静」を「静止」と呼ぶ)
- 実測データでの確認(Windows):
  1. `cd Analysis && swift run -c release ecgcheck <入力.ecg> swift.csv`
  2. `kokolog_test` で `python -m realtime.export_beats <入力.ecg> py.csv`
  3. `python -m realtime.export_beats --compare py.csv swift.csv`
- 正解データの作り直し: `python Analysis/tools_make_fixtures.py <kokolog_test のフォルダ>`
- 実測の心電データは、このリポジトリ(公開)に入れないこと。
