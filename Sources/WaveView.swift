import SwiftUI

/// 心電図の波形を1本描き、検出したR波の位置に▼を付ける。縦軸は表示中の最小値〜最大値に合わせる。
struct WaveCanvas: View {
    let s: [Double]
    let peaks: [Int]       // 右端からの位置を合わせるため、s の末尾が最新
    let offset: Int        // peaks の位置から s の位置へのずれ
    let length: Int
    let color: Color
    var rejected: [(Int, RejectReason)] = []   // R波と数えなかった山。山の上に理由ごとの印を付ける

    var body: some View {
        Canvas { ctx, size in
            guard s.count > 1, let lo = s.min(), let hi = s.max() else { return }
            let range = max(hi - lo, 1)
            let shift = length - s.count          // 点が少ないうちは右に寄せる
            let top = 8.0
            let h = Double(size.height) - top - 2
            func point(_ i: Int) -> CGPoint {
                CGPoint(x: Double(size.width) * Double(i + shift) / Double(length - 1),
                        y: top + h * (1 - (s[i] - lo) / range))
            }
            var path = Path()
            path.move(to: point(0))
            for i in 1..<s.count { path.addLine(to: point(i)) }
            ctx.stroke(path, with: .color(color), lineWidth: 1)
            var marks = Path()
            for p0 in peaks {
                let p = p0 - offset
                guard p >= 0, p < s.count else { continue }
                let c = point(p)
                marks.move(to: CGPoint(x: c.x - 4, y: 0))
                marks.addLine(to: CGPoint(x: c.x + 4, y: 0))
                marks.addLine(to: CGPoint(x: c.x, y: 7))
                marks.closeSubpath()
            }
            ctx.fill(marks, with: .color(.blue))
            // 数えなかった山: 間隔=橙の×、小さい波=灰の○、しきい値=紫の△
            for (p0, why) in rejected {
                let p = p0 - offset
                guard p >= 0, p < s.count else { continue }
                let c = point(p)
                let y = max(top + 4, c.y - 8)
                var m = Path()
                switch why {
                case .interval:
                    m.move(to: CGPoint(x: c.x - 4, y: y - 4)); m.addLine(to: CGPoint(x: c.x + 4, y: y + 4))
                    m.move(to: CGPoint(x: c.x + 4, y: y - 4)); m.addLine(to: CGPoint(x: c.x - 4, y: y + 4))
                    ctx.stroke(m, with: .color(.orange), lineWidth: 2)
                case .small:
                    m.addEllipse(in: CGRect(x: c.x - 4, y: y - 4, width: 8, height: 8))
                    ctx.stroke(m, with: .color(.gray), lineWidth: 1.5)
                case .threshold:
                    m.move(to: CGPoint(x: c.x, y: y - 5)); m.addLine(to: CGPoint(x: c.x + 5, y: y + 4))
                    m.addLine(to: CGPoint(x: c.x - 5, y: y + 4)); m.closeSubpath()
                    ctx.stroke(m, with: .color(.purple), lineWidth: 1.5)
                }
            }
        }
        .background(Color(.secondarySystemBackground))
    }
}

/// 生波形と、その下に前処理後の波形を並べる。
struct WaveView: View {
    @ObservedObject var store: WaveStore
    let length: Int

    var body: some View {
        let w = store.wave
        VStack(alignment: .leading, spacing: 4) {
            Text("生波形").font(.caption).foregroundColor(.secondary)
            WaveCanvas(s: w.samples, peaks: w.peaks, offset: 0, length: length, color: .red, rejected: w.rejected)
                .frame(height: 120)
            Text("前処理後").font(.caption).foregroundColor(.secondary)
            WaveCanvas(s: w.filtered, peaks: w.peaks, offset: w.samples.count - w.filtered.count,
                       length: length, color: .primary, rejected: w.rejected)
                .frame(height: 120)
            if !w.rejected.isEmpty || !w.peaks.isEmpty {
                Text("▼ R波  × 間隔で除外  ○ 小さい波で除外  △ しきい値に届かず")
                    .font(.caption2).foregroundColor(.secondary)
            }
        }
    }
}
