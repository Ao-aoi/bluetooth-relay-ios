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
            Section("PC") {
                Button("PCを探す") { finder.search() }
                ForEach(finder.pcs) { pc in
                    Button { connect(pc.ip) } label: {
                        Row(pc.name, value: pc.ip == host && relay.connected ? "接続中" : pc.ip)
                    }
                }
                DisclosureGroup("IPアドレスを入力", isExpanded: $manual) {
                    TextField("例 192.168.0.12", text: $host)
                        .keyboardType(.numbersAndPunctuation)
                        .autocorrectionDisabled()
                        .textInputAutocapitalization(.never)
                    Button("接続") { connect(host) }.disabled(host.isEmpty)
                }
                Button(relay.running ? "PCへの送信を止める" : "PCへの送信を始める") {
                    if relay.running { relay.stop() } else {
                        UserDefaults.standard.set(host, forKey: "host")
                        relay.start(host: host)
                    }
                }
                Row("PCとの接続", value: relay.connected ? "接続中(暗号化)" : "未接続")
                if relay.mismatch { Text("PCの確認コードが前回と違うため、接続を止めています").foregroundColor(.red) }
                Row("未送信パケット数", value: "\(relay.bufferedCount)")
                Row("PCへ送った数", value: "\(relay.sentCount)")
            }
            Section("PCに解析結果を表示") {
                Button(mirror.running ? "表示停止" : "表示開始") {
                    mirror.running ? mirror.stop() : mirror.start(host: host)
                }
                .disabled(!mirror.running && host.isEmpty)
                Row("PCとの接続", value: mirror.connected ? "接続中(暗号化)" : "未接続")
                if mirror.mismatch { Text("PCの確認コードが前回と違うため、接続を止めています").foregroundColor(.red) }
            }
        }
        .onReceive(finder.$pcs) { pcs in
            if host.isEmpty, let p = pcs.first { host = p.ip }
        }
        .alert(item: Binding(get: { relay.pending ?? mirror.pending }, set: { if $0 == nil { relay.pending = nil; mirror.pending = nil } })) { p in
            Alert(title: Text("確認コード \(p.code)"),
                  message: Text("PCの画面のコードと同じなら「信頼する」を押してください。違う場合は別のPCです。"),
                  primaryButton: .default(Text("信頼する")) {
                      relay.trust(p)
                      mirror.trust(p)
                  },
                  secondaryButton: .cancel(Text("やめる")) {
                      if TLSPin.pinned(p.host) == nil { relay.stop(); mirror.stop() }
                  })
        }
    }

    /// 送信と解析結果の表示を同時に始める。
    private func connect(_ ip: String) {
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
            Row("製造番号", value: device.serial.isEmpty ? "--" : device.serial)
            Text(device.status)
            DisclosureGroup("心電図", isExpanded: $showWave) {
                WaveView(store: model.waveStore, length: AnalysisModel.waveLength)
            }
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
                ForEach(ble.devices) { d in Text(d.serial.isEmpty ? d.name : d.serial).tag(Optional(d.id)) }
            }
            .pickerStyle(.segmented)
        }
    }
}
