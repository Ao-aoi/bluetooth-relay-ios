import Foundation
import EcgCore

// 使い方: swift run ecgcheck <入力.ecg> <出力.csv> [R波の検出の設定]
// .ecg(16bit、250Hz)を0.2秒(50点)ずつ解析に流し、拍ごとの結果をCSVに書く。
// Python版(kokolog_test の realtime/export_beats.py)の出力と比べるためのプログラム。
// R波の検出の設定(iPhoneアプリの設定と同じもの。省くと既定値):
//   --min-rr <ミリ秒>      R波どうしの最短の間隔(既定 261)
//   --threshold <倍>       しきい値(既定 4)
//   --polarity up|down|both  R波の向き(既定 up)
//   --amp-gate <割合>      直近のR波のこの割合より小さい山を捨てる(既定 0 = 使わない)

let usage = "使い方: swift run ecgcheck <入力.ecg> <出力.csv> [--min-rr ミリ秒] [--threshold 倍] [--polarity up|down|both] [--amp-gate 割合]"
var args = [String]()
var detect = DetectSettings()
var it = CommandLine.arguments.makeIterator()
while let a = it.next() {
    func value() -> String {
        guard let v = it.next() else { print(usage); exit(1) }
        return v
    }
    switch a {
    case "--min-rr": detect.minRRSec = (Double(value()) ?? 261) / 1000
    case "--threshold": detect.threshold = Double(value()) ?? 4
    case "--polarity":
        switch value() {
        case "down": detect.polarity = .down
        case "both": detect.polarity = .both
        default: detect.polarity = .up
        }
    case "--amp-gate": detect.ampGate = Double(value()) ?? 0
    default: args.append(a)
    }
}
detect = detect.clamped()
guard args.count >= 3 else {
    print(usage)
    exit(1)
}
guard let data = FileManager.default.contents(atPath: args[1]) else {
    print("読めません:", args[1])
    exit(1)
}
let bytes = [UInt8](data)
let total = bytes.count / 2
let ecg = RealtimeECG(detect: detect)
let start = Date()
var pos = 0
while pos + 50 <= total {
    var chunk = [Int]()
    chunk.reserveCapacity(50)
    for i in pos..<(pos + 50) { chunk.append(Int(bytes[2 * i]) | (Int(bytes[2 * i + 1]) << 8)) }
    ecg.push(chunk)
    pos += 50
}
let sec = Date().timeIntervalSince(start)

func fmt(_ v: Double?) -> String { v == nil ? "" : String(v!) }
var lines = ["time_s,sample_index,RRI_ms,HR_bpm,RiR,sumrir_per_span,La"]
for b in ecg.beats {
    lines.append("\(b.timeS),\(b.sampleIndex),\(b.rriMs),\(b.hrBpm),\(fmt(b.rir)),\(fmt(b.sumrirPerSpan)),\(fmt(b.La))")
}
do {
    try (lines.joined(separator: "\n") + "\n").write(toFile: args[2], atomically: true, encoding: .utf8)
} catch {
    print("書けません:", args[2])
    exit(1)
}
print("記録の長さ: \(Double(pos) / 250.0) 秒、拍の数: \(ecg.beats.count)、計算時間: \(sec) 秒")
if !detect.isDefault {
    print("R波の検出: 最短 \(Int(detect.minRRSec * 1000)) ms、しきい値 \(detect.threshold)、向き \(detect.polarity)、小さい波を除く \(detect.ampGate)(除いた山 \(ecg.droppedSmall))")
}
