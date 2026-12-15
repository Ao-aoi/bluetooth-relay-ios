import XCTest
@testable import EcgCore

/// R波の検出の設定(DetectSettings)を確かめる。
/// 既定値では今までと同じ結果になること、向き・最短間隔・小さい波を除く設定が効くこと。
final class DetectSettingsTests: XCTestCase {
    /// 作り物の心電図(250Hz、5分)。R波は0.8秒前後の間隔で、R波の0.3秒後に鋭いT波を付ける。
    /// 返り値: 記録値と、R波の位置(サンプル番号)
    func make(tAmp: Double = 700, flip: Bool = false, secs: Int = 300) -> ([Int], [Int]) {
        let fs = 250.0
        let n = secs * 250
        var y = [Double](repeating: 0, count: n)
        var rpos = [Int]()
        var t = 1.0
        while t < Double(secs) - 1 {
            rpos.append(Int((t * fs).rounded()))
            for (c, a, s) in [(t, 1200.0, 0.012), (t + 0.035, -300.0, 0.01), (t + 0.3, tAmp, 0.03)] {
                let k0 = Int((c - 5 * s) * fs), k1 = Int((c + 5 * s) * fs) + 1
                for k in max(0, k0)..<min(n, k1) {
                    let d = (Double(k) / fs - c) / s
                    y[k] += a * exp(-0.5 * d * d)
                }
            }
            t += 0.8 + 0.05 * sin(2 * Double.pi * t / 20)
        }
        for k in 0..<n {
            let tt = Double(k) / fs
            y[k] += 100 * sin(2 * Double.pi * 0.2 * tt) + 15 * sin(2 * Double.pi * 37.3 * tt)
            if flip { y[k] = -y[k] }
        }
        return (y.map { min(16383, max(0, Int(($0 + 8192).rounded()))) }, rpos)
    }

    func run(_ x: [Int], _ d: DetectSettings, switchAt: Int? = nil) -> RealtimeECG {
        let ecg = RealtimeECG(detect: switchAt == nil ? d : DetectSettings())
        var pos = 0
        while pos + 50 <= x.count {
            if let s = switchAt, pos == s { ecg.detectSettings = d }
            ecg.push(Array(x[pos..<(pos + 50)]))
            pos += 50
        }
        return ecg
    }

    /// a のうち、b の近く(±3サンプル)にあるものの割合
    func overlap(_ a: [Int], _ b: [Int]) -> Double {
        let set = Set(b)
        let hit = a.filter { p in (-3...3).contains { set.contains(p + $0) } }.count
        return Double(hit) / Double(max(a.count, 1))
    }

    func testDefaultIsUnchanged() {
        let url = URL(fileURLWithPath: #filePath).deletingLastPathComponent()
            .appendingPathComponent("Fixtures").appendingPathComponent("synthetic.ecg")
        let b = [UInt8](FileManager.default.contents(atPath: url.path)!)
        let x = (0..<(b.count / 2)).map { Int(b[2 * $0]) | (Int(b[2 * $0 + 1]) << 8) }
        let a = run(x, DetectSettings())
        let old = RealtimeECG()
        var pos = 0
        while pos + 50 <= x.count { old.push(Array(x[pos..<(pos + 50)])); pos += 50 }
        XCTAssertEqual(a.beats.map { $0.sampleIndex }, old.beats.map { $0.sampleIndex })
        XCTAssertEqual(a.kept, old.kept)
        XCTAssertTrue(DetectSettings().isDefault)
        XCTAssertEqual(Int(250 * DetectSettings().minRRSec), 65)
    }

    /// 既定ではT波もR波と数えてしまう。「小さい波を除く」か「R波の最短間隔」を上げると、R波だけが残る。
    func testTWaveRejection() {
        let (x, r) = make()
        let plain = run(x, DetectSettings())
        let gated = run(x, DetectSettings(ampGate: 0.6))
        let longer = run(x, DetectSettings(minRRSec: 0.4))
        print("T波入り: R波=\(r.count) 既定=\(plain.kept.count) 小さい波を除く=\(gated.kept.count)(除いた山 \(gated.droppedSmall)) 最短0.4秒=\(longer.kept.count)")
        XCTAssertGreaterThan(plain.kept.count, r.count * 3 / 2, "既定ではT波をR波と数える")
        XCTAssertLessThanOrEqual(abs(gated.kept.count - r.count), 4)
        XCTAssertGreaterThan(gated.droppedSmall, r.count / 2)
        XCTAssertGreaterThan(overlap(gated.kept, r), 0.98)
        XCTAssertLessThanOrEqual(abs(longer.kept.count - r.count), 4)
        XCTAssertGreaterThan(overlap(longer.kept, r), 0.98)
    }

    /// 測っている途中で「小さい波を除く」を入れても、その後はR波だけになる。
    func testSwitchWhileRunning() {
        let (x, r) = make()
        let ecg = run(x, DetectSettings(ampGate: 0.6), switchAt: 15000)
        let after = ecg.kept.filter { $0 > 15300 }
        let want = r.filter { $0 > 15300 && $0 <= (ecg.kept.last ?? 0) }
        XCTAssertLessThanOrEqual(abs(after.count - want.count), 2)
        XCTAssertGreaterThan(overlap(after, want), 0.98)
    }

    /// 電極の向きでR波が下向きになった心電図では、「上向き」だとR波を拾えず、「下向き」なら拾える。
    func testPolarity() {
        let (x, r) = make(tAmp: 0, flip: true)
        let up = run(x, DetectSettings())
        let down = run(x, DetectSettings(polarity: .down))
        let both = run(x, DetectSettings(polarity: .both))
        print("下向きのR波: R波=\(r.count) 上向き=\(up.kept.count) 下向き=\(down.kept.count) 上下両方=\(both.kept.count)")
        XCTAssertLessThan(overlap(up.kept, r), 0.5)
        XCTAssertGreaterThan(overlap(down.kept, r), 0.98)
        XCTAssertLessThanOrEqual(abs(down.kept.count - r.count), 2)
        XCTAssertGreaterThan(overlap(both.kept, r), 0.98)
    }

    /// 数えなかった山には理由が付く。T波(R波の0.3秒後)が「間隔」「小さい波」で除かれたと分かる。
    func testRejectedPeaks() {
        let (x, r) = make()
        let tw = r.map { $0 + 75 }
        let longer = run(x, DetectSettings(minRRSec: 0.4))
        let rejL = longer.rejectedPeaks(since: longer.n - 2500)
        let gated = run(x, DetectSettings(ampGate: 0.6))
        let rejG = gated.rejectedPeaks(since: gated.n - 2500)
        let plain = run(x, DetectSettings())
        let rejP = plain.rejectedPeaks(since: plain.n - 2500)
        print("数えなかった山: 最短0.4秒=\(rejL.map { $0.reason.rawValue }) 小さい波=\(rejG.map { $0.reason.rawValue }) 既定=\(rejP.count)")
        XCTAssertGreaterThanOrEqual(rejL.count, 8)
        XCTAssertTrue(rejL.allSatisfy { $0.reason == .interval })
        XCTAssertGreaterThan(overlap(rejL.map { $0.sample }, tw), 0.9)
        XCTAssertGreaterThanOrEqual(rejG.count, 8)
        XCTAssertTrue(rejG.allSatisfy { $0.reason == .small })
        XCTAssertGreaterThan(overlap(rejG.map { $0.sample }, tw), 0.9)
        XCTAssertEqual(rejP.count, 0, "既定ではT波もR波と数えるので、数えなかった山は無い")
    }

    func testPresets() {
        var d = DetectSettings()
        for (_, apply) in DetectSettings.presets { apply(&d) }
        XCTAssertEqual(d.minRRSec, 0.38)
        XCTAssertEqual(d.ampGate, 0.5)
        XCTAssertEqual(d.polarity, .down)
    }

    func testClamp() {
        let c = DetectSettings(minRRSec: 5, threshold: 0, polarity: .both, ampGate: 2).clamped()
        XCTAssertEqual(c.minRRSec, 0.6)
        XCTAssertEqual(c.threshold, 1.5)
        XCTAssertEqual(c.ampGate, 0.9)
        XCTAssertEqual(c.polarity, .both)
    }
}
