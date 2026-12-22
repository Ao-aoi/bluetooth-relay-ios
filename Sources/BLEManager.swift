import Foundation
import CoreBluetooth

/// 接続している心電計1台ぶん。解析(AnalysisModel)も1台に1つ持つ。
final class Device: NSObject, ObservableObject, Identifiable {
    let id: UUID                       // CoreBluetooth の識別子(このiPhoneの中でだけ有効)
    let peripheral: CBPeripheral
    let analysis: AnalysisModel
    /// 記録ファイル名に入れる文字列。心電計の名前は全台同じなので、機器の識別子から作る。
    let tag: String
    @Published var name: String
    @Published var serial = ""         // 製造番号(0031 の読み出し値から)
    @Published var status = "接続中..."
    @Published var connected = false
    @Published var counts: [UInt8: Int] = [:]

    init(peripheral: CBPeripheral, name: String, mirror: MirrorClient) {
        self.id = peripheral.identifier
        self.peripheral = peripheral
        self.name = name
        let tag = Device.fileTag(peripheral.identifier)
        self.tag = tag
        self.analysis = AnalysisModel(tag: tag, mirror: mirror)
        super.init()
        // 識別子(deviceID)は製造番号を読んでから決める。それまではPCへ解析結果を送らない(仮の枠が増えないように)
    }

    /// PCへ送るときの機器の識別子。製造番号(SNの後ろ)が読めていればそれ、読めない心電計では名前。
    /// 読み出し値そのものには電池残量なども入っていて、つなぎ直すと変わるので使わない。
    var key: String { serial.isEmpty ? name : shortSerial }

    /// 画面に出す製造番号。読み出し値は「FW01.01 / SNMD990318 / Mode.. / Mem100 / Bat92」のような複数行なので、SNの後ろだけにする。
    var shortSerial: String {
        for line in serial.components(separatedBy: .newlines) {
            let t = line.trimmingCharacters(in: .whitespaces)
            if t.hasPrefix("SN") {
                let v = t.dropFirst(2).trimmingCharacters(in: .whitespaces)
                if !v.isEmpty { return v }
            }
        }
        return serial.components(separatedBy: .newlines).first ?? serial
    }

    /// 画面に出す名前。
    var label: String { serial.isEmpty ? name : "\(name)(\(shortSerial))" }

    /// 記録ファイル名に入れる文字列: "kk" + 識別子の先頭8文字(英数字だけ)。
    /// 心電計の名前(kokologECG)は全台同じで、同じ秒に記録を始めるとファイル名がかぶるため、名前は使わない。
    /// 識別子は同じiPhoneの中では変わらないので、開き直したときの「続きから」も同じ心電計の記録だけを読む。
    static func fileTag(_ id: UUID) -> String {
        "kk" + String(id.uuidString.prefix(8))
    }
}

/// 見つけたが、まだつないでいない心電計。
struct FoundDevice: Identifiable {
    let id: UUID
    let name: String
    let rssi: Int
}

/// 複数の心電計の通知(心電図・動き・5秒ごと)を購読し、受け取ったバイト列を加工せずに RelayClient へ渡す。
/// 心電図と動きは機器ごとの AnalysisModel にも渡して、アプリの中で解析する。
/// 書き込みは一切しない。
final class BLEManager: NSObject, ObservableObject, CBCentralManagerDelegate, CBPeripheralDelegate {
    @Published var bluetoothOn = false
    @Published var scanning = false
    @Published private(set) var devices: [Device] = []       // つないでいる(つなぎたい)心電計
    @Published private(set) var found: [FoundDevice] = []     // 見つけたが、つないでいない心電計
    @Published var selectedID: UUID? = nil                    // 解析・履歴・設定タブで見る心電計

    let mirror = MirrorClient()
    /// 心電計がまだ1台もないときに画面に出す、空の解析。
    let placeholder: AnalysisModel

    private let relay: RelayClient
    private var central: CBCentralManager!

    private func uuid(_ s: String) -> CBUUID { CBUUID(string: "0e97\(s)-ec52-42ce-9075-c027350fb893") }
    private lazy var svcMain = uuid("0010")   // 0011 ECG, 0012 motion
    private lazy var svcMisc = uuid("0020")   // 0021 (5秒ごと)
    private lazy var svcInfo = uuid("0030")   // 0031 機器情報(読み出しのみ)
    private lazy var chInfo = uuid("0031")
    private lazy var kinds: [CBUUID: UInt8] = [uuid("0011"): 0x01, uuid("0012"): 0x02, uuid("0021"): 0x03]
    private static let savedKey = "connectedDevices"   // 前回つないでいた心電計(起動時に自動でつなぐ)

    init(relay: RelayClient) {
        self.relay = relay
        self.placeholder = AnalysisModel(tag: nil, mirror: nil)
        super.init()
        mirror.onOpen = { [weak self] in self?.devices.forEach { $0.analysis.mirrorOpened() } }
        mirror.onCommand = { [weak self] m in self?.handle(m) }
        central = CBCentralManager(delegate: self, queue: .main,
                                   options: [CBCentralManagerOptionRestoreIdentifierKey: "bluetooth-relay"])
    }

    var selected: Device? { devices.first { $0.id == selectedID } ?? devices.first }
    var selectedModel: AnalysisModel { selected?.analysis ?? placeholder }
    var allModels: [AnalysisModel] { devices.isEmpty ? [placeholder] : devices.map { $0.analysis } }

    // MARK: 操作

    /// PCからの指示。いまは R波の検出の設定だけ。device が同じ心電計に効かせる。
    private func handle(_ m: [String: Any]) {
        guard m["cmd"] as? String == "detect", let id = m["device"] as? String,
              let d = m["detect"] as? [String: Any] else { return }
        for dev in devices where dev.analysis.deviceID == id {
            dev.analysis.setDetect(DetectStore.merge(dev.analysis.detect, d))
        }
    }

    func startScan() {
        guard central.state == .poweredOn else { return }
        scanning = true
        central.scanForPeripherals(withServices: nil, options: [CBCentralManagerScanOptionAllowDuplicatesKey: false])
    }

    func stopScan() {
        scanning = false
        central.stopScan()
    }

    /// 見つけた心電計につなぐ。
    func connect(_ id: UUID) {
        guard let p = central.retrievePeripherals(withIdentifiers: [id]).first else { return }
        let name = found.first { $0.id == id }?.name ?? p.name ?? "kokolog"
        found.removeAll { $0.id == id }
        add(p, name: name)
    }

    /// 見つけた心電計に全部つなぐ。
    func connectAllFound() {
        for f in found { connect(f.id) }
    }

    /// 1台を切る。解析と記録はそこで終わる(記録は履歴に残る)。
    func disconnect(_ d: Device) {
        central.cancelPeripheralConnection(d.peripheral)
        d.analysis.recorder.close()
        devices.removeAll { $0.id == d.id }
        if selectedID == d.id { selectedID = devices.first?.id }
        save()
    }

    func disconnectAll() {
        for d in devices { disconnect(d) }
    }

    /// 起動時: 前回つないでいた心電計に、もう一度つなぐ。無ければ探し始める。
    func autoStart() {
        guard central.state == .poweredOn else { wantAuto = true; return }
        let ids = (UserDefaults.standard.stringArray(forKey: Self.savedKey) ?? []).compactMap(UUID.init)
        for p in central.retrievePeripherals(withIdentifiers: ids) where device(p) == nil {
            add(p, name: p.name ?? "kokolog")
        }
        startScan()
    }
    private var wantAuto = false

    private func add(_ p: CBPeripheral, name: String) {
        let d = device(p) ?? {
            let d = Device(peripheral: p, name: name, mirror: mirror)
            devices.append(d)
            if selectedID == nil { selectedID = d.id }
            return d
        }()
        p.delegate = self
        d.status = "接続中..."
        central.connect(p)
        save()
    }

    private func device(_ p: CBPeripheral) -> Device? { devices.first { $0.id == p.identifier } }

    private func save() {
        UserDefaults.standard.set(devices.map { $0.id.uuidString }, forKey: Self.savedKey)
    }

    // MARK: CBCentralManagerDelegate

    func centralManagerDidUpdateState(_ c: CBCentralManager) {
        bluetoothOn = c.state == .poweredOn
        guard bluetoothOn else { scanning = false; return }
        for d in devices where !d.connected { central.connect(d.peripheral) }   // 復元した分
        if wantAuto { wantAuto = false; autoStart() }
    }

    func centralManager(_ c: CBCentralManager, willRestoreState dict: [String: Any]) {
        // バックグラウンドで終了されたあとの復元。全台分つなぎ直す。
        for p in dict[CBCentralManagerRestoredStatePeripheralsKey] as? [CBPeripheral] ?? [] where device(p) == nil {
            let d = Device(peripheral: p, name: p.name ?? "kokolog", mirror: mirror)
            p.delegate = self
            devices.append(d)
            if p.state == .connected { d.connected = true; d.status = "受信中"; p.discoverServices([svcMain, svcMisc, svcInfo]) }
        }
        if selectedID == nil { selectedID = devices.first?.id }
    }

    func centralManager(_ c: CBCentralManager, didDiscover p: CBPeripheral,
                        advertisementData: [String: Any], rssi RSSI: NSNumber) {
        let name = (advertisementData[CBAdvertisementDataLocalNameKey] as? String) ?? p.name ?? ""
        guard name.lowercased().hasPrefix("kokolog"), device(p) == nil else { return }
        let f = FoundDevice(id: p.identifier, name: name, rssi: RSSI.intValue)
        if let i = found.firstIndex(where: { $0.id == f.id }) { found[i] = f } else { found.append(f) }
    }

    func centralManager(_ c: CBCentralManager, didConnect p: CBPeripheral) {
        guard let d = device(p) else { central.cancelPeripheralConnection(p); return }
        d.connected = true
        d.status = "サービスを調べています..."
        p.discoverServices([svcMain, svcMisc, svcInfo])
    }

    func centralManager(_ c: CBCentralManager, didFailToConnect p: CBPeripheral, error: Error?) {
        guard let d = device(p) else { return }
        d.status = "接続に失敗。再試行します"
        central.connect(p)
    }

    func centralManager(_ c: CBCentralManager, didDisconnectPeripheral p: CBPeripheral, error: Error?) {
        guard let d = device(p) else { return }   // 自分で切った機器はここで終わり
        d.connected = false
        d.status = "切れました。自動で再接続します"
        central.connect(p)   // その機器だけ。電波が戻れば自動でつながる(背景でも有効)
    }

    // MARK: CBPeripheralDelegate

    func peripheral(_ p: CBPeripheral, didDiscoverServices error: Error?) {
        for s in p.services ?? [] { p.discoverCharacteristics(Array(kinds.keys) + [chInfo], for: s) }
        // 製造番号が読めないまま10秒たったら、名前で送り始める(機器情報の無い心電計でもPCに出るように)
        DispatchQueue.main.asyncAfter(deadline: .now() + 10) { [weak self] in
            guard let d = self?.device(p), d.analysis.deviceID.isEmpty else { return }
            d.analysis.deviceID = d.key
        }
    }

    func peripheral(_ p: CBPeripheral, didDiscoverCharacteristicsFor s: CBService, error: Error?) {
        for ch in s.characteristics ?? [] where kinds[ch.uuid] != nil && ch.properties.contains(.notify) {
            p.setNotifyValue(true, for: ch)   // 通知の購読のみ(書き込みなし)
        }
        let info = (s.characteristics ?? []).filter { $0.uuid == chInfo && $0.properties.contains(.read) }
        for ch in info {
            p.readValue(for: ch)              // 機器情報の読み出し(書き込みなし)
        }
        if info.isEmpty, s.uuid == svcInfo, let d = device(p), d.analysis.deviceID.isEmpty {
            d.analysis.deviceID = d.key       // 機器情報が読めない心電計: 名前で送り始める
        }
        device(p)?.status = "受信中"
    }

    func peripheral(_ p: CBPeripheral, didUpdateValueFor ch: CBCharacteristic, error: Error?) {
        guard let d = device(p) else { return }
        if ch.uuid == chInfo, ch.value == nil || error != nil {
            if d.analysis.deviceID.isEmpty { d.analysis.deviceID = d.key }   // 読み出しに失敗: 名前で送り始める
            return
        }
        guard let data = ch.value else { return }
        if ch.uuid == chInfo {
            // 形式: "FW01.01/製造番号/モード/メモリ/電池"
            let text = String(decoding: data, as: UTF8.self)
            let parts = text.split(separator: "/")
            let s = parts.count > 1 ? String(parts[1]) : text
            d.serial = s.trimmingCharacters(in: .whitespacesAndNewlines.union(.controlCharacters))
            d.analysis.deviceID = d.key
            if !d.serial.isEmpty { RecordStore.setSerial(d.serial, forTag: d.tag) }
            return
        }
        guard let kind = kinds[ch.uuid] else { return }
        d.counts[kind, default: 0] += 1
        if kind == 0x01 || kind == 0x02 { d.analysis.receive(kind: kind, data: data) }
        relay.send(kind: kind, device: d.key, packet: data)
    }
}
