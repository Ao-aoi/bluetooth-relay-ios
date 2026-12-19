import Foundation
import Network

/// Wi-Fiでつながらないときに、USBケーブルでPCへ送る。
/// このiPhoneが 9753 で待ち受け、PCの pc_monitor がAppleのドライバ(usbmux)を通してつなぎに来る。
/// テザリングは使わない。PCには「Appleデバイス」アプリかiTunesが要り、初めて挿したときは「このコンピュータを信頼」を押す。
/// 待ち受けはWi-Fiからも見えるが、PCの証明書と署名を確かめるまで何も送らない。
final class USBLink: SecureChannel {
    static let port: NWEndpoint.Port = 9753

    private var listener: NWListener?
    private var conn: NWConnection?
    private var retry: Timer?

    init() { super.init(label: "USB") }

    override func activate() {
        guard listener == nil, wanted else { return }
        guard let l = try? NWListener(using: .tcp, on: USBLink.port) else { later(); return }
        listener = l
        l.newConnectionHandler = { [weak self] c in self?.accept(c) }
        l.stateUpdateHandler = { [weak self, weak l] s in
            guard let self, let l, l === self.listener else { return }
            switch s {
            case .ready: self.setIdle(.waiting)
            case .failed, .cancelled:
                self.listener = nil
                if self.wanted { self.setIdle(.unavailable); self.later() }
            default: break
            }
        }
        l.start(queue: .main)
    }

    /// 待ち受けを始められなかった。少し後にもう一度。
    private func later() {
        retry?.invalidate()
        retry = Timer.scheduledTimer(withTimeInterval: 5, repeats: false) { [weak self] _ in self?.activate() }
    }

    override func deactivate() {
        retry?.invalidate(); retry = nil
        conn?.cancel(); conn = nil
        listener?.cancel(); listener = nil
    }

    private func accept(_ c: NWConnection) {
        guard wanted, !linked else { c.cancel(); return }   // 先につながったPCを優先する
        conn?.cancel()
        conn = c
        c.stateUpdateHandler = { [weak self, weak c] s in
            guard let self, let c, c === self.conn else { return }
            switch s {
            case .ready:
                self.beginSession()
                self.read(c)
            case .failed, .cancelled:
                self.conn = nil
                self.endSession()
            default: break
            }
        }
        c.start(queue: .main)
    }

    /// 長さ(4バイト)とメッセージを読む。
    private func read(_ c: NWConnection) {
        c.receive(minimumIncompleteLength: 4, maximumLength: 4) { [weak self] head, _, done, err in
            guard let self, c === self.conn else { return }
            guard err == nil, let head, head.count == 4 else { c.cancel(); return }
            let n = head.reduce(0) { $0 << 8 | Int($1) }
            guard n > 0, n <= 4_000_000 else { c.cancel(); return }
            c.receive(minimumIncompleteLength: n, maximumLength: n) { body, _, _, err in
                guard c === self.conn else { return }
                guard err == nil, let body, body.count == n else { c.cancel(); return }
                self.receive(body)
                if done { c.cancel() } else { self.read(c) }
            }
        }
    }

    override func transmit(_ message: Data) {
        guard let conn else { return }
        var n = UInt32(message.count).bigEndian
        let head = Data(bytes: &n, count: 4)
        conn.send(content: head + message, completion: .contentProcessed { _ in })
    }
}
