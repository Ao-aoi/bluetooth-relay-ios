import Foundation

/// R波の検出の設定。T波やU波をR波と取り違えるときに、見ながら変えられる。
/// 既定値は、設定が無かったころの検出と同じ結果になる値。
public struct DetectSettings: Equatable, Codable {
    /// R波の向き。電極の付け方でR波が下向きになることがある。
    public enum Polarity: Int, Codable, CaseIterable {
        case up = 0      // 上向きの山だけを探す(既定)
        case down = 1    // 下向きの谷を探す
        case both = 2    // 上下どちらでも、振れの大きい方
    }
    /// R波どうしの最短の間隔[秒]。これより近い山は数えない。既定は心拍数230bpm相当(約0.26秒)。
    /// T波はR波の0.25〜0.4秒後に来るので、0.35〜0.4秒に上げるとT波を拾いにくくなる(そのぶん数えられる最大の心拍数が下がる)。
    public var minRRSec: Double
    /// しきい値。前処理後の波形のばらつき(中央絶対偏差)の何倍突き出た山をR波の候補にするか。既定4。
    public var threshold: Double
    public var polarity: Polarity
    /// 直近のR波の振幅(中央値)に対して、これより小さい山は捨てる割合。0なら使わない(既定)。
    /// 0.5 にすると、R波の半分に届かないT波・U波を除ける。
    public var ampGate: Double

    public static let defaultMinRRSec = 60.0 / RiRConst.maxHR

    public init(minRRSec: Double = DetectSettings.defaultMinRRSec, threshold: Double = 4.0,
                polarity: Polarity = .up, ampGate: Double = 0) {
        self.minRRSec = minRRSec
        self.threshold = threshold
        self.polarity = polarity
        self.ampGate = ampGate
    }

    /// 変えられる範囲に収める(PCから届いた値にも使う)。
    public func clamped() -> DetectSettings {
        DetectSettings(minRRSec: min(max(minRRSec, 0.2), 0.6), threshold: min(max(threshold, 1.5), 15),
                       polarity: polarity, ampGate: min(max(ampGate, 0), 0.9))
    }

    public var isDefault: Bool { self == DetectSettings() }

    /// よく使う変え方。押すとその項目だけを変える(ほかの項目はそのまま)。
    public static let presets: [(name: String, apply: (inout DetectSettings) -> Void)] = [
        ("T波よけ(間隔 380ms)", { $0.minRRSec = 0.38 }),
        ("T波よけ(小さい波 50%)", { $0.ampGate = 0.5 }),
        ("R波が下向き", { $0.polarity = .down }),
    ]
    /// この間隔で数えられる最大の心拍数[bpm]
    public var maxHR: Double { 60.0 / minRRSec }
}

/// 250Hzの心電図(記録値)を少しずつ受け取り、R波検出 → RRIの補正 → RiR まで計算する。
/// Python版 realtime/pipeline.py の RealtimeECG と同じ手順。
public final class RealtimeECG {
    public let fs: Int
    let win: Int                 // 波形を保持する長さ(10秒)
    let lookahead: Int           // R波の確定を遅らせる長さ(0.6秒)
    /// R波の検出の設定。途中で変えると、その後に確定するR波から効く。
    public var detectSettings: DetectSettings
    var minDistance: Int { Int(Double(fs) * detectSettings.minRRSec) }   // ピーク同士の最小間隔
    let tailBeats: Int
    var m = [Double]()           // 直近 win の5点移動平均後の波形
    var maHist = [Double](repeating: 0, count: 4)
    public private(set) var n = 0            // これまでに受け取ったサンプル数
    public private(set) var f = [Double]()   // 直近 win のフィルタ後の波形
    public private(set) var adc = [Double]()   // 直近 win の記録値
    var fOff = 0                 // f[0] の通し番号
    var lastConf = -1_000_000_000
    var cand = [Int]()           // ①の後に残ったピーク
    var amp = [Int: Double]()    // ピークの通し番号 → 振幅
    public private(set) var kept = [Int]()   // ②の後に残ったピーク
    var committedSample = -1
    public let rir: RealtimeRiR
    public private(set) var beats = [BeatResult]()
    public private(set) var droppedClip = 0
    public private(set) var droppedSmall = 0     // 小さすぎて捨てた山(ampGate)
    var lastGated = -1_000_000_000
    var gatedPeaks = [Int]()     // 「小さい波を除く」で捨てた山の通し番号(直近の分)
    public private(set) var gaps = 0
    public private(set) var lostSamples = 0

    public init(fs: Int = 250, hr0: Double = 60.0, validSpan: Double = 120.0, intSpan: Double = 180.0,
                sumrirSpan: Double = 120.0, winSec: Double = 10.0, lookaheadSec: Double = 0.6,
                tailBeats: Int = 300, detect: DetectSettings = DetectSettings()) {
        self.fs = fs
        self.win = Int(winSec * Double(fs))
        self.lookahead = Int(lookaheadSec * Double(fs))
        self.detectSettings = detect
        self.tailBeats = tailBeats
        self.rir = RealtimeRiR(hr0: hr0, validSpan: validSpan, intSpan: intSpan, sumrirSpan: sumrirSpan)
    }

    /// 受け取ったサンプル(uint16。下位14bitが心電図)を足して、解析を進める。
    public func push(_ raw: [Int]) {
        if raw.isEmpty { return }
        let a = raw.map { Double($0 & 0x3FFF) }
        if n == 0 {
            maHist = [Double](repeating: a[0] - 8192, count: 4)
        }
        let x = a.map { $0 - 8192.0 }
        let ext = maHist + x
        // 5点移動平均(過去4点+現在)。250Hzでは50Hzの成分が消える
        var ma = [Double](repeating: 0, count: x.count)
        for i in 0..<x.count {
            ma[i] = (ext[i] + ext[i + 1] + ext[i + 2] + ext[i + 3] + ext[i + 4]) / 5
        }
        maHist = Array(ext[(ext.count - 4)...])
        m.append(contentsOf: ma)
        if m.count > win { m.removeFirst(m.count - win) }
        adc.append(contentsOf: a)
        if adc.count > win { adc.removeFirst(adc.count - win) }
        f = m.count > 60 ? BandPass.filtfilt(m) : m
        n += ma.count
        fOff = n - f.count
        detect()
    }

    /// 受信の欠落。0.5秒以内は直前の値で埋める。それより長いときは波形とピークを捨てて検出をやり直す。
    public func gap(_ missing: Int) {
        if missing <= 0 { return }
        gaps += 1
        if missing <= Int(0.5 * Double(fs)) {
            let last = adc.last ?? 8192.0
            push([Int](repeating: Int(last), count: missing))
            return
        }
        n += missing
        m = []; f = []; adc = []
        fOff = n
        maHist = [Double](repeating: maHist[3], count: 4)
        lastConf = -1_000_000_000
        lastGated = -1_000_000_000
        gatedPeaks = []
        cand = []; kept = []; amp = [:]
        lostSamples += missing
    }

    /// R波の検出。確定するのは、末尾 lookahead より古いピークだけ。
    func detect() {
        if f.count < fs * 3 { return }
        let med = median(f)
        var mad = median(f.map { abs($0 - med) })
        if mad == 0 { mad = 1.0 }
        let ds = detectSettings
        let sig = detectionSignal(ds.polarity, med)
        let dist = minDistance
        let pk = findPeaks(sig, distance: dist, prominence: mad * ds.threshold)
        let mask = BeatCleaning.clipDropoutMask(adc, margin: Int((0.15 * Double(fs)).rounded(.toNearestOrEven)))
        var new = false
        for p in pk {
            let g = p + fOff
            if g > n - 1 - lookahead { continue }
            if g - lastConf < dist { continue }
            if ds.ampGate > 0 {
                // 直近のR波より小さすぎる山(T波・U波など)は、R波として数えない。
                // 基準は直近8個の山のうち大きい方の半分の中央値(途中で設定を入れても、混じったT波に引きずられない)
                let ref = cand.suffix(8).compactMap { amp[$0] }.sorted()
                if ref.count >= 4 && abs(f[p]) < ds.ampGate * median(Array(ref[(ref.count / 2)...])) {
                    if g > lastGated {
                        lastGated = g
                        droppedSmall += 1
                        gatedPeaks.append(g)
                        if gatedPeaks.count > 64 { gatedPeaks.removeFirst(gatedPeaks.count - 64) }
                    }
                    continue
                }
            }
            lastConf = g
            if mask[p] {
                droppedClip += 1
                continue
            }
            cand.append(g)
            amp[g] = abs(f[p])
            new = true
        }
        if new { afterNewPeak() }
    }

    /// R波を探す波形。向きの設定に合わせて、前処理後の波形を裏返したり、振れの大きさにしたりする。
    func detectionSignal(_ p: DetectSettings.Polarity, _ med: Double) -> [Double] {
        switch p {
        case .up: return f
        case .down: return f.map { -$0 }
        case .both: return f.map { abs($0 - med) }
        }
    }

    /// 通し番号 since 以降で、R波として数えなかった山とその理由。確定した範囲(末尾 lookahead より前)だけ。
    /// 表示のための診断で、検出の結果は変えない。
    public func rejectedPeaks(since: Int) -> [(sample: Int, reason: RejectReason)] {
        if f.count < fs * 3 { return [] }
        let ds = detectSettings
        let med = median(f)
        var mad = median(f.map { abs($0 - med) })
        if mad == 0 { mad = 1.0 }
        let sig = detectionSignal(ds.polarity, med)
        let lo = max(since, fOff), hi = n - 1 - lookahead
        if lo > hi { return [] }
        let d = max(1, fs / 5)
        let strong = findPeaks(sig, distance: d, prominence: mad * ds.threshold).map { $0 + fOff }
        let weak = findPeaks(sig, distance: d, prominence: mad * ds.threshold * 0.5)
        let near = { (list: [Int], g: Int) in list.contains { abs($0 - g) <= 3 } }
        let accepted = kept.filter { $0 >= lo - 5 }
        let ref = accepted.suffix(8).compactMap { amp[$0] }
        let big = ref.isEmpty ? 0 : 0.5 * median(ref)
        var out = [(sample: Int, reason: RejectReason)]()
        for p in weak {
            let g = p + fOff
            if g < lo || g > hi || near(accepted, g) { continue }
            if near(gatedPeaks, g) {
                out.append((g, .small))
            } else if near(strong, g) {
                out.append((g, .interval))
            } else if abs(f[p]) >= big && big > 0 {
                out.append((g, .threshold))
            }
        }
        return out
    }

    /// ②短い偽ピークの除去 → RRI → ③補正 → RiR
    func afterNewPeak() {
        let n0 = cand.count
        if n0 < 6 {
            kept = cand
        } else {
            kept = BeatCleaning.sanitizeCausal(cand, amp: amp, fs: fs, maxRemoved: max(1, Int(Double(n0) * 0.12)),
                                               minRRSec: detectSettings.minRRSec)
        }
        let k = kept
        if k.count < 2 { return }
        let lo = max(0, k.count - tailBeats - 1)
        let kt = k[lo...].map { Double($0) }
        var s = [Double]()
        var r0 = [Double]()
        for i in 1..<kt.count {
            s.append(kt[i])
            r0.append((kt[i] - kt[i - 1]) / Double(fs) * 1000.0)
        }
        let r = BeatCleaning.repairCausal(rri: r0, sampleIndex: s)
        let cnt = r.count
        var limit = cnt - 1          // 最後の1拍は②で取り消されることがあるので保留
        if cnt > 0 && r[cnt - 1].isNaN {   // 補間待ちの異常拍の連続は、次の正常拍まで保留
            var ps = cnt - 1
            while ps > 0 && r[ps - 1].isNaN { ps -= 1 }
            limit = min(limit, ps)
        }
        if limit <= 0 { return }
        for i in 0..<limit {
            if Int(s[i]) <= committedSample { continue }
            committedSample = Int(s[i])
            if r[i].isNaN { continue }
            if var out = rir.beat(rtime: s[i] / Double(fs), rri: r[i]) {
                out.sampleIndex = Int(s[i])
                beats.append(out)
            }
        }
    }
}

/// R波として数えなかった山の理由(心電図に印を付けて、設定を変えたときに本物のR波を落としていないか見るため)。
public enum RejectReason: String {
    case interval    // 直前のR波に近すぎる(最短間隔、または間隔の短すぎる偽ピークの除去)
    case small       // 「小さい波を除く」で捨てた
    case threshold   // しきい値に届かなかった(R波と同じくらいの大きさの山だけを挙げる)
}

/// 信号品質(電極の接触の目安)。
public struct SignalQuality {
    public var mains: Double     // 50Hz混入の振幅[カウント](直近4秒)
    public var noise: Double     // 5〜25Hz帯の雑音
    public var qrs: Double?      // 直近のR波の振幅の中央値
    public var rail: Double      // 記録値が上下限に張り付いた割合
    public var level: Int        // 0=良好 / 1=注意 / 2=不良
}

extension RealtimeECG {
    /// 直近の信号品質。データが足りないうちは nil。
    /// 判定: 50Hz混入の振幅が 20 未満=良好、200 未満=注意、それ以上=不良(Python版と同じ基準)。
    public func quality() -> SignalQuality? {
        if adc.count < 1000 || f.count < 500 { return nil }
        let a = Array(adc[(adc.count - 1000)...])
        let mean = a.reduce(0, +) / 1000
        // 50Hz成分の大きさ(250Hz・1000点では200番目の周波数成分)。窓関数はハン窓
        var re = 0.0, im = 0.0, hsum = 0.0
        for i in 0..<1000 {
            let h = 0.5 - 0.5 * cos(2 * Double.pi * Double(i) / 999)
            let v = (a[i] - mean) * h
            let ang = 2 * Double.pi * 200 * Double(i) / 1000
            re += v * cos(ang)
            im -= v * sin(ang)
            hsum += h
        }
        let mains = 2 * (re * re + im * im).squareRoot() / hsum
        let ft = Array(f[(f.count - 1000)...])
        let fm = median(ft)
        let noise = median(ft.map { abs($0 - fm) })
        let recent = kept.suffix(10).compactMap { amp[$0] }
        let qrs: Double? = recent.isEmpty ? nil : median(recent)
        let rail = Double(a.filter { $0 <= 1 || $0 >= 16382 }.count) / 1000
        let level = mains < 20 ? 0 : (mains < 200 ? 1 : 2)
        return SignalQuality(mains: mains, noise: noise, qrs: qrs, rail: rail, level: level)
    }
}

/// パケット単位の入口。本体時刻から欠落を見つけて RealtimeECG に伝え、状態(安静/軽い動き/運動)も更新する
/// (Python版 realtime/session.py の _on_ecg と同じ手順)。
public final class EcgSession {
    public let ecg: RealtimeECG
    public let activity = ActivityEstimator()
    var lastDevTime: Double? = nil
    public private(set) var packets = 0
    public private(set) var lost = 0

    public init(ecg: RealtimeECG = RealtimeECG()) { self.ecg = ecg }

    public func onPacket(_ p: EcgPacket) {
        if let last = lastDevTime {
            var gap = p.seconds - last
            if gap < -43200 { gap += 86400.0 }     // 日付をまたいだとき
            if gap <= 0.01 { return }              // 重複
            let miss = Int((gap / 0.2).rounded(.toNearestOrEven)) - 1
            if miss > 0 {
                lost += miss
                ecg.gap(50 * miss)
            }
        }
        lastDevTime = p.seconds
        ecg.push(p.samples)
        packets += 1
        activity.update(time: p.seconds, beats: ecg.beats, nowS: Double(ecg.n) / Double(ecg.fs),
                        signalBad: ecg.quality()?.level == 2)
    }

    public func onGyro(_ p: GyroPacket) {
        activity.addGyro(time: p.seconds, values: p.values)
    }
}
