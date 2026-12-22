import SwiftUI

/// 接続タブ: 心電計(複数台)との接続と、PCへの送信。
struct ConnectionTab: View {
    @ObservedObject var relay: RelayClient
    @ObservedObject var ble: BLEManager
    @ObservedObject var mirror: MirrorClient
    @ObservedObject var finder: PCFinder
    @State private var manual = false
    @State private var host: String = UserDefaults.standard.string(forKey: "host") ?? ""

    var body: some View {
        Form {
            Section("心電計(\(ble.devices.count)台)") {
                if !ble.bluetoothOn { Text("Bluetoothをオンにしてください").foregroundColor(.red) }
                Button(ble.scanning ? "探すのを止める" : "心電計を探す") {
                    ble.scanning ? ble.stopScan() : ble.startScan()
                }
                .disabled(!ble.bluetoothOn)
                ForEach(ble.found) { f in
                    Button { ble.connect(f.id) } label: { Row(f.name, value: "つなぐ  \(f.rssi) dBm") }
                }
                if ble.found.count > 1 {
                    Button("見つけた\(ble.found.count)台に全部つなぐ") { ble.connectAllFound() }
                }
                ForEach(ble.devices) { d in DeviceRow(device: d, selected: d.id == ble.selected?.id) { ble.selectedID = d.id } }
                if ble.devices.count > 1 {
                    Button("全部切断", role: .destructive) { ble.disconnectAll() }
                }
            }
            if let d = ble.selected {
                DeviceSection(device: d, model: d.analysis, ble: ble)
            }
            Section {
                Row("接続先のIPアドレス", value: host.isEmpty ? "未選択" : host)
                Button {
                    LinkError.tap()
                    finder.search()
                } label: {
                    HStack {
                        Text(finder.searching ? "PCを探しています" : "PCを探す")
                        Spacer()
                        if finder.searching { ProgressView() }
                    }
                }
                .disabled(finder.searching)
                if finder.searched && !finder.searching && finder.pcs.isEmpty {
                    Text("PCが見つかりませんでした。PCでpc_monitorが起動しているか、同じWi-Fiかを確かめてください。下の「IPアドレスを入力」でもつなげます")
                        .font(.footnote).foregroundColor(.orange)
                }
                ForEach(finder.pcs) { pc in
                    Button { connect(pc.ip) } label: { Row(pc.name, value: pcState(pc.ip)) }
                }
                if !finder.pcs.isEmpty, !host.isEmpty, !finder.pcs.contains(where: { $0.ip == host }),
                   !relay.connected, !mirror.connected {
                    // Wi-Fiが変わってPCのIPアドレスが変わったときに多い
                    Text("見つかったPCのIPアドレスが接続先(\(host))と違います。上のPCの行を押してつなぎ直してください")
                        .font(.footnote).foregroundColor(.orange)
                }
                DisclosureGroup("IPアドレスを入力", isExpanded: $manual) {
                    TextField("例 192.168.0.12", text: $host)
                        .keyboardType(.numbersAndPunctuation)
                        .autocorrectionDisabled()
                        .textInputAutocapitalization(.never)
                    Button("接続") { connect(host) }.disabled(host.isEmpty)
                }
                Button(relay.running ? "PCへの送信を止める" : "PCへの送信を始める") {
                    LinkError.tap()
                    if relay.running { relay.stop() } else {
                        UserDefaults.standard.set(host, forKey: "host")
                        relay.start(host: host)
                    }
                }
                .disabled(!relay.running && host.isEmpty)
                LinkStatusView(status: relay.statusText, connected: relay.connected, busy: relay.busy,
                               error: relay.lastError, lastTry: relay.lastTry)
                if relay.mismatch { Text("PCの確認コードが前回と違うため、接続を止めています").foregroundColor(.red) }
                Row("未送信パケット数", value: "\(relay.bufferedCount)")
                Row("PCへ送った数", value: "\(relay.sentCount)")
            } header: {
                Text("PC")
            } footer: {
                Text("PCの画面に出ているIPアドレスと、上の接続先が同じかを確かめてください。Wi-Fiが変わるとPCのIPアドレスも変わります")
            }
            Section {
                Button(mirror.running ? "表示停止" : "表示開始") {
                    LinkError.tap()
                    mirror.running ? mirror.stop() : mirror.start(host: host)
                }
                // Wi-Fiの経路の失敗の理由は、USBかBluetoothで送れている間は出さない
                LinkStatusView(status: mirror.statusText, connected: mirror.canSend, busy: mirror.busy,
                               error: mirror.route == .none ? mirror.lastError : nil, lastTry: mirror.lastTry)
                if mirror.running {
                    Row("USBケーブル", value: MirrorClient.sideText(mirror.usbState, usb: true))
                    Row("Bluetooth", value: MirrorClient.sideText(mirror.bleState, usb: false))
                }
                if mirror.canSend && ble.devices.isEmpty {
                    // 解析結果は心電計のデータがあるときだけ送る。PCには空の枠が出ていることを伝える
                    Text("PCとつながりました。心電計をつなぐと、PCに心拍数と心電図が出ます")
                        .font(.footnote).foregroundColor(.green)
                }
                if mirror.mismatch { Text("PCの確認コードが前回と違うため、接続を止めています").foregroundColor(.red) }
            } header: {
                Text("PCに解析結果を表示")
            } footer: {
                Text("Wi-Fiでつながらないときは自動でUSBケーブルかBluetoothに切り替えます。USBはPCに「Appleデバイス」アプリかiTunesが要ります。Bluetoothのときはこのアプリを開いたままにしてください")
            }
        }
        .onReceive(finder.$pcs) { pcs in
            if host.isEmpty, let p = pcs.first { host = p.ip }
        }
        // 確認コードの確認は、どのタブを開いていても出るように ContentView(PinAlert)で出す
    }

    /// 見つけたPCの行の右に出す文字。押したらすぐ「つないでいます」に変わるようにする。
    private func pcState(_ ip: String) -> String {
        guard ip == host, relay.running || mirror.running else { return ip }
        if relay.connected || mirror.connected { return "接続中" }
        if relay.pending != nil || mirror.pending != nil { return "確認コードの照合待ち" }
        return "つないでいます"
    }

    /// 送信と解析結果の表示を同時に始める。
    private func connect(_ ip: String) {
        LinkError.tap()
        host = ip
        UserDefaults.standard.set(ip, forKey: "host")
        relay.stop(); mirror.stop()
        relay.start(host: ip)
        mirror.start(host: ip)
    }
}

/// 接続中の心電計の一覧の1行。押すと、その心電計を選ぶ(解析タブなどで見る機器になる)。
struct DeviceRow: View {
    @ObservedObject var device: Device
    let selected: Bool
    let select: () -> Void

    var body: some View {
        Button(action: select) {
            HStack {
                Image(systemName: selected ? "checkmark.circle.fill" : "circle")
                VStack(alignment: .leading) {
                    Text(device.label)
                    Text(device.status).font(.caption).foregroundColor(device.connected ? .secondary : .orange)
                }
                Spacer()
                Text("\(device.counts[0x01] ?? 0)").font(.caption.monospacedDigit()).foregroundColor(.secondary)
            }
        }
        .foregroundColor(.primary)
    }
}

/// 選んでいる心電計の詳しい状態と波形。
struct DeviceSection: View {
    @ObservedObject var device: Device
    @ObservedObject var model: AnalysisModel
    let ble: BLEManager
    @AppStorage("showWave") private var showWave = true

    var body: some View {
        Section("選んでいる心電計") {
            Row("心電計", value: device.name)
            Row("製造番号", value: device.serial.isEmpty ? "--" : device.shortSerial)
            Text(device.status)
            DisclosureGroup("心電図", isExpanded: $showWave) {
                WaveView(store: model.waveStore, length: AnalysisModel.waveLength)
            }
            DetectControls(model: model)
            Row("心電図の受信パケット数", value: "\(device.counts[0x01] ?? 0)")
            Row("心電図の欠落パケット数", value: "\(model.lostPackets)")
            Row("ジャイロセンサーの受信パケット数", value: "\(device.counts[0x02] ?? 0)")
            Row("イベントの受信パケット数", value: "\(device.counts[0x03] ?? 0)")
            Button("この心電計を切断", role: .destructive) { ble.disconnect(device) }
        }
    }
}

/// 心電計が2台以上のとき、解析タブの上に出す切り替え。
struct DevicePicker: View {
    @ObservedObject var ble: BLEManager

    var body: some View {
        if ble.devices.count > 1 {
            Picker("心電計", selection: Binding(get: { ble.selected?.id }, set: { ble.selectedID = $0 })) {
                ForEach(ble.devices) { d in Text(d.serial.isEmpty ? d.name : d.shortSerial).tag(Optional(d.id)) }
            }
            .pickerStyle(.segmented)
        }
    }
}

/// R波の検出の設定。上の心電図の▼を見ながら変えると、その後に見つかるR波から効く(この心電計だけ)。
/// PCの画面からも同じ設定を変えられる。
struct DetectControls: View {
    @ObservedObject var model: AnalysisModel
    @AppStorage("showDetect") private var open = false
    @State private var askReanalyze = false

    private func change(_ edit: (inout DetectSettings) -> Void) {
        var d = model.detect
        edit(&d)
        model.setDetect(d)
    }

    var body: some View {
        let d = model.detect
        DisclosureGroup(isExpanded: $open) {
            Text("上の心電図を見ながら、▼がT波・U波(R波の後のなだらかな山)に付いたら変えます。変えたらすぐ効きます。×○△は数えなかった山です。本物のR波に付いたら戻してください。")
                .font(.caption).foregroundColor(.secondary)
            ScrollView(.horizontal, showsIndicators: false) {
                HStack {
                    ForEach(DetectSettings.presets.indices, id: \.self) { i in
                        Button(DetectSettings.presets[i].name) { change { DetectSettings.presets[i].apply(&$0) } }
                            .buttonStyle(.bordered)
                    }
                }
            }
            Stepper(value: Binding(get: { d.minRRSec * 1000 }, set: { v in change { $0.minRRSec = v / 1000 } }),
                    in: 200...600, step: 20) {
                VStack(alignment: .leading) {
                    Text("R波の最短間隔 \(Int((d.minRRSec * 1000).rounded())) ms")
                    Text("数えられる心拍数は \(Int(d.maxHR)) bpm まで。T波を拾うときは 360〜400 ms に")
                        .font(.caption).foregroundColor(.secondary)
                }
            }
            Stepper(value: Binding(get: { d.ampGate }, set: { v in change { $0.ampGate = (v * 10).rounded() / 10 } }),
                    in: 0...0.9, step: 0.1) {
                VStack(alignment: .leading) {
                    Text(d.ampGate == 0 ? "小さい波を除く: 切" : "小さい波を除く: R波の \(Int((d.ampGate * 100).rounded()))% 未満")
                    Text(d.ampGate == 0 ? "T波を拾うときは 50〜60% に" : "除いた山 \(model.droppedSmall)")
                        .font(.caption).foregroundColor(.secondary)
                }
            }
            Stepper(value: Binding(get: { d.threshold }, set: { v in change { $0.threshold = v } }),
                    in: 1.5...15, step: 0.5) {
                VStack(alignment: .leading) {
                    Text("しきい値 \(String(format: "%.1f", d.threshold))")
                    Text("上げると小さな山を拾いにくくなる(上げすぎるとR波も落とす)")
                        .font(.caption).foregroundColor(.secondary)
                }
            }
            Picker("R波の向き", selection: Binding(get: { d.polarity }, set: { v in change { $0.polarity = v } })) {
                Text("上").tag(DetectSettings.Polarity.up)
                Text("下").tag(DetectSettings.Polarity.down)
                Text("上下とも").tag(DetectSettings.Polarity.both)
            }
            .pickerStyle(.segmented)
            Text("R波が下向きに見えるときは「下」に").font(.caption).foregroundColor(.secondary)
            Button("既定に戻す") { model.setDetect(DetectSettings()) }
                .disabled(d.isDefault)
            Button("この設定で今の記録を最初から解析し直す") { askReanalyze = true }
        } label: {
            HStack {
                Text("R波の検出")
                Spacer()
                Text(d.isDefault ? "既定" : "調整中").font(.caption).foregroundColor(d.isDefault ? .secondary : .orange)
            }
        }
        .alert("この心電計の今の記録を、今のR波の検出の設定で最初から解析し直します", isPresented: $askReanalyze) {
            Button("やり直す") { model.reanalyze(with: model.settings) }
            Button("やめる", role: .cancel) {}
        }
    }
}
