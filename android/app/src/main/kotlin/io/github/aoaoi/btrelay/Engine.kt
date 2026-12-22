package io.github.aoaoi.btrelay

import android.content.Context
import android.os.Handler
import android.os.HandlerThread
import ecgcore.DetectSettings
import org.json.JSONObject
import java.io.File

/** 画面に出す1台ぶん(作業スレッドで作って、画面スレッドに渡す)。 */
data class DevView(
    val address: String, val label: String, val serial: String, val status: String, val connected: Boolean,
    val hr: Double?, val rir: Double?, val validSec: Double, val validSpan: Double, val quality: Int?,
    val state: String, val lost: Int, val ecgCount: Int, val wave: FloatArray, val peaks: IntArray,
    val recording: String?, val detect: DetectSettings, val droppedSmall: Int,
    val mtu: Int = 23, val ecgLen: Int = 0, val badEcg: Int = 0,
)

data class LinkView(
    val running: Boolean, val connected: Boolean, val host: String, val pendingCode: String?,
    val mismatch: Boolean, val error: String, val buffered: Int = 0, val sent: Int = 0,
)

/** Bluetoothで直接PCへ送る経路の状態(画面用)。 */
data class SideView(val text: String, val pendingCode: String?, val linked: Boolean)

data class Snapshot(
    val bluetoothOn: Boolean = false, val scanning: Boolean = false, val scanError: String = "",
    val found: List<FoundDevice> = emptyList(), val devices: List<DevView> = emptyList(),
    val relay: LinkView? = null, val mirror: LinkView? = null,
    val pcs: List<FoundPC> = emptyList(), val searchingPC: Boolean = false, val wifiBound: Boolean = false,
    /** USBテザリング中なら、このスマホ側のアドレス */
    val usbIp: String? = null,
    val side: SideView? = null,
    val version: Long = 0,
)

/**
 * アプリの中身(心電計・PCへの送信・解析)。画面を閉じても、RelayService が動いている間は続く。
 * 状態は1本の作業スレッドだけで触る。画面は snapshot を読むだけ。
 */
object Engine {
    private lateinit var app: Context
    lateinit var prefs: Prefs; private set
    private lateinit var handler: Handler
    private lateinit var wifi: WifiBinder
    private lateinit var ble: BleHub
    private lateinit var relay: RelayLink
    private lateinit var mirror: MirrorLink
    private lateinit var finder: PcFinder
    private lateinit var side: BleSideLink
    private var wifiDownSince = 0L     // PCの表示(Wi-Fi)がつながらなくなった時刻
    private var wifiUpSince = 0L       // つながった時刻
    lateinit var recordFolder: File; private set
    private var started = false
    private var settings = AnalysisSettings()

    @Volatile var snapshot = Snapshot(); private set
    private var dirty = true
    private var version = 0L

    fun init(ctx: Context) {
        if (::app.isInitialized) return
        app = ctx.applicationContext
        prefs = Prefs(app)
        settings = prefs.analysis
        recordFolder = File(app.getExternalFilesDir(null) ?: app.filesDir, "recordings")
        val t = HandlerThread("relay-engine").apply { start() }
        handler = Handler(t.looper)
        val changed: () -> Unit = { dirty = true }
        wifi = WifiBinder(app, changed)
        relay = RelayLink(handler, prefs, wifi, changed)
        mirror = MirrorLink(handler, prefs, wifi, changed, { ble.devices.forEach { it.analysis.mirrorOpened() } }, ::onCommand, { prefs.deviceLabel })
        finder = PcFinder(app, handler, changed)
        side = BleSideLink(app, handler, prefs, { prefs.deviceLabel }, changed, ::onCommand) {
            // Bluetoothでつながった: 空の枠を出し、直近の拍と心電図をまとめて送り直す
            side.send(JSONObject().put("name", prefs.deviceLabel).put("hello", true).toString())
            ble.devices.forEach { it.analysis.mirrorOpened() }
            for (d in ble.devices) if (d.ready && sendMirror(null)) side.send(d.analysis.mirrorMessage(prefs.deviceLabel))
        }
        ble = BleHub(app, handler, recordFolder, prefs, { settings }, ::onPacket, changed) { prefs.savedDevices = it }
        handler.post(publisher)
        handler.post(router)
    }

    /**
     * どの経路でPCの表示に送るか(iPhone版と同じ順): Wi-Fi が5秒つながっていればそれだけ。
     * Wi-Fi が5秒つながらない(またはPCのアドレスが空)なら、Bluetoothでも待ち受ける。
     */
    private val router = object : Runnable {
        override fun run() {
            val now = System.currentTimeMillis()
            if (mirror.connected) { wifiDownSince = 0; if (wifiUpSince == 0L) wifiUpSince = now }
            else { wifiUpSince = 0; if (wifiDownSince == 0L) wifiDownSince = now }
            when {
                !mirror.running -> side.stop()
                mirror.connected && now - wifiUpSince >= 5000 -> side.stop()
                !mirror.connected && (mirror.host.isEmpty() || now - wifiDownSince >= 5000) -> side.start()
            }
            handler.postDelayed(this, 1000)
        }
    }

    /** いまPCの表示へ送れるか。text があれば、使える経路で送る。 */
    private fun sendMirror(text: String?): Boolean {
        val ok = mirror.connected || side.linked
        if (text != null) { if (mirror.connected) mirror.send(text) else if (side.linked) side.send(text) }
        return ok
    }

    /** 権限がそろってから呼ぶ(RelayService の開始時)。 */
    fun start() = handler.post {
        if (started) return@post
        started = true
        wifi.start()
        if (prefs.autoStart) {
            ble.reconnectSaved(prefs.savedDevices)
            ble.startScan()
            finder.search()
        }
        dirty = true
    }

    /** アプリを終える(全部切って、送信も止める)。 */
    fun shutdown() = handler.post {
        ble.stopScan()
        ble.disconnectAll()
        relay.stop(); mirror.stop(); side.stop(); finder.stop(); wifi.stop()
        started = false
        dirty = true
    }

    private fun onPacket(d: DeviceConn, kind: Int, data: ByteArray) {
        relay.send(kind, d.key, data)
        if (kind == 0x01 || kind == 0x02) {
            // 製造番号を読むまではPCへ送らない(PCに仮の枠が増えないように)。読み終えたら、それまでの分もまとめて送る
            if (d.analysis.receive(kind, data) && d.ready && sendMirror(null)) {
                sendMirror(d.analysis.mirrorMessage(prefs.deviceLabel))
            }
        }
        if (kind == 0x01) dirty = true
    }

    /** PCからの指示。いまは R波の検出の設定だけ。device が同じ心電計に効かせる。 */
    private fun onCommand(m: JSONObject) {
        if (m.optString("cmd") != "detect") return
        val id = m.optString("device").takeIf { it.isNotEmpty() } ?: return
        val d = m.optJSONObject("detect") ?: return
        for (dev in ble.devices) if (dev.analysis.deviceID == id) changeDetect(dev, DetectJson.merge(dev.analysis.detect, d))
    }

    private fun changeDetect(dev: DeviceConn, d: DetectSettings) {
        if (!dev.analysis.setDetect(d)) return
        if (dev.ready && sendMirror(null)) sendMirror(dev.analysis.mirrorMessage(prefs.deviceLabel))
        dirty = true
    }

    // ---- 画面からの操作(作業スレッドに渡す) ----
    /** R波の検出の設定を変える(その心電計だけ。変えた後に見つかるR波から効く)。 */
    fun setDetect(address: String, edit: (DetectSettings) -> DetectSettings) = handler.post {
        ble.device(address)?.let { changeDetect(it, edit(it.analysis.detect)) }
    }
    fun startScan() = handler.post { ble.startScan() }
    fun stopScan() = handler.post { ble.stopScan() }
    fun connect(address: String) = handler.post { ble.connect(address) }
    fun connectAll() = handler.post { ble.connectAllFound() }
    fun disconnect(address: String) = handler.post { ble.device(address)?.let { ble.disconnect(it) } }
    fun disconnectAll() = handler.post { ble.disconnectAll() }
    fun searchPC() = handler.post { finder.search() }
    fun startRelay(host: String) = handler.post { prefs.lastHost = host; relay.start(host) }
    fun stopRelay() = handler.post { relay.stop() }
    fun startMirror(host: String) = handler.post { if (host.isNotEmpty()) prefs.lastHost = host; mirror.start(host) }
    fun stopMirror() = handler.post { mirror.stop() }
    fun trustPending() = handler.post {
        val fp = relay.pendingFp ?: mirror.pendingFp ?: side.pendingFp
        if (relay.pendingFp != null || mirror.pendingFp != null) { relay.trust(); mirror.trust() } else side.trust()
        if (fp != null) dirty = true
    }
    fun rejectPending() = handler.post {
        if (relay.pendingFp != null || mirror.pendingFp != null) { relay.rejectPending(); mirror.rejectPending() } else side.reject()
    }
    fun forgetPCs() = handler.post { prefs.forgetPins(); side.forget(); dirty = true }

    /** 設定を変えたら、つないでいる心電計の解析を最初からやり直す(記録は新しいファイルになる)。 */
    fun applySettings(s: AnalysisSettings) = handler.post {
        settings = s
        prefs.analysis = s
        ble.resetAnalysis()
        dirty = true
    }

    private fun linkView(l: WsLink, buffered: Int = 0, sent: Int = 0) = LinkView(
        l.running, l.connected, l.host, l.pendingFp?.let { Prefs.code(it) }, l.mismatch, l.lastError, buffered, sent,
    )

    private fun sideView(): SideView {
        val t = when {
            side.unsupported.isNotEmpty() && !side.linked -> "Bluetooth: ${side.unsupported}"
            side.state == BleSideLink.State.OFF -> if (mirror.running) "Bluetooth: Wi-Fiでつながっているので使っていません" else "Bluetooth: 止まっています"
            side.state == BleSideLink.State.UNAVAILABLE -> "Bluetooth: オフです"
            side.state == BleSideLink.State.WAITING -> "Bluetooth: PCを待っています(PCのモニターが見つけてつなぎに来ます)"
            side.state == BleSideLink.State.CHECKING -> if (side.pendingFp != null) "Bluetooth: 確認コードの照合待ち"
                else "Bluetooth: PCを確かめています(送った ${side.sentBytes}バイト・受けた ${side.gotChunks}件/${side.gotMessages}通)" +
                    if (side.problem.isNotEmpty()) "\n${side.problem}" else ""
            else -> "Bluetooth: PCにつながっています(暗号化)"
        }
        return SideView(t, side.pendingFp?.let { Prefs.code(it) }, side.linked)
    }

    private var usbIpCache: String? = null
    private var usbIpAt = 0L
    /** USBテザリングのアドレス(調べるのは2秒に1回まで) */
    private fun usbIp(): String? {
        val now = System.currentTimeMillis()
        if (now - usbIpAt > 2000) { usbIpAt = now; usbIpCache = UsbTether.address()?.first?.hostAddress }
        return usbIpCache
    }

    /** 0.3秒ごとに、変わっていれば画面用の値を作り直す。 */
    private val publisher = object : Runnable {
        override fun run() {
            if (dirty) {
                dirty = false
                snapshot = Snapshot(
                    bluetoothOn = ble.bluetoothOn, scanning = ble.scanning, scanError = ble.scanError,
                    found = ble.found.values.toList(),
                    devices = ble.devices.map { d ->
                        val a = d.analysis
                        val (w, pk) = a.waveForScreen()
                        DevView(d.address, d.label, d.serial, d.status, d.connected, a.heartRate, a.rir, a.validSec,
                            a.validSpan, a.quality, a.state, a.lostPackets, d.counts[1], w, pk, a.recorder.file?.name,
                            a.detect, a.droppedSmall, d.mtu, d.lastLen[1], a.badEcg)
                    },
                    relay = linkView(relay, relay.bufferedCount, relay.sentCount),
                    mirror = linkView(mirror),
                    pcs = finder.pcs.toList(), searchingPC = finder.searching || finder.usbSearching,
                    wifiBound = wifi.network != null, usbIp = usbIp(), side = sideView(),
                    version = ++version,
                )
            }
            handler.postDelayed(this, 300)
        }
    }
}
