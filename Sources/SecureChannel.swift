import Foundation
import CryptoKit
import Security

/// Wi-Fiでつながらないときの補助の経路(USBケーブル・Bluetooth)の共通部分。PC側は side_link.py。
///
/// 中身はWi-FiのTLSと同じPCの証明書で守る。
/// 1. つながると、iPhoneが一時的な鍵(ECDH P-256)と乱数を送る(hello)。
/// 2. PCは自分の一時的な鍵と証明書、それらへの署名を返す(auth)。
/// 3. 証明書の指紋が覚えたPCかを確かめ(初めてなら確認コードを出す)、署名を確かめる。
/// 4. 共通鍵(ECDH → HKDF-SHA256)を作り、以後のメッセージは AES-GCM で暗号化する。
///
/// 1つのメッセージは "J" + JSON(手順1・2)か、"E" + 番号(8バイト) + 暗号文(以後全部。中身は JSON を raw deflate で縮めたもの)。
/// 分け方・つなぎ方は経路ごとに違うので、送る・受け取るところだけを子クラスが書く(transmit / receive)。
class SecureChannel: NSObject {
    enum State: Equatable {
        case off            // 使っていない
        case unavailable    // Bluetoothがオフ、など
        case waiting        // PCを待っている
        case checking       // PCを確かめている(確認コードの照合待ちを含む)
        case linked         // つながった(暗号化済み)
    }

    static let info = Data("btrelay-link-v1".utf8)
    static let labels: Set<String> = ["USB", "Bluetooth"]

    let label: String
    var onState: ((State) -> Void)?
    var onPending: ((PendingPC?) -> Void)?
    var onCommand: (([String: Any]) -> Void)?

    private(set) var state: State = .off { didSet { if state != oldValue { onState?(state) } } }
    var linked: Bool { state == .linked }
    private(set) var wanted = false

    private var nonce = Data()
    private var eph: P256.KeyAgreement.PrivateKey?
    private var key: SymmetricKey?
    private var sendCounter: UInt64 = 0
    private var recvCounter: UInt64 = 0
    private var held: (pcEph: Data, fingerprint: String)?   // 確認コードの照合待ち
    private var rejected: Set<String> = []                   // 「やめる」を押したPC(アプリを閉じるまで相手にしない)
    private var ping: Timer?

    init(label: String) {
        self.label = label
        super.init()
    }

    // MARK: 子クラスが書くところ

    /// 待ち受け・知らせを始める。
    func activate() {}
    /// 待ち受け・知らせをやめ、つながりも切る。
    func deactivate() {}
    /// メッセージ1つを送る。
    func transmit(_ message: Data) {}
    /// まだ送っていないメッセージを捨てる(別の経路に移ったとき、古いものが後から届かないように)。
    func flush() {}

    /// 子クラスから: 待ち受けの状態が変わった。
    func setIdle(_ s: State) {
        if !linked && state != .checking || s == .unavailable || s == .off { state = s }
    }

    // MARK: 使う側から

    func start() {
        guard !wanted else { return }
        wanted = true
        state = .waiting
        activate()
    }

    /// やめる。つながっていれば、PCに「別の経路に移った」と知らせてから切る。
    func stop() {
        guard wanted else { return }
        wanted = false
        if linked {
            send(text: "{\"bye\":true}")
            DispatchQueue.main.asyncAfter(deadline: .now() + 1.5) { [weak self] in
                guard let self, !self.wanted else { return }
                self.deactivate()
                self.endSession()
            }
        } else {
            deactivate()
            endSession()
        }
    }

    /// 覚えたPCを全部忘れた。いまのつながりも確かめ直す。
    func forget() {
        rejected.removeAll()
        if state == .checking || linked {
            deactivate()
            endSession()
            if wanted { activate() }
        }
    }

    // MARK: 手順

    /// つながった。hello を送る。
    func beginSession() {
        var r = Data(count: 16)
        _ = r.withUnsafeMutableBytes { SecRandomCopyBytes(kSecRandomDefault, 16, $0.baseAddress!) }
        nonce = r
        let k = P256.KeyAgreement.PrivateKey()
        eph = k
        key = nil
        sendCounter = 0
        recvCounter = 0
        clearHeld()
        state = .checking
        let hello: [String: Any] = ["type": "hello", "v": 1, "nonce": nonce.base64EncodedString(),
                                    "eph": k.publicKey.x963Representation.base64EncodedString(),
                                    "name": AnalysisModel.deviceLabel]
        guard let json = try? JSONSerialization.data(withJSONObject: hello) else { return }
        transmit(Data("J".utf8) + json)
    }

    /// 切れた。
    func endSession() {
        key = nil
        eph = nil
        clearHeld()
        ping?.invalidate(); ping = nil
        state = wanted ? .waiting : .off
    }

    private func clearHeld() {
        if held != nil { held = nil; onPending?(nil) }
    }

    /// 子クラスから: メッセージが1つ届いた。
    func receive(_ message: Data) {
        guard let first = message.first else { return }
        let body = message.dropFirst()
        if first == UInt8(ascii: "J") {
            guard key == nil, let obj = (try? JSONSerialization.jsonObject(with: body)) as? [String: Any],
                  obj["type"] as? String == "auth" else { return }
            auth(obj)
        } else if first == UInt8(ascii: "E") {
            guard let obj = open(Data(body)) else { return }
            if obj["ping"] != nil { return }
            onCommand?(obj)
        }
    }

    /// PCの名乗りを確かめる。
    private func auth(_ a: [String: Any]) {
        guard let eph, let der = (a["cert"] as? String).flatMap({ Data(base64Encoded: $0) }),
              let pcEph = (a["eph"] as? String).flatMap({ Data(base64Encoded: $0) }),
              let sig = (a["sig"] as? String).flatMap({ Data(base64Encoded: $0) }) else { return }
        let fp = SHA256.hash(data: der).map { String(format: "%02X", $0) }.joined()
        guard !rejected.contains(fp) else { return }
        // 署名: PCの証明書の鍵で、手順1・2のやりとりに署名してある(その場で作った署名なので、なりすましはできない)
        guard let cert = SecCertificateCreateWithData(nil, der as CFData), let pub = SecCertificateCopyKey(cert) else { return }
        let signed = SecureChannel.info + nonce + eph.publicKey.x963Representation + pcEph
        guard SecKeyVerifySignature(pub, .ecdsaSignatureMessageX962SHA256, signed as CFData, sig as CFData, nil) else { return }
        if TLSPin.isTrusted(fp) {
            finish(pcEph)
        } else {
            held = (pcEph, fp)
            onPending?(PendingPC(host: label, fingerprint: fp))
        }
    }

    /// 確認コードが一致した。
    func trust(_ fingerprint: String) {
        guard let h = held, h.fingerprint == fingerprint else { return }
        held = nil
        finish(h.pcEph)
    }

    /// 「やめる」を押した。
    func reject(_ fingerprint: String) {
        rejected.insert(fingerprint)
        if held?.fingerprint == fingerprint { held = nil }
    }

    private func finish(_ pcEph: Data) {
        guard let eph, let pc = try? P256.KeyAgreement.PublicKey(x963Representation: pcEph),
              let shared = try? eph.sharedSecretFromKeyAgreement(with: pc) else { return }
        key = shared.hkdfDerivedSymmetricKey(using: SHA256.self, salt: nonce, sharedInfo: SecureChannel.info, outputByteCount: 32)
        state = .linked
        // 心電計が無くてもつながりが切れていないことをPCに知らせる(PCは20秒届かないと切る)
        ping?.invalidate()
        ping = Timer.scheduledTimer(withTimeInterval: 5, repeats: true) { [weak self] _ in
            self?.send(text: "{\"ping\":true}")
        }
        send(text: "{\"ping\":true}")
    }

    // MARK: 暗号化

    private static func gcmNonce(_ direction: UInt8, _ n: UInt64) -> Data {
        var d = Data([direction, 0, 0, 0])
        withUnsafeBytes(of: n.bigEndian) { d.append(contentsOf: $0) }
        return d
    }

    func send(text: String) {
        guard let key, let z = try? (Data(text.utf8) as NSData).compressed(using: .zlib) else { return }
        let packed = z as Data
        sendCounter += 1
        guard let n = try? AES.GCM.Nonce(data: SecureChannel.gcmNonce(1, sendCounter)),
              let box = try? AES.GCM.seal(packed, using: key, nonce: n) else { return }
        var msg = Data("E".utf8)
        withUnsafeBytes(of: sendCounter.bigEndian) { msg.append(contentsOf: $0) }
        transmit(msg + box.ciphertext + box.tag)
    }

    private func open(_ m: Data) -> [String: Any]? {
        guard let key, m.count >= 8 + 16 else { return nil }
        let n = m.prefix(8).reduce(UInt64(0)) { $0 << 8 | UInt64($1) }
        guard n > recvCounter, let nonce = try? AES.GCM.Nonce(data: SecureChannel.gcmNonce(2, n)) else { return nil }
        let rest = m.dropFirst(8)
        guard let box = try? AES.GCM.SealedBox(nonce: nonce, ciphertext: rest.dropLast(16), tag: rest.suffix(16)),
              let plain = try? AES.GCM.open(box, using: key),
              let z = try? (plain as NSData).decompressed(using: .zlib),
              let obj = (try? JSONSerialization.jsonObject(with: z as Data)) as? [String: Any] else { return nil }
        recvCounter = n
        return obj
    }
}
