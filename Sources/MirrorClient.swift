import Foundation

/// 解析結果(心拍数・RiRなど)を、PCの pc_monitor.py へ WebSocket(wss://<PC>:9751、TLSで暗号化)で送る。
/// 1秒に1回、JSONの文字メッセージを1つ送る。PCからは、R波の検出の設定を変える指示が届くことがある。つながっていない間は送らない
/// (つながり直したときに、AnalysisModel が直近の拍をまとめて送り直す)。
final class MirrorClient: NSObject, ObservableObject, URLSessionWebSocketDelegate {
    @Published var running = false
    @Published var connected = false
    @Published var pending: PendingPC? = nil     // 初めてのPC。確認コードの照合待ち
    @Published var mismatch = false               // 覚えたPCと証明書が違った
    @Published var host = ""

    static let port = 9751
    var onOpen: (() -> Void)?
    var onCommand: (([String: Any]) -> Void)?   // PCからの指示(暗号化され、確認コードで照合したPCからだけ届く)
    private var task: URLSessionWebSocketTask?
    private var session: URLSession!
    private var retry: Timer?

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
        stop()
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
        retry?.invalidate(); retry = nil
        task?.cancel(with: .goingAway, reason: nil)
        task = nil
        connected = false
    }

    private func connect() {
        guard let url = URL(string: "wss://\(host):\(Self.port)") else { return }
        let t = session.webSocketTask(with: url)
        task = t
        t.resume()
        listen(t)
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
        task = nil
        connected = false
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
        // 心電計がまだ無くても、PCにこのiPhoneの空の枠が出るよう、名前だけ先に知らせる
        send(["name": AnalysisModel.deviceLabel, "hello": true])
        onOpen?()
    }

    func urlSession(_ s: URLSession, webSocketTask t: URLSessionWebSocketTask,
                    didCloseWith code: URLSessionWebSocketTask.CloseCode, reason: Data?) {
        if t === task { dropped() }
    }

    func urlSession(_ s: URLSession, task t: URLSessionTask, didCompleteWithError e: Error?) {
        if t === task { dropped() }
    }

    func send(_ message: [String: Any]) {
        guard connected, let t = task,
              let data = try? JSONSerialization.data(withJSONObject: message),
              let text = String(data: data, encoding: .utf8) else { return }
        t.send(.string(text)) { [weak self] err in
            if err != nil, let self, t === self.task { self.dropped() }
        }
    }
}
