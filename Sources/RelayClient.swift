import Foundation

/// PCへ WebSocket(wss://<PC>:9750、TLSで暗号化)でBLEパケットをそのまま送る。
/// 形式(複数台対応): 1バイトの種類(0x80 + 0x01=心電 / 0x02=動き / 0x03=5秒ごと)
///   + 1バイトの識別子の長さ L + 識別子(製造番号, UTF-8, L バイト) + BLEパケット。
/// 旧形式(1バイトの種類 0x01〜0x03 + BLEパケット)とは、先頭バイトの最上位ビットで区別できる。
/// PCにつながっていない間はためておき、PCが文字メッセージ "pull" を送ってきたら全部送る。
final class RelayClient: NSObject, ObservableObject, URLSessionWebSocketDelegate {
    @Published var running = false
    @Published var connected = false
    @Published var pending: PendingPC? = nil     // 初めてのPC。確認コードの照合待ち
    @Published var mismatch = false               // 覚えたPCと証明書が違った
    @Published var attempts = 0                   // つなごうとした回数(つながったら0に戻す)
    @Published var lastTry: Date? = nil           // 最後につなごうとした時刻
    @Published var lastError: String? = nil       // うまくいかない理由(画面に出す)
    @Published var bufferedCount = 0
    @Published var sentCount = 0

    static let port = 9750
    private let maxBuffer = 400_000          // 約1時間以上ぶん
    private var buffer: [Data] = []
    private var flushing = false
    private var host = ""
    private var task: URLSessionWebSocketTask?
    private var session: URLSession!
    private var retry: Timer?
    private var answerTimer: Timer?               // PCから返事が無いまま待ち続けないよう、10秒で区切る

    /// 画面に出す、いまの状態。
    var statusText: String {
        if connected { return "接続中(暗号化)" }
        if !running { return "未接続" }
        if pending != nil { return "確認コードの照合待ち" }
        if mismatch { return "止めています" }
        return attempts <= 1 ? "つないでいます" : "つないでいます(\(attempts)回目)"
    }

    /// つないでいる最中か(くるくるを出す)。
    var busy: Bool { running && !connected && pending == nil && !mismatch }

    override init() {
        super.init()
        session = URLSession(configuration: .default, delegate: self, delegateQueue: .main)
        NotificationCenter.default.addObserver(self, selector: #selector(pinsForgotten), name: TLSPin.forgotNotification, object: nil)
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
        if running { connect() }
    }

    func start(host: String) {
        retry?.invalidate()     // 続けて押されても、つなぎ直しのタイマーが重ならないように
        self.host = host
        running = true
        connect()
        retry = Timer.scheduledTimer(withTimeInterval: 3, repeats: true) { [weak self] _ in
            guard let self, self.running, !self.connected, self.task == nil, self.pending == nil else { return }
            self.connect()
        }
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
            self.flushing = false
            t.cancel()
        }
    }

    private func listen(_ t: URLSessionWebSocketTask?) {
        t?.receive { [weak self] result in
            guard let self, t === self.task else { return }
            switch result {
            case .success(let msg):
                if case .string(let s) = msg, s.hasPrefix("pull") { self.flush() }
                self.listen(t)
            case .failure:
                self.dropped()
            }
        }
    }

    private func dropped() {
        if connected { lastError = LinkError.lost }
        task = nil
        connected = false
        flushing = false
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
        if running { task?.cancel(); task = nil; connect() }
    }

    func urlSession(_ s: URLSession, webSocketTask t: URLSessionWebSocketTask, didOpenWithProtocol p: String?) {
        guard t === task else { return }
        connected = true
        attempts = 0
        lastError = nil
        answerTimer?.invalidate(); answerTimer = nil
        t.send(.string("hello buffered=\(buffer.count)")) { _ in }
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

    func send(kind: UInt8, device: String, packet: Data) {
        let id = Data(device.utf8.prefix(255))
        var m = Data([0x80 | kind, UInt8(id.count)]); m.append(id); m.append(packet)
        if connected, !flushing, let t = task {
            t.send(.data(m)) { [weak self] err in
                guard let self else { return }
                if err == nil { self.sentCount += 1 } else { self.keep(m); self.dropped() }
            }
        } else {
            keep(m)
        }
    }

    private func keep(_ m: Data) {
        buffer.append(m)
        if buffer.count > maxBuffer { buffer.removeFirst(buffer.count - maxBuffer) }
        bufferedCount = buffer.count
    }

    /// ためた分を古い順に全部送る。その間に来た新しいパケットは後ろに並べて順序を保つ。
    private func flush() {
        guard !flushing, connected, let t = task else { return }
        flushing = true
        func next() {
            guard connected, t === task, !buffer.isEmpty else {
                flushing = false; bufferedCount = buffer.count; return
            }
            let m = buffer.removeFirst()
            bufferedCount = buffer.count
            t.send(.data(m)) { [weak self] err in
                guard let self else { return }
                if err == nil { self.sentCount += 1; next() }
                else { self.buffer.insert(m, at: 0); self.bufferedCount = self.buffer.count; self.dropped() }
            }
        }
        next()
    }
}
