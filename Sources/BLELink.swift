import Foundation
import CoreBluetooth

/// Wi-FiでもUSBでもつながらないときに、PCへBluetoothで直接送る。
/// このiPhoneが周辺機器になって知らせを出し、PCの pc_monitor が見つけてつなぎに来る(心電計とのつながりはそのまま)。
/// アプリを前に出しておく前提(後ろに回ると、iOSが知らせを弱めるためPCから見つけにくくなる)。
final class BLELink: SecureChannel, CBPeripheralManagerDelegate {
    static let service = CBUUID(string: "8E3F1A00-5D6B-4C7E-9A21-6F0B2C4D7E01")
    static let dataUUID = CBUUID(string: "8E3F1A01-5D6B-4C7E-9A21-6F0B2C4D7E01")   // iPhone → PC(通知)
    static let cmdUUID = CBUUID(string: "8E3F1A02-5D6B-4C7E-9A21-6F0B2C4D7E01")    // PC → iPhone(書き込み)

    private var manager: CBPeripheralManager?
    private var dataChar: CBMutableCharacteristic?
    private var added = false
    private var central: CBCentral?
    private var inbox: Data?
    private var queue: [Data] = []
    private var queued = 0                 // 送り待ちのバイト数
    private static let maxQueued = 400_000 // これを超えたら古い分を捨てる(電波が弱くて送り切れないとき)

    init() { super.init(label: "Bluetooth") }

    override func activate() {
        if let manager { publish(manager) } else {
            manager = CBPeripheralManager(delegate: self, queue: .main)
        }
    }

    override func deactivate() {
        manager?.stopAdvertising()
        manager?.removeAllServices()
        added = false
        dataChar = nil
        central = nil
        flush()
    }

    override func flush() {
        queue.removeAll()
        queued = 0
    }

    private func publish(_ m: CBPeripheralManager) {
        guard wanted else { return }
        guard m.state == .poweredOn else {
            setIdle(m.state == .unknown || m.state == .resetting ? .waiting : .unavailable)
            return
        }
        setIdle(.waiting)
        if !added {
            let data = CBMutableCharacteristic(type: BLELink.dataUUID, properties: [.notify], value: nil, permissions: [.readable])
            let cmd = CBMutableCharacteristic(type: BLELink.cmdUUID, properties: [.write], value: nil, permissions: [.writeable])
            let s = CBMutableService(type: BLELink.service, primary: true)
            s.characteristics = [data, cmd]
            dataChar = data
            added = true
            m.add(s)
        } else if !m.isAdvertising {
            advertise(m)
        }
    }

    private func advertise(_ m: CBPeripheralManager) {
        m.startAdvertising([CBAdvertisementDataServiceUUIDsKey: [BLELink.service],
                            CBAdvertisementDataLocalNameKey: "BTRelay"])
    }

    // MARK: CBPeripheralManagerDelegate

    func peripheralManagerDidUpdateState(_ m: CBPeripheralManager) {
        if m.state != .poweredOn {
            added = false
            central = nil
            if state == .checking || linked { endSession() }
        }
        publish(m)
    }

    func peripheralManager(_ m: CBPeripheralManager, didAdd service: CBService, error: Error?) {
        if error != nil { added = false; setIdle(.unavailable); return }
        if wanted { advertise(m) }
    }

    func peripheralManager(_ m: CBPeripheralManager, central c: CBCentral, didSubscribeTo ch: CBCharacteristic) {
        guard ch.uuid == BLELink.dataUUID, wanted else { return }
        if linked, let central, central.identifier != c.identifier { return }   // 先につながったPCを優先する
        central = c
        inbox = nil
        flush()
        beginSession()
    }

    func peripheralManager(_ m: CBPeripheralManager, central c: CBCentral, didUnsubscribeFrom ch: CBCharacteristic) {
        guard c.identifier == central?.identifier else { return }
        central = nil
        flush()
        endSession()
    }

    func peripheralManager(_ m: CBPeripheralManager, didReceiveWrite requests: [CBATTRequest]) {
        for r in requests where r.characteristic.uuid == BLELink.cmdUUID && r.central.identifier == central?.identifier {
            guard let v = r.value, let flag = v.first else { continue }
            if flag & 1 != 0 { inbox = Data() }
            guard inbox != nil else { continue }
            inbox!.append(v.dropFirst())
            if inbox!.count > 1_000_000 { inbox = nil; continue }
            if flag & 2 != 0, let msg = inbox { inbox = nil; receive(msg) }
        }
        if let first = requests.first { m.respond(to: first, withResult: .success) }
    }

    func peripheralManagerIsReady(toUpdateSubscribers m: CBPeripheralManager) {
        pump()
    }

    // MARK: 送る

    /// 1回に送れる長さに分け、先頭1バイト(1=始まり 2=終わり)を付けて送る。
    override func transmit(_ message: Data) {
        guard let central else { return }
        let step = max(19, central.maximumUpdateValueLength - 1)
        var i = message.startIndex
        repeat {
            let end = min(i + step, message.endIndex)
            var flag: UInt8 = 0
            if i == message.startIndex { flag |= 1 }
            if end == message.endIndex { flag |= 2 }
            let chunk = Data([flag]) + message[i..<end]
            queue.append(chunk)
            queued += chunk.count
            i = end
        } while i < message.endIndex
        if queued > BLELink.maxQueued {
            // 送り切れていない。古い分を捨てる(PCは途中から届いた分を捨て、次の「始まり」から受け直す)
            while queued > BLELink.maxQueued / 2, !queue.isEmpty { queued -= queue.removeFirst().count }
        }
        pump()
    }

    private func pump() {
        guard let m = manager, let ch = dataChar, let central else { return }
        while let first = queue.first {
            guard m.updateValue(first, for: ch, onSubscribedCentrals: [central]) else { return }   // いっぱい。空いたら続き
            queue.removeFirst()
            queued -= first.count
        }
    }
}
