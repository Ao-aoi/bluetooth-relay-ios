package io.github.aoaoi.btrelay

import android.content.Context
import android.net.ConnectivityManager
import android.net.Network
import android.net.NetworkCapabilities
import android.net.NetworkRequest
import android.net.nsd.NsdManager
import android.net.nsd.NsdServiceInfo
import android.os.Handler
import org.json.JSONObject
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import okio.ByteString
import okio.ByteString.Companion.toByteString
import java.net.Inet4Address
import java.net.InetSocketAddress
import java.net.NetworkInterface
import java.net.Socket
import java.util.concurrent.Executors
import java.security.MessageDigest
import java.security.SecureRandom
import java.security.cert.CertificateException
import java.security.cert.X509Certificate
import java.util.concurrent.TimeUnit
import javax.net.ssl.SSLContext
import javax.net.ssl.X509TrustManager

/**
 * Wi-Fi のネットワークを覚えておく。持ち込みルーターのようにインターネットにつながらない Wi-Fi では、
 * Android は通信をモバイル回線に流すことがあるので、PCへの通信は Wi-Fi に固定する。
 */
class WifiBinder(ctx: Context, private val onChange: () -> Unit) {
    private val cm = ctx.getSystemService(Context.CONNECTIVITY_SERVICE) as ConnectivityManager
    @Volatile var network: Network? = null
        private set
    private val cb = object : ConnectivityManager.NetworkCallback() {
        override fun onAvailable(n: Network) { network = n; onChange() }
        override fun onLost(n: Network) { if (network == n) network = null; onChange() }
    }

    fun start() {
        val req = NetworkRequest.Builder()
            .addTransportType(NetworkCapabilities.TRANSPORT_WIFI)
            .removeCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET)
            .build()
        try { cm.registerNetworkCallback(req, cb) } catch (_: Exception) {}
    }

    fun stop() { try { cm.unregisterNetworkCallback(cb) } catch (_: Exception) {} }

    /**
     * host が Wi-Fi の中のアドレスか。USBテザリングの先のPC(192.168.42.x など)へは Wi-Fi に固定すると届かないので、
     * Wi-Fi に固定するのは Wi-Fi の中のアドレスのときだけにする。名前(数字でない)のときは今まで通り Wi-Fi に固定する。
     */
    fun covers(host: String): Boolean {
        val n = network ?: return false
        val ip = ipv4(host) ?: return true
        val lp = try { cm.getLinkProperties(n) } catch (_: Exception) { null } ?: return true
        return lp.linkAddresses.any { la -> (la.address as? Inet4Address)?.let { sameNet(it, ip, la.prefixLength) } == true }
    }
}

/** "192.168.1.10" の形なら4バイトの数、そうでなければ null(名前を引きにいかない)。 */
fun ipv4(s: String): Int? {
    val p = s.trim().split(".")
    if (p.size != 4) return null
    var v = 0
    for (x in p) { val b = x.toIntOrNull() ?: return null; if (b !in 0..255) return null; v = (v shl 8) or b }
    return v
}

private fun toInt(a: Inet4Address): Int = a.address.fold(0) { acc, b -> (acc shl 8) or (b.toInt() and 0xFF) }

private fun sameNet(a: Inet4Address, ip: Int, prefix: Int): Boolean {
    val mask = if (prefix <= 0) 0 else -1 shl (32 - prefix.coerceAtMost(32))
    return (toInt(a) and mask) == (ip and mask)
}

/**
 * USBテザリング: スマホとPCをUSBケーブルでつなぎ、スマホの設定で「USBテザリング」をオンにすると、
 * スマホとPCの間に小さなネットワークができる(SIMや通信の契約が無くても作れる)。その、このスマホ側のアドレス。
 */
object UsbTether {
    fun address(): Pair<Inet4Address, Int>? {
        val ifs = try { NetworkInterface.getNetworkInterfaces() } catch (_: Exception) { null } ?: return null
        for (ni in ifs) {
            val n = ni.name ?: continue
            if (!(n.startsWith("rndis") || n.startsWith("usb") || n.startsWith("ncm"))) continue
            if (!(try { ni.isUp } catch (_: Exception) { false })) continue
            for (ia in ni.interfaceAddresses) {
                val a = ia.address
                if (a is Inet4Address) return a to ia.networkPrefixLength.toInt()
            }
        }
        return null
    }
}

/**
 * PCとの WebSocket(wss://PC:port、TLSで暗号化)。iPhone版 RelayClient / MirrorClient の共通部分。
 * PCは自分で作った証明書を使うので、証明書の SHA-256(指紋)を覚えて、次からはそれと一致する相手にだけつなぐ。
 * 初めてのPCでは確認コードを画面に出し、PCの画面と同じなら覚える(iPhone版 TLSPin と同じ)。
 */
open class WsLink(
    val port: Int,
    protected val handler: Handler,
    private val prefs: Prefs,
    private val wifi: WifiBinder,
    protected val onChanged: () -> Unit,
) {
    var running = false; private set
    var connected = false; protected set
    var host = ""; private set
    var pendingFp: String? = null; private set   // 初めてのPC。確認コードの照合待ち
    var mismatch = false; private set           // 覚えたPCと証明書が違った
    var lastError = ""; private set
    protected var ws: WebSocket? = null
    private var gen = 0
    @Volatile private var seenFp: String? = null

    private val retry = object : Runnable {
        override fun run() {
            if (running && !connected && ws == null && pendingFp == null) connect()
            if (running) handler.postDelayed(this, 3000)
        }
    }

    fun start(h: String) {
        stop()
        host = h.trim()
        running = true
        mismatch = false
        connect()
        handler.postDelayed(retry, 3000)
        onChanged()
    }

    fun stop() {
        running = false
        handler.removeCallbacks(retry)
        gen++
        ws?.close(1001, null)
        ws = null
        connected = false
        pendingFp = null
        onChanged()
    }

    /** 確認コードが一致したので、このPCを覚えて、つなぎ直す。 */
    fun trust() {
        val fp = pendingFp ?: return
        prefs.trust(host, fp)
        pendingFp = null
        if (running) { gen++; ws?.cancel(); ws = null; connect() }
        onChanged()
    }

    fun rejectPending() { pendingFp = null; stop() }

    private fun client(): OkHttpClient {
        val tm = object : X509TrustManager {
            override fun checkClientTrusted(chain: Array<out X509Certificate>, authType: String) {}
            override fun checkServerTrusted(chain: Array<out X509Certificate>, authType: String) {
                val fp = MessageDigest.getInstance("SHA-256").digest(chain[0].encoded)
                    .joinToString("") { "%02X".format(it) }
                seenFp = fp
                if (!prefs.isTrusted(fp)) throw CertificateException("まだ信頼していないPC")
            }
            override fun getAcceptedIssuers(): Array<X509Certificate> = arrayOf()
        }
        val ssl = SSLContext.getInstance("TLS").apply { init(null, arrayOf(tm), SecureRandom()) }
        val b = OkHttpClient.Builder()
            .sslSocketFactory(ssl.socketFactory, tm)
            .hostnameVerifier { _, _ -> true }     // 証明書の指紋で確かめるので、名前の確認はしない
            .connectTimeout(5, TimeUnit.SECONDS)
            .pingInterval(10, TimeUnit.SECONDS)    // 切れたことに早く気づくため
        wifi.network?.takeIf { wifi.covers(host) }?.let { b.socketFactory(it.socketFactory) }
        return b.build()
    }

    private fun connect() {
        if (host.isEmpty()) return
        val g = ++gen
        seenFp = null
        val req = try { Request.Builder().url("wss://$host:$port").build() } catch (e: Exception) {
            lastError = "アドレスが正しくありません"; onChanged(); return
        }
        ws = client().newWebSocket(req, object : WebSocketListener() {
            override fun onOpen(webSocket: WebSocket, response: Response) = handler.post {
                if (g != gen) return@post
                connected = true; mismatch = false; lastError = ""
                opened(webSocket)
                onChanged()
            }.let {}

            override fun onMessage(webSocket: WebSocket, text: String) = handler.post {
                if (g == gen) message(text)
            }.let {}

            override fun onMessage(webSocket: WebSocket, bytes: ByteString) {}

            override fun onClosed(webSocket: WebSocket, code: Int, reason: String) = handler.post {
                if (g == gen) dropped("PCが切断しました")
            }.let {}

            override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) = handler.post {
                if (g != gen) return@post
                val fp = seenFp
                if (fp != null && !prefs.isTrusted(fp)) {
                    if (prefs.pinned(host) == null) pendingFp = fp else mismatch = true
                }
                dropped(t.message ?: t.javaClass.simpleName)
            }.let {}
        })
        onChanged()
    }

    private fun dropped(why: String) {
        ws = null
        connected = false
        lastError = why
        droppedHook()
        onChanged()
    }

    protected open fun opened(w: WebSocket) {}
    protected open fun message(text: String) {}
    protected open fun droppedHook() {}
}

/**
 * 生データの中継(pc_receiver.py、ポート9750)。iPhone版 RelayClient.swift と同じ形式で送る:
 * 1バイトの種類(0x80 + 0x01=心電 / 0x02=動き / 0x03=5秒ごと) + 1バイトの識別子の長さ L + 識別子(製造番号) + BLEパケット。
 * PCにつながっていない間はためておき、PCが "pull" を送ってきたら古い順に全部送る。
 */
class RelayLink(handler: Handler, prefs: Prefs, wifi: WifiBinder, onChanged: () -> Unit) :
    WsLink(9750, handler, prefs, wifi, onChanged) {
    private val maxBuffer = 400_000          // 約1時間以上ぶん
    private val buffer = ArrayDeque<ByteArray>()
    private var flushing = false
    var sentCount = 0; private set
    val bufferedCount get() = buffer.size

    override fun opened(w: WebSocket) { w.send("hello buffered=${buffer.size}") }

    override fun message(text: String) { if (text.startsWith("pull")) flush() }

    override fun droppedHook() { flushing = false }

    fun send(kind: Int, device: String, packet: ByteArray) {
        val id = device.toByteArray(Charsets.UTF_8).let { if (it.size > 255) it.copyOf(255) else it }
        val m = ByteArray(2 + id.size + packet.size)
        m[0] = (0x80 or kind).toByte(); m[1] = id.size.toByte()
        id.copyInto(m, 2); packet.copyInto(m, 2 + id.size)
        val w = ws
        if (connected && !flushing && w != null) {
            if (w.send(m.toByteString())) sentCount++ else keep(m)
        } else {
            keep(m)
        }
    }

    private fun keep(m: ByteArray) {
        buffer.addLast(m)
        while (buffer.size > maxBuffer) buffer.removeFirst()
    }

    private val pump = object : Runnable {
        override fun run() {
            val w = ws
            if (!connected || w == null) { flushing = false; return }
            while (buffer.isNotEmpty() && w.queueSize() < 256 * 1024) {
                val m = buffer.removeFirst()
                if (!w.send(m.toByteString())) { buffer.addFirst(m); flushing = false; return }
                sentCount++
            }
            if (buffer.isEmpty()) { flushing = false; onChanged() } else handler.postDelayed(this, 20)
        }
    }

    /** ためた分を古い順に全部送る。その間に来た新しいパケットは後ろに並べて順序を保つ。 */
    private fun flush() {
        if (flushing || !connected) return
        flushing = true
        handler.post(pump)
    }
}

/** 解析結果の表示(pc_monitor.py、ポート9751)。1秒に1回、心電計ごとにJSONを1つ送る。 */
class MirrorLink(
    handler: Handler, prefs: Prefs, wifi: WifiBinder, onChanged: () -> Unit, private val onOpen: () -> Unit,
    private val onCommand: (JSONObject) -> Unit, private val label: () -> String,
) : WsLink(9751, handler, prefs, wifi, onChanged) {
    override fun opened(w: WebSocket) {
        // 心電計がまだ無くても、PCにこのスマホの空の枠が出るよう、名前だけ先に知らせる(iPhone版と同じ)
        w.send(JSONObject().put("name", label()).put("hello", true).toString())
        onOpen()
    }
    /** PCからの指示(暗号化され、確認コードで照合したPCからだけ届く)。{"cmd": "detect", "device": 製造番号, "detect": {...}} の形。 */
    override fun message(text: String) {
        val o = try { JSONObject(text) } catch (_: Exception) { return }
        onCommand(o)
    }
    fun send(text: String) { if (connected) ws?.send(text) }
}

data class FoundPC(val ip: String, val name: String)

/** 同じWi-Fi内で、受信プログラムを動かしているPCを探す(Bonjour、_btrelay._tcp)。 */
class PcFinder(ctx: Context, private val handler: Handler, private val onChanged: () -> Unit) {
    private val nsd = ctx.getSystemService(Context.NSD_SERVICE) as NsdManager
    val pcs = ArrayList<FoundPC>()
    var searching = false; private set
    private val queue = ArrayDeque<NsdServiceInfo>()
    private var resolving = false
    private var listener: NsdManager.DiscoveryListener? = null

    @Volatile private var usbScan = 0
    var usbSearching = false; private set

    fun search() {
        stop()
        pcs.clear()
        scanUsb()
        val l = object : NsdManager.DiscoveryListener {
            override fun onStartDiscoveryFailed(t: String, e: Int) { handler.post { searching = false; onChanged() } }
            override fun onStopDiscoveryFailed(t: String, e: Int) {}
            override fun onDiscoveryStarted(t: String) { handler.post { searching = true; onChanged() } }
            override fun onDiscoveryStopped(t: String) { handler.post { searching = false; onChanged() } }
            override fun onServiceFound(s: NsdServiceInfo) { handler.post { queue.addLast(s); resolveNext() } }
            override fun onServiceLost(s: NsdServiceInfo) {}
        }
        listener = l
        try { nsd.discoverServices("_btrelay._tcp", NsdManager.PROTOCOL_DNS_SD, l) } catch (_: Exception) {}
        handler.postDelayed({ if (listener === l) stop() }, 30_000)
    }

    fun stop() {
        listener?.let { try { nsd.stopServiceDiscovery(it) } catch (_: Exception) {} }
        listener = null
        searching = false
        onChanged()
    }

    /**
     * USBテザリングの先にいるPCを探す。Bonjour はUSBの先には届かないことがあるので、
     * テザリングのネットワーク(192.168.42.x など、最大254台)のPCに、表示のポート9751でつながるか順に試す。
     */
    private fun scanUsb() {
        val (me, prefix) = UsbTether.address() ?: return
        val g = ++usbScan
        usbSearching = true
        onChanged()
        val mine = toInt(me)
        val base = mine and (-1 shl (32 - maxOf(prefix, 24)))
        val pool = Executors.newFixedThreadPool(32)
        for (k in 1..254) {
            val ip = base or k
            if (ip == mine) continue
            val text = "${ip ushr 24 and 255}.${ip ushr 16 and 255}.${ip ushr 8 and 255}.${ip and 255}"
            pool.execute {
                if (usbScan != g) return@execute
                val ok = try { Socket().use { it.connect(InetSocketAddress(text, 9751), 400) }; true } catch (_: Exception) { false }
                if (ok) handler.post { if (pcs.none { it.ip == text }) { pcs.add(FoundPC(text, "USBでつないだPC")); onChanged() } }
            }
        }
        pool.shutdown()
        Thread {
            try { pool.awaitTermination(30, java.util.concurrent.TimeUnit.SECONDS) } catch (_: Exception) {}
            handler.post { if (usbScan == g) { usbSearching = false; onChanged() } }
        }.start()
    }

    /** 名前からIPv4アドレスを調べる(Android 13 以前は同時に1つしか調べられないので、順に)。 */
    @Suppress("DEPRECATION")
    private fun resolveNext() {
        if (resolving) return
        val s = queue.removeFirstOrNull() ?: return
        resolving = true
        try {
            nsd.resolveService(s, object : NsdManager.ResolveListener {
                override fun onResolveFailed(si: NsdServiceInfo, e: Int) { handler.post { resolving = false; resolveNext() } }
                override fun onServiceResolved(si: NsdServiceInfo) {
                    handler.post {
                        val h = si.host
                        if (h is Inet4Address) {
                            val ip = h.hostAddress ?: ""
                            val name = si.serviceName.removeSuffix(" monitor")
                            if (ip.isNotEmpty() && pcs.none { it.ip == ip }) pcs.add(FoundPC(ip, name))
                        }
                        resolving = false
                        onChanged()
                        resolveNext()
                    }
                }
            })
        } catch (_: Exception) { resolving = false }
    }
}
