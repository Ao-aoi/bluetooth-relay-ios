import SwiftUI

/// 解析タブ: 心拍数とRiRのグラフ、散布図、信号品質と状態。
struct AnalysisTab: View {
    @ObservedObject var model: AnalysisModel
    @ObservedObject var ble: BLEManager
    @AppStorage("rangeMinutes") private var rangeMinutes = 10.0   // グラフの時間範囲[分]
    @AppStorage("rangeAll") private var rangeAll = false          // 測定の全体を表示する
    @AppStorage("useSwiftCharts") private var useSwiftCharts = false
    @State private var hr0Text = ""
    @State private var askRestart = false

    /// グラフの横軸の範囲[秒]。
    private var xRange: ClosedRange<Double> {
        if rangeAll { return 0...max(model.elapsed, 60) }
        let span = max(rangeMinutes, 0.5) * 60
        let lo = max(0, model.elapsed - span)
        return lo...(lo + span)
    }

    /// 心拍数グラフの縦軸。表示中の拍に合わせて10bpm単位で広げる。
    private var hrRange: ClosedRange<Double> {
        let r = xRange
        var lo = 50.0, hi = 120.0
        for p in model.points.reversed() {
            if p.t < r.lowerBound { break }
            lo = min(lo, (p.hr / 10).rounded(.down) * 10)
            hi = max(hi, (p.hr / 10).rounded(.up) * 10)
        }
        return max(lo, 30)...min(hi, 230)
    }

    private var hrText: String {
        model.heartRate.map { String(format: "%.0f bpm", $0) } ?? "--"
    }

    private var rirText: String {
        if let r = model.rir { return String(format: "%.3f", r) }
        if model.heartRate == nil { return "--" }
        let span = model.settings.validSpan
        return String(format: "準備中(%.0f / %.0f 秒)", min(model.validSec, span), span)
    }

    private var qualityLabel: (String, Color) {
        guard let q = model.quality else { return ("--", .secondary) }
        return [("良好", Color.green), ("注意", Color.orange), ("不良", Color.red)][q.level]
    }

    private var stateColor: Color {
        switch model.state {
        case .rest: return .green
        case .light: return .orange
        case .exercise: return .red
        case .unknown: return .secondary
        }
    }

    private func header(_ title: String, _ value: String, _ color: Color) -> some View {
        HStack(alignment: .firstTextBaseline) {
            Text(title).font(.subheadline).foregroundColor(.secondary)
            Spacer()
            Text(value).font(.title3.monospacedDigit().bold()).foregroundColor(color)
        }
    }

    private func value(_ title: String, _ v: String) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            Text(title).font(.caption).foregroundColor(.secondary)
            Text(v).font(.title3.monospacedDigit())
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }

    /// 項目ごとの囲み。背景色と角丸で区切り、内側に余白をとる。
    private func card<C: View>(@ViewBuilder _ content: () -> C) -> some View {
        VStack(alignment: .leading, spacing: 8) { content() }
            .padding(12)
            .frame(maxWidth: .infinity, alignment: .leading)
            .background(Color(.secondarySystemBackground))
            .cornerRadius(12)
    }

    /// 折れ線グラフ。設定に応じて Canvas 版か Swift Charts 版で描く。
    @ViewBuilder
    private func line(_ value: @escaping (BeatPoint) -> Double?, _ yRange: ClosedRange<Double>,
                      _ yStep: Double, _ color: Color) -> some View {
        if useSwiftCharts, #available(iOS 16, *) {
            LineChartSC(points: model.points, value: value, xRange: xRange, yRange: yRange, color: color)
                .frame(height: 170)
        } else {
            LineChart(points: model.points, value: value, xRange: xRange, yRange: yRange, yStep: yStep, color: color)
                .frame(height: 170)
        }
    }

    private func submitHr0() {
        guard let v = Double(hr0Text), v >= 30, v <= 120 else {
            hr0Text = String(format: "%.0f", model.settings.hr0)
            return
        }
        if v != model.settings.hr0 { askRestart = true }
    }

    var body: some View {
        ScrollView {
            VStack(spacing: 14) {
                DevicePicker(ble: ble)
                if let p = model.loading {
                    ProgressView("前の記録を読み込み中", value: p).font(.caption)
                } else if !model.resumedNote.isEmpty {
                    Text(model.resumedNote).font(.caption).foregroundColor(.secondary)
                        .frame(maxWidth: .infinity, alignment: .leading)
                }
                card {
                    HStack {
                        Text("信号品質 ").foregroundColor(.secondary) + Text(qualityLabel.0).foregroundColor(qualityLabel.1).bold()
                        Spacer()
                        Text(model.state.rawValue).foregroundColor(stateColor).bold()
                    }
                    .font(.subheadline)
                }
                card {
                    header("心拍数", hrText, .red)
                    line({ $0.hr }, hrRange, 20, .red)
                }
                card {
                    header("RiR", rirText, .blue)
                    line({ $0.rir }, 0...1, 0.2, .blue)
                    Text("横軸: 時間 [分]").font(.caption2).foregroundColor(.secondary)
                        .frame(maxWidth: .infinity, alignment: .trailing)
                }
                card {
                    Text("ΔHR と ΣRiR").font(.subheadline).foregroundColor(.secondary)
                    Group {
                        if useSwiftCharts, #available(iOS 16, *) {
                            ScatterChartSC(points: model.points, xMax: 140)
                        } else {
                            ScatterChart(points: model.points, xMax: 140,
                                         yLabel: String(format: "ΣRiR/%.0f", model.settings.sumrirSpan))
                        }
                    }
                    .frame(height: 220)
                    Divider()
                    HStack(alignment: .top, spacing: 16) {
                        value("ΔHR", model.points.last.map { String(format: "%.0f", $0.dHR) } ?? "--")
                        value(String(format: "ΣRiR/%.0f", model.settings.sumrirSpan),
                              model.points.last?.sumrirPerSpan.map { String(format: "%.3f", $0) } ?? "--")
                        VStack(alignment: .leading, spacing: 4) {
                            Text("安静時心拍").font(.caption).foregroundColor(.secondary)
                            TextField("60", text: $hr0Text)
                                .keyboardType(.numbersAndPunctuation)
                                .submitLabel(.done)
                                .textFieldStyle(.roundedBorder)
                                .frame(maxWidth: 80)
                                .onSubmit { submitHr0() }
                        }
                    }
                }
            }
            .padding(16)
        }
        .dismissKeyboardOnScroll()
        .onReceive(model.$settings) { hr0Text = String(format: "%.0f", $0.hr0) }
        .alert("安静時心拍を変えて、今の記録を最初から解析し直します", isPresented: $askRestart) {
            Button("変更する") {
                var s = model.settings
                s.hr0 = Double(hr0Text) ?? s.hr0
                ble.allModels.forEach { $0.reanalyze(with: s) }
            }
            Button("やめる", role: .cancel) { hr0Text = String(format: "%.0f", model.settings.hr0) }
        }
    }
}
