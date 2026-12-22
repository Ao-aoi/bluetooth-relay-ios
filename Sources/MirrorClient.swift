import Foundation

/// 解析結果(心拍数・RiRなど)を、PCの pc_monitor.py へ送る。
/// ふだんは Wi-Fi の WebSocket(wss://<PC>:9751、TLSで暗号化)。Wi-Fiでつながる前やつながらないときは、
/// 自動でUSBケーブルかBluetoothに切り替える(順番は Wi-Fi → USB → Bluetooth。Wi-Fiでつながっている間はほかは使わない)。
/// 1秒に1回、JSONの文字メッセージを1つ送る。PCからは、R波の検出の設定を変える指示が届くことがある。つながっていない間は送らない
/// (つながり直したとき・経路が変わったときに、AnalysisModel が直近の拍をまとめて送り直す)。
final class MirrorClient: NSObject, ObservableObject, URLSessionWebSocketDelegate {
    /// いま送っている経路。
    enum Route { case none, wifi, usb, ble }

    @Published var running = false
    @Published var connected = false              // Wi-Fi(WebSocket)でつながっている
    @Published private(set) var route: Route = .none
    @Published private(set) var usbState: SecureChannel.State = .off
    @Published private(set) var bleState: SecureChannel.State = .off
    @Published var sidePending: PendingPC? = nil  // USB・Bluetoothでつないだ初めてのPC。確認コードの照合待ち
    @Published var pending: PendingPC? = nil     // 初めてのPC。確認コードの照合待ち
    @Published var mismatch = false               // 覚えたPCと証明書が違った
    @Published var attempts = 0                   // つなごうとした回数(つながったら0に戻す)
    @Published var lastTry: Date? = nil           // 最後につなごうとした時刻
    @Published var lastError: String? = nil       // うまくいかない理由(画面に出す)
    @Published var host = ""

    static let port = 9751
    var onOpen: (() -> Void)?
    var onCommand: (([String: Any]) -> Void)?   // PCからの指示(暗号化され、確認コードで照合したPCからだけ届く)
    private var task: URLSessionWebSocketTask?
    private var session: URLSession!
    private var retry: Timer?
    private var answerTimer: Timer?               // PCから返事が無いまま待ち続けないよう、10秒で区切る

    let usb = USBLink()
    let ble = BLELink()
    private var watch: Timer?
    private var wifiUp: Date?                     // Wi-Fiでつながった時刻
    private var downSince = Date()                // Wi-Fiが切れた(つながらない)時刻
    private var usbUp: Date?                      // USBでつながった時刻
    /// 切り替えるまでの待ち時間。つながったり切れたりをくり返しても、経路が行ったり来たりしないようにする。
    static let grace: TimeInterval = 5

    /// PCへ送れる経路があるか。
    var canSend: Bool { route != .none }

    /// 画面に出す、いまの状態。
    var statusText: String {
        switch route {
        case .wifi: return "接続中(暗号化)"
        case .usb: return "USBケーブルで接続中(暗号化)"
        case .ble: return "Bluetoothで接続中(暗号化)"
        case .none: break
        }
        if !running { return "未接続" }
        if host.isEmpty { return "USBかBluetoothでPCを待っています" }
        if pending != nil { return "確認コードの照合待ち" }
        if mismatch { return "止めています" }
        return attempts <= 1 ? "つないでいます" : "つないでいます(\(attempts)回目)"
    }

    /// つないでいる最中か(くるくるを出す)。
    var busy: Bool { running && route == .none && pending == nil && !mismatch }

    /// 補助の経路の状態(画面に出す)。
    static func sideText(_ s: SecureChannel.State, usb: Bool) -> String {
        switch s {
        case .off: return "使っていません"
        case .unavailable: return usb ? "使えません" : "Bluetoothがオフです"
        case .waiting: return usb ? "ケーブルとPCを待っています" : "PCを待っています"
        case .checking: return "PCを確かめています"
        case .linked: return "つながっています"
        }
    }

    override init() {
        super.init()
        session = URLSession(configuration: .default, delegate: self, delegateQueue: .main)
        NotificationCenter.default.addObserver(self, selector: #selector(pinsForgotten), name: TLSPin.forgotNotification, object: nil)
        for ch in [usb, ble] as [SecureChannel] {
            ch.onState = { [weak self, weak ch] s in
                guard let self, let ch else { return }
                if ch === self.usb {
                    self.usbState = s
                    if s == .linked { self.usbUp = Date() }
                } else {
                    self.bleState = s
                }
                self.updateRoute()
            }
            ch.onPending = { [weak self, weak ch] p in
                guard let self, let ch else { return }
                if p != nil || self.sidePending?.host == ch.label { self.sidePending = p }
            }
            ch.onCommand = { [weak self] m in self?.onCommand?(m) }
        }
    }

    /// 送る経路を決め直す。変わったら、新しい経路で名前を知らせ、直近の拍を送り直す。
    private func updateRoute() {
        let r: Route = connected ? .wifi : usb.linked ? .usb : ble.linked ? .ble : .none
        guard r != route else { return }
        let old = route
        route = r
        // 前の経路でまだ送っていない分は捨てる(古いものが後から届かないように)
        if old == .usb { usb.flush() }
        if old == .ble { ble.flush() }
        guard r != .none else { return }
        // 心電計がまだ無くても、PCにこのiPhoneの空の枠が出るよう、名前だけ先に知らせる
        send(["name": AnalysisModel.deviceLabel, "hello": true])
        onOpen?()
    }

    /// 1秒ごと: Wi-Fiが落ち着いてつながっていればUSB・Bluetoothをやめ、つながらなければ使い始める。
    private func evaluate() {
        guard running else { return }
        let now = Date()
        if connected {
            if let up = wifiUp, now.timeIntervalSince(up) >= Self.grace {
                usb.stop()
                ble.stop()
            }
        } else if host.isEmpty || now.timeIntervalSince(downSince) >= Self.grace {
            usb.start()
            if usb.linked {
                if let up = usbUp, now.timeIntervalSince(up) >= Self.grace { ble.stop() }
            } else {
                ble.start()
            }
        }
    }

    /// 「登録したPCを消す」の後。確認コードの照合待ちや「コードが違う」を忘れ、接続の記憶(TLS)も捨てて、つなぎ直す。
    /// こうしないと、アプリを終了するまで確認コードが出ないことがあった。
    @objc private func pinsForgotten() {
        pending = nil
        mismatch = false
        task?.cancel(); task = nil
        connected = false
        session.invalidateAndCancel()
        session = URLSession(configuration: .default, delegate: self, delegateQueue: .main)
        sidePending = nil
        usb.forget()
        ble.forget()
        updateRoute()
        if running && !host.isEmpty { connect() }
    }

    func start(host: String) {
        stop()
        self.host = host
        running = true
        downSince = Date()
        if !host.isEmpty {   // IPアドレスが無ければ、USBとBluetoothだけで待つ
            connect()
            retry = Timer.scheduledTimer(withTimeInterval: 3, repeats: true) { [weak self] _ in
                guard let self, self.running, !self.connected, self.task == nil, self.pending == nil else { return }
                self.connect()
            }
        }
        watch = Timer.scheduledTimer(withTimeInterval: 1, repeats: true) { [weak self] _ in self?.evaluate() }
        evaluate()
    }

    func stop() {
        running = false
        attempts = 0
        lastError = nil
        answerTimer?.invalidate(); answerTimer = nil
        retry?.invalidate(); retry = nil
        task?.cancel(with: .goingAway, reason: nil)
        task = nil
        connected = false
        watch?.invalidate(); watch = nil
        usb.stop()
        ble.stop()
        sidePending = nil
        updateRoute()
    }

    private func connect() {
        attempts += 1
        lastTry = Date()
        guard let url = URL(string: "wss://\(host):\(Self.port)") else {
            lastError = "IPアドレスの書き方が正しくありません(例 192.168.0.12)"
            return
        }
        let t = session.webSocketTask(with: url)
        task = t
        t.resume()
        listen(t)
        watchAnswer(t)
    }

    /// 10秒たってもつながらなければ、あきらめて理由を出す(3秒後にまた試す)。
    private func watchAnswer(_ t: URLSessionWebSocketTask) {
        answerTimer?.invalidate()
        answerTimer = Timer.scheduledTimer(withTimeInterval: 10, repeats: false) { [weak self, weak t] _ in
            guard let self, let t, t === self.task, !self.connected, self.pending == nil else { return }
            self.lastError = LinkError.noAnswer
            self.task = nil
            t.cancel()
        }
    }

    /// PCからの指示(R波の検出の設定を変える、など)を受け取る。切断に気づくのにも使う。
    /// 指示は {"cmd": "detect", "device": 心電計の製造番号, "detect": {...}} の形。
    private func listen(_ t: URLSessionWebSocketTask) {
        t.receive { [weak self] result in
            guard let self, t === self.task else { return }
            switch result {
            case .success(let msg):
                if case .string(let text) = msg, let data = text.data(using: .utf8),
                   let obj = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] {
                    DispatchQueue.main.async { self.onCommand?(obj) }
                }
                self.listen(t)
            case .failure: self.dropped()
            }
        }
    }

    private func dropped() {
        if connected {
            lastError = LinkError.lost
            downSince = Date()
        }
        task = nil
        connected = false
        updateRoute()
    }

    /// 暗号化の接続で、相手が覚えたPCかを確かめる。初めてのPCなら、確認コードの照合を待つ。
    func urlSession(_ s: URLSession, task t: URLSessionTask, didReceive challenge: URLAuthenticationChallenge,
                    completionHandler: @escaping (URLSession.AuthChallengeDisposition, URLCredential?) -> Void) {
        switch TLSPin.check(challenge, host: host) {
        case .ok(let cred)?:
            mismatch = false
            completionHandler(.useCredential, cred)
        case .unknown(let fp)?:
            pending = PendingPC(host: host, fingerprint: fp)
            completionHandler(.cancelAuthenticationChallenge, nil)
        case .mismatch?:
            mismatch = true
            completionHandler(.cancelAuthenticationChallenge, nil)
        case nil:
            completionHandler(.performDefaultHandling, nil)
        }
    }

    /// 確認コードが一致したので、このPCを覚えて、つなぎ直す。
    func trust(_ p: PendingPC) {
        TLSPin.trust(p.host, fingerprint: p.fingerprint)
        pending = nil
        if running && !host.isEmpty { task?.cancel(); task = nil; connect() }
        // 同じPCがUSB・Bluetoothでも照合待ちなら、そちらも続ける
        if sidePending?.fingerprint == p.fingerprint { sidePending = nil }
        usb.trust(p.fingerprint)
        ble.trust(p.fingerprint)
    }

    /// USB・Bluetoothでつないだ初めてのPCの確認コードが一致した。
    func trustSide(_ p: PendingPC) {
        TLSPin.trust(p.host, fingerprint: p.fingerprint)
        sidePending = nil
        usb.trust(p.fingerprint)
        ble.trust(p.fingerprint)
        if let w = pending, w.fingerprint == p.fingerprint { trust(w) }
    }

    /// USB・Bluetoothでつないだ初めてのPCを「やめる」。アプリを閉じるまで、そのPCにはUSB・Bluetoothでつながない。
    func rejectSide(_ p: PendingPC) {
        sidePending = nil
        usb.reject(p.fingerprint)
        ble.reject(p.fingerprint)
    }

    func urlSession(_ s: URLSession, webSocketTask t: URLSessionWebSocketTask, didOpenWithProtocol p: String?) {
        guard t === task else { return }
        connected = true
        wifiUp = Date()
        attempts = 0
        lastError = nil
        answerTimer?.invalidate(); answerTimer = nil
        updateRoute()
    }

    func urlSession(_ s: URLSession, webSocketTask t: URLSessionWebSocketTask,
                    didCloseWith code: URLSessionWebSocketTask.CloseCode, reason: Data?) {
        if t === task { dropped() }
    }

    func urlSession(_ s: URLSession, task t: URLSessionTask, didCompleteWithError e: Error?) {
        guard t === task else { return }
        if let e, pending == nil, !mismatch, let why = LinkError.describe(e) { lastError = why }
        dropped()
    }

    func send(_ message: [String: Any]) {
        guard route != .none, let data = try? JSONSerialization.data(withJSONObject: message),
              let text = String(data: data, encoding: .utf8) else { return }
        switch route {
        case .wifi:
            guard let t = task else { return }
            t.send(.string(text)) { [weak self] err in
                if err != nil, let self, t === self.task { self.dropped() }
            }
        case .usb: usb.send(text: text)
        case .ble: ble.send(text: text)
        case .none: break
        }
    }
}
