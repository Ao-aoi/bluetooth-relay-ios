package io.github.aoaoi.btrelay

import android.annotation.SuppressLint
import android.bluetooth.BluetoothAdapter
import android.bluetooth.BluetoothDevice
import android.bluetooth.BluetoothGatt
import android.bluetooth.BluetoothGattCallback
import android.bluetooth.BluetoothGattCharacteristic
import android.bluetooth.BluetoothGattDescriptor
import android.bluetooth.BluetoothManager
import android.bluetooth.BluetoothProfile
import android.bluetooth.le.ScanCallback
import android.bluetooth.le.ScanResult
import android.bluetooth.le.ScanSettings
import android.content.Context
import android.os.Build
import android.os.Handler
import android.os.Looper
import java.io.File
import java.util.UUID

/** 接続している(つなぎたい)心電計1台ぶん。 */
class DeviceConn(val address: String, var name: String, settings: AnalysisSettings, folder: File, prefs: Prefs) {
    /** 記録ファイル名に入れる文字列。心電計の名前は全台同じなので、機器のアドレスから作る。 */
    val tag = "kk" + address.replace(":", "").takeLast(8)
    var analysis = DeviceAnalysis(settings, folder, tag, prefs)
    var gatt: BluetoothGatt? = null
    var serial = ""
    var status = "接続中..."
    var connected = false
    val counts = IntArray(4)          // 種類ごとの受信数(1=心電 2=動き 3=5秒ごと)
    var everConnected = false
    var failures = 0
    /** GATT の操作は1つずつしかできないので、順に並べて実行する。 */
    val ops = ArrayDeque<(BluetoothGatt) -> Boolean>()
    var opBusy = false
    var opSerial = 0
    /** 1回に送れる長さ(ATT MTU)。心電パケット(105バイト)を受けるには 108 以上が要る。 */
    var mtu = 23
    var mtuRetried = false
    var discovered = false
    /** 種類ごとに、最後に届いたパケットの長さ(短いと解析できないので画面に出す) */
    val lastLen = IntArray(4)

    /** 機器情報(製造番号)を読み終えたか。読めなかった・機器情報の無い心電計でも true にする。 */
    var infoDone = false
    /** 最初に心電計のパケットが届いた時刻。読み出しの返事が来ないままでも、10秒たったら名前で送り始める。 */
    var firstPacketAt = 0L
    val ready get() = infoDone || (firstPacketAt > 0 && android.os.SystemClock.elapsedRealtime() - firstPacketAt > 10_000)
    /**
     * PCへ送るときの機器の識別子。製造番号(SNの後ろ)が読めていればそれ、読めない心電計では名前。
     * 読み出し値そのものには電池残量なども入っていて、つなぎ直すと変わるので使わない(PCで別の枠になる)。
     */
    val key get() = if (serial.isEmpty()) name else shortSerial
    /** 画面に出す製造番号。読み出し値は「FW01.01 / SNMD990318 / Mode.. / Mem100 / Bat92」のような複数行なので、SNの後ろだけにする(iPhone版と同じ)。 */
    val shortSerial: String get() {
        for (line in serial.lines()) {
            val t = line.trim()
            if (t.startsWith("SN") && t.length > 2) return t.substring(2).trim()
        }
        return serial.lines().firstOrNull() ?: serial
    }
    val label get() = if (serial.isEmpty()) name else "$name($shortSerial)"
}

data class FoundDevice(val address: String, val name: String, val rssi: Int)

/**
 * 複数の心電計の通知(心電図・動き・5秒ごと)を購読し、受け取ったバイト列を加工せずにPCへ渡す。
 * iPhone版 BLEManager.swift と同じ働き。心電計への書き込みは、通知を受け取る設定(CCCD)以外はしない。
 * すべての処理は Engine の作業スレッド(handler)で行う。
 */
@SuppressLint("MissingPermission")
class BleHub(
    private val ctx: Context,
    private val handler: Handler,
    private val folder: File,
    private val prefs: Prefs,
    private val settings: () -> AnalysisSettings,
    private val onPacket: (DeviceConn, Int, ByteArray) -> Unit,
    private val onChanged: () -> Unit,
    private val onDevicesChanged: (Set<String>) -> Unit,
) {
    private val manager = ctx.getSystemService(Context.BLUETOOTH_SERVICE) as BluetoothManager
    private val adapter: BluetoothAdapter? get() = manager.adapter
    val devices = ArrayList<DeviceConn>()
    val found = LinkedHashMap<String, FoundDevice>()
    var scanning = false
        private set
    val bluetoothOn get() = adapter?.isEnabled == true

    private fun uuid(s: String) = UUID.fromString("0e97$s-ec52-42ce-9075-c027350fb893")
    private val svcMain = uuid("0010")
    private val svcMisc = uuid("0020")
    private val chInfo = uuid("0031")
    private val kinds = mapOf(uuid("0011") to 0x01, uuid("0012") to 0x02, uuid("0021") to 0x03)
    private val cccd = UUID.fromString("00002902-0000-1000-8000-00805f9b34fb")

    /** 5秒ごとの見回り: 接続を開けていない心電計(Bluetoothがオフだった、など)を開き直す。 */
    private val watchdog = object : Runnable {
        override fun run() {
            if (bluetoothOn) for (d in devices) if (d.gatt == null) open(d, auto = true)
            handler.postDelayed(this, 5000)
        }
    }

    init { handler.postDelayed(watchdog, 5000) }

    // MARK: 探す

    private val scanCb = object : ScanCallback() {
        override fun onScanResult(type: Int, r: ScanResult) { handler.post { seen(r) } }
        override fun onBatchScanResults(results: MutableList<ScanResult>) { handler.post { results.forEach { seen(it) } } }
        override fun onScanFailed(errorCode: Int) {
            handler.post { scanning = false; scanError = "探せませんでした(コード $errorCode)。少し待ってからもう一度"; onChanged() }
        }
    }
    var scanError = ""
        private set
    private val stopScanLater = Runnable { stopScan() }

    private fun seen(r: ScanResult) {
        val name = r.scanRecord?.deviceName ?: try { r.device.name } catch (_: SecurityException) { null } ?: ""
        if (!name.lowercase().startsWith("kokolog")) return
        if (device(r.device.address) != null) return
        found[r.device.address] = FoundDevice(r.device.address, name, r.rssi)
        onChanged()
    }

    /** 探し始める。電池と接続の安定のため、60秒で自動で止める。 */
    fun startScan() {
        val s = adapter?.bluetoothLeScanner ?: return
        scanError = ""
        if (scanning) s.stopScan(scanCb)
        found.clear()
        val set = ScanSettings.Builder().setScanMode(ScanSettings.SCAN_MODE_LOW_LATENCY).build()
        try { s.startScan(null, set, scanCb); scanning = true } catch (e: Exception) { scanError = "探せませんでした: ${e.message}" }
        handler.removeCallbacks(stopScanLater)
        handler.postDelayed(stopScanLater, 60_000)
        onChanged()
    }

    fun stopScan() {
        handler.removeCallbacks(stopScanLater)
        if (scanning) try { adapter?.bluetoothLeScanner?.stopScan(scanCb) } catch (_: Exception) {}
        scanning = false
        onChanged()
    }

    // MARK: つなぐ・切る

    fun device(address: String) = devices.firstOrNull { it.address == address }

    /** 見つけた心電計につなぐ。 */
    fun connect(address: String) {
        val name = found.remove(address)?.name ?: "kokolog"
        add(address, name, auto = false)
    }

    fun connectAllFound() { for (a in found.keys.toList()) connect(a) }

    /** 起動時: 前回つないでいた心電計に、もう一度つなぐ(電源が入れば自動でつながる)。 */
    fun reconnectSaved(addresses: Set<String>) {
        for (a in addresses) if (device(a) == null && BluetoothAdapter.checkBluetoothAddress(a)) add(a, "kokolog", auto = true)
    }

    private fun add(address: String, name: String, auto: Boolean) {
        val d = device(address) ?: DeviceConn(address, name, settings(), folder, prefs).also {
            it.analysis.deviceID = it.key
            devices.add(it)
        }
        d.status = "接続中..."
        open(d, auto)
        save()
        onChanged()
    }

    /** 1台を切る。解析と記録はそこで終わる(記録ファイルは残る)。 */
    fun disconnect(d: DeviceConn) {
        devices.remove(d)
        d.gatt?.let { try { it.disconnect(); it.close() } catch (_: Exception) {} }
        d.gatt = null
        d.analysis.close()
        save()
        onChanged()
    }

    fun disconnectAll() { for (d in devices.toList()) disconnect(d) }

    /** 解析を最初からやり直す(設定を変えたとき)。記録は新しいファイルになる。接続はそのまま。 */
    fun resetAnalysis() {
        for (d in devices) {
            d.analysis.close()
            d.analysis = DeviceAnalysis(settings(), folder, d.tag, prefs).also { it.deviceID = d.key }
        }
        onChanged()
    }

    private fun save() = onDevicesChanged(devices.map { it.address }.toSet())

    /**
     * 接続を開く。auto=false はすぐつなぐ(約30秒で失敗扱い)、auto=true は電波が届いたら自動でつなぐ(時間切れなし)。
     */
    private fun open(d: DeviceConn, auto: Boolean) {
        val a = adapter ?: return
        if (!a.isEnabled) return
        d.gatt?.let { try { it.close() } catch (_: Exception) {} }
        val dev: BluetoothDevice = a.getRemoteDevice(d.address)
        d.ops.clear(); d.opBusy = false
        d.gatt = try {
            when {
                Build.VERSION.SDK_INT >= 26 ->
                    dev.connectGatt(ctx, auto, callback(d), BluetoothDevice.TRANSPORT_LE, BluetoothDevice.PHY_LE_1M_MASK, handler)
                // 6.0〜7.1: 返事は Bluetooth のスレッドに来るので、callback の中で作業スレッドに移す
                Build.VERSION.SDK_INT >= 23 -> dev.connectGatt(ctx, auto, callback(d), BluetoothDevice.TRANSPORT_LE)
                // 5.x(FTJ152C): TRANSPORT_LE を指定できない。心電計は BLE だけなので自動でも LE でつながる
                else -> dev.connectGatt(ctx, auto, callback(d))
            }
        } catch (_: Exception) { null }
    }

    // MARK: GATT の操作の列

    private fun enqueue(d: DeviceConn, op: (BluetoothGatt) -> Boolean) {
        d.ops.addLast(op)
        if (!d.opBusy) next(d)
    }

    /** 次の操作を実行する。返事が5秒来なければ次へ進む。 */
    private fun next(d: DeviceConn) {
        val g = d.gatt ?: return
        while (d.ops.isNotEmpty()) {
            val op = d.ops.removeFirst()
            val started = try { op(g) } catch (_: Exception) { false }
            if (started) {
                d.opBusy = true
                val serial = ++d.opSerial
                handler.postDelayed({ if (d.opBusy && d.opSerial == serial) { d.opBusy = false; next(d) } }, 5000)
                return
            }
        }
        d.opBusy = false
    }

    private fun opDone(d: DeviceConn) { d.opBusy = false; next(d) }

    /**
     * GATT の返事を作業スレッド(handler)で処理する。Android 8.0 より前は connectGatt に handler を渡せず、
     * 返事が Bluetooth のスレッドに来るため。値は送られてきた時点で写しておく(後から書き換わるため)。
     */
    private fun onWork(block: () -> Unit) {
        if (Looper.myLooper() == handler.looper) block() else handler.post(block)
    }

    private fun callback(d: DeviceConn) = object : BluetoothGattCallback() {
        override fun onConnectionStateChange(g: BluetoothGatt, status: Int, newState: Int) = onWork { stateChanged(g, newState) }

        private fun stateChanged(g: BluetoothGatt, newState: Int) {
            if (d.gatt !== g) { try { g.close() } catch (_: Exception) {}; return }
            if (!devices.contains(d)) { try { g.disconnect(); g.close() } catch (_: Exception) {}; return }
            if (newState == BluetoothProfile.STATE_CONNECTED) {
                d.connected = true
                d.everConnected = true
                d.failures = 0
                d.status = "サービスを調べています..."
                d.mtu = 23; d.mtuRetried = false; d.discovered = false
                // 心電パケットは105バイトあるので、1回に送れる長さ(MTU)を広げてから調べる
                if (!g.requestMtu(247)) g.discoverServices()
            } else {
                d.connected = false
                d.failures++
                d.status = if (d.everConnected) "切れました。自動で再接続します" else "接続に失敗。再試行します"
                try { g.close() } catch (_: Exception) {}
                d.gatt = null
                // その1台だけつなぎ直す。最初はすぐ、何度も失敗したら「電波が届いたら自動で」に切り替える
                val auto = d.failures >= 2
                handler.postDelayed({ if (devices.contains(d) && d.gatt == null) open(d, auto) }, 1000)
            }
            onChanged()
        }

        override fun onMtuChanged(g: BluetoothGatt, mtu: Int, status: Int) = onWork {
            if (d.gatt !== g) return@onWork
            if (status == BluetoothGatt.GATT_SUCCESS) d.mtu = mtu
            onChanged()
            // 1回目(つないだ直後)はサービスを調べる。2回目(調べた後のやり直し)は操作の列を進める
            if (!d.discovered) g.discoverServices() else opDone(d)
        }

        override fun onServicesDiscovered(g: BluetoothGatt, status: Int) = onWork { discovered(g) }

        private fun discovered(g: BluetoothGatt) {
            if (d.gatt !== g) return
            if (d.discovered) return
            d.discovered = true
            val chars = g.services.flatMap { it.characteristics }
            // 古い Android では、つないだ直後の MTU の申し込みが通らないことがある。サービスを調べた後にもう一度だけ申し込む
            if (d.mtu < 108 && !d.mtuRetried) {
                d.mtuRetried = true
                enqueue(d) { it.requestMtu(247) }
            }
            val info = chars.firstOrNull { it.uuid == chInfo && it.properties and BluetoothGattCharacteristic.PROPERTY_READ != 0 }
            if (info != null) enqueue(d) { it.readCharacteristic(info) }   // 機器情報の読み出し
            else d.infoDone = true                                         // 機器情報の無い心電計: 名前で送る
            for (ch in chars) {
                if (kinds[ch.uuid] == null || ch.properties and BluetoothGattCharacteristic.PROPERTY_NOTIFY == 0) continue
                enqueue(d) { gg -> enableNotify(gg, ch) }                    // 通知の購読
            }
            g.requestConnectionPriority(BluetoothGatt.CONNECTION_PRIORITY_BALANCED)
            d.status = if (chars.any { kinds[it.uuid] != null }) "受信中" else "心電計のサービスが見つかりません"
            onChanged()
        }

        override fun onDescriptorWrite(g: BluetoothGatt, desc: BluetoothGattDescriptor, status: Int) = onWork { opDone(d) }

        @Deprecated("Android 12 以前")
        override fun onCharacteristicRead(g: BluetoothGatt, ch: BluetoothGattCharacteristic, status: Int) {
            if (Build.VERSION.SDK_INT >= 33) return
            @Suppress("DEPRECATION") val v = ch.value?.copyOf()
            onWork {
                if (v != null) readInfo(d, ch, v)
                if (ch.uuid == chInfo) d.infoDone = true
                opDone(d)
            }
        }

        override fun onCharacteristicRead(g: BluetoothGatt, ch: BluetoothGattCharacteristic, value: ByteArray, status: Int) {
            if (Build.VERSION.SDK_INT < 33) return
            onWork {
                readInfo(d, ch, value)
                if (ch.uuid == chInfo) d.infoDone = true
                opDone(d)
            }
        }

        @Deprecated("Android 12 以前")
        override fun onCharacteristicChanged(g: BluetoothGatt, ch: BluetoothGattCharacteristic) {
            if (Build.VERSION.SDK_INT >= 33) return
            @Suppress("DEPRECATION") val v = ch.value?.copyOf() ?: return
            onWork { notified(d, ch, v) }
        }

        override fun onCharacteristicChanged(g: BluetoothGatt, ch: BluetoothGattCharacteristic, value: ByteArray) {
            if (Build.VERSION.SDK_INT < 33) return
            onWork { notified(d, ch, value) }
        }
    }

    private fun enableNotify(g: BluetoothGatt, ch: BluetoothGattCharacteristic): Boolean {
        if (!g.setCharacteristicNotification(ch, true)) return false
        val desc = ch.getDescriptor(cccd) ?: return false
        val v = BluetoothGattDescriptor.ENABLE_NOTIFICATION_VALUE
        return if (Build.VERSION.SDK_INT >= 33) {
            g.writeDescriptor(desc, v) == BluetoothGatt.GATT_SUCCESS
        } else {
            @Suppress("DEPRECATION") run { desc.value = v; g.writeDescriptor(desc) }
        }
    }

    /** 形式: "FW01.01/製造番号/モード/メモリ/電池" */
    private fun readInfo(d: DeviceConn, ch: BluetoothGattCharacteristic, v: ByteArray) {
        if (ch.uuid != chInfo) return
        val text = String(v, Charsets.UTF_8)
        val parts = text.split("/")
        val s = if (parts.size > 1) parts[1] else text
        d.serial = s.trim { it.isWhitespace() || it.isISOControl() }
        d.analysis.deviceID = d.key
        onChanged()
    }

    private fun notified(d: DeviceConn, ch: BluetoothGattCharacteristic, v: ByteArray) {
        val kind = kinds[ch.uuid] ?: return
        d.counts[kind]++
        d.lastLen[kind] = v.size
        if (d.firstPacketAt == 0L) d.firstPacketAt = android.os.SystemClock.elapsedRealtime()
        onPacket(d, kind, v)
    }
}
