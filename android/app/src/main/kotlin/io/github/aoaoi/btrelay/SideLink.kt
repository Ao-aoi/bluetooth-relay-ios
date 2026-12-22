package io.github.aoaoi.btrelay

import android.annotation.SuppressLint
import android.bluetooth.BluetoothAdapter
import android.bluetooth.BluetoothDevice
import android.bluetooth.BluetoothGatt
import android.bluetooth.BluetoothGattCharacteristic
import android.bluetooth.BluetoothGattDescriptor
import android.bluetooth.BluetoothGattServer
import android.bluetooth.BluetoothGattServerCallback
import android.bluetooth.BluetoothGattService
import android.bluetooth.BluetoothManager
import android.bluetooth.BluetoothProfile
import android.bluetooth.le.AdvertiseCallback
import android.bluetooth.le.AdvertiseData
import android.bluetooth.le.AdvertiseSettings
import android.content.Context
import android.os.Build
import android.os.Handler
import android.os.Looper
import android.os.ParcelUuid
import android.util.Base64
import org.json.JSONObject
import java.io.ByteArrayInputStream
import java.io.ByteArrayOutputStream
import java.math.BigInteger
import java.security.KeyFactory
import java.security.KeyPair
import java.security.KeyPairGenerator
import java.security.MessageDigest
import java.security.SecureRandom
import java.security.Signature
import java.security.cert.CertificateFactory
import java.security.interfaces.ECPublicKey
import java.security.spec.ECGenParameterSpec
import java.security.spec.ECPoint
import java.security.spec.ECPublicKeySpec
import java.util.UUID
import java.util.zip.Deflater
import java.util.zip.Inflater
import javax.crypto.Cipher
import javax.crypto.KeyAgreement
import javax.crypto.Mac
import javax.crypto.spec.GCMParameterSpec
import javax.crypto.spec.SecretKeySpec

/**
 * Wi-Fiでつながらないときの補助の経路の、暗号化の部分(iPhone版 SecureChannel.swift と同じ。PC側は side_link.py)。
 * 中身はWi-FiのTLSと同じPCの証明書で守る。
 * 1. つながると、スマホが一時的な鍵(ECDH P-256)と乱数を送る(hello)。
 * 2. PCは自分の一時的な鍵と証明書、それらへの署名を返す(auth)。
 * 3. 証明書の指紋が覚えたPCかを確かめ(初めてなら確認コードを出す)、署名を確かめる。
 * 4. 共通鍵(ECDH → HKDF-SHA256)を作り、以後のメッセージは AES-GCM で暗号化する。
 * メッセージは "J" + JSON(手順1・2)か、"E" + 番号(8バイト) + 暗号文(以後全部。中身は JSON を raw deflate で縮めたもの)。
 */
class SideCrypto {
    private val rnd = SecureRandom()
    private var nonce = ByteArray(0)
    private var eph: KeyPair? = null
    private var key: SecretKeySpec? = null
    private var sendCounter = 0L
    private var recvCounter = 0L
    val ready get() = key != null

    /** hello を作る(新しい一時的な鍵と乱数)。 */
    fun hello(name: String): ByteArray {
        nonce = ByteArray(16).also { rnd.nextBytes(it) }
        val g = KeyPairGenerator.getInstance("EC")
        g.initialize(ECGenParameterSpec("secp256r1"), rnd)
        val kp = g.generateKeyPair()
        eph = kp
        key = null
        sendCounter = 0; recvCounter = 0
        val o = JSONObject().put("type", "hello").put("v", 1).put("nonce", b64(nonce))
            .put("eph", b64(x963(kp.public as ECPublicKey))).put("name", name)
        return "J".toByteArray() + o.toString().toByteArray(Charsets.UTF_8)
    }

    fun reset() { key = null; eph = null }

    /** PCの auth を確かめる。署名が正しければ (指紋, PCの一時的な鍵) を返す。 */
    fun check(a: JSONObject): Pair<String, ByteArray>? {
        val kp = eph ?: return null
        return try {
            val der = unb64(a.getString("cert"))
            val pcEph = unb64(a.getString("eph"))
            val sig = unb64(a.getString("sig"))
            val fp = MessageDigest.getInstance("SHA-256").digest(der).joinToString("") { "%02X".format(it) }
            val cert = CertificateFactory.getInstance("X.509").generateCertificate(ByteArrayInputStream(der))
            // 署名: PCの証明書の鍵で、手順1・2のやりとりに署名してある(その場で作った署名なので、なりすましはできない)
            val v = Signature.getInstance("SHA256withECDSA")
            v.initVerify(cert.publicKey)
            v.update(INFO + nonce + x963(kp.public as ECPublicKey) + pcEph)
            if (v.verify(sig)) fp to pcEph else null
        } catch (_: Exception) { null }
    }

    /** 共通鍵を作る。 */
    fun finish(pcEph: ByteArray): Boolean {
        val kp = eph ?: return false
        return try {
            if (pcEph.size != 65 || pcEph[0].toInt() != 4) return false
            val params = (kp.public as ECPublicKey).params
            val pt = ECPoint(BigInteger(1, pcEph.copyOfRange(1, 33)), BigInteger(1, pcEph.copyOfRange(33, 65)))
            val pc = KeyFactory.getInstance("EC").generatePublic(ECPublicKeySpec(pt, params))
            val ka = KeyAgreement.getInstance("ECDH")
            ka.init(kp.private)
            ka.doPhase(pc, true)
            key = SecretKeySpec(hkdf(nonce, ka.generateSecret(), INFO, 32), "AES")
            true
        } catch (_: Exception) { false }
    }

    fun seal(text: String): ByteArray? {
        val k = key ?: return null
        sendCounter++
        val c = Cipher.getInstance("AES/GCM/NoPadding")
        c.init(Cipher.ENCRYPT_MODE, k, GCMParameterSpec(128, gcmNonce(TO_PC, sendCounter)))
        val body = c.doFinal(deflate(text.toByteArray(Charsets.UTF_8)))
        return "E".toByteArray() + be8(sendCounter) + body
    }

    /** PCからの暗号化されたメッセージを開く。開けない・古い番号なら null。 */
    fun open(m: ByteArray): JSONObject? {
        val k = key ?: return null
        if (m.size < 1 + 8 + 16) return null
        var n = 0L
        for (i in 1..8) n = (n shl 8) or (m[i].toLong() and 0xFF)
        if (n <= recvCounter) return null
        return try {
            val c = Cipher.getInstance("AES/GCM/NoPadding")
            c.init(Cipher.DECRYPT_MODE, k, GCMParameterSpec(128, gcmNonce(TO_PHONE, n)))
            val plain = c.doFinal(m, 9, m.size - 9)
            val o = JSONObject(String(inflate(plain), Charsets.UTF_8))
            recvCounter = n
            o
        } catch (_: Exception) { null }
    }

    companion object {
        val INFO = "btrelay-link-v1".toByteArray()
        const val TO_PC = 1
        const val TO_PHONE = 2

        fun b64(b: ByteArray): String = Base64.encodeToString(b, Base64.NO_WRAP)
        fun unb64(s: String): ByteArray = Base64.decode(s, Base64.DEFAULT)

        fun x963(k: ECPublicKey): ByteArray = byteArrayOf(4) + fixed(k.w.affineX) + fixed(k.w.affineY)

        private fun fixed(v: BigInteger): ByteArray {
            val b = v.toByteArray()
            return when {
                b.size == 32 -> b
                b.size > 32 -> b.copyOfRange(b.size - 32, b.size)
                else -> ByteArray(32 - b.size) + b
            }
        }

        private fun be8(n: Long) = ByteArray(8) { i -> (n ushr (56 - 8 * i)).toByte() }

        fun gcmNonce(direction: Int, n: Long) = byteArrayOf(direction.toByte(), 0, 0, 0) + be8(n)

        fun hkdf(salt: ByteArray, ikm: ByteArray, info: ByteArray, len: Int): ByteArray {
            val mac = Mac.getInstance("HmacSHA256")
            mac.init(SecretKeySpec(salt, "HmacSHA256"))
            val prk = mac.doFinal(ikm)
            mac.init(SecretKeySpec(prk, "HmacSHA256"))
            val out = ByteArrayOutputStream()
            var t = ByteArray(0)
            var i = 1
            while (out.size() < len) {
                mac.update(t); mac.update(info); mac.update(i.toByte())
                t = mac.doFinal()
                out.write(t)
                i++
            }
            return out.toByteArray().copyOf(len)
        }

        fun deflate(b: ByteArray): ByteArray {
            val d = Deflater(6, true)
            d.setInput(b); d.finish()
            val out = ByteArrayOutputStream()
            val buf = ByteArray(8192)
            while (!d.finished()) out.write(buf, 0, d.deflate(buf))
            d.end()
            return out.toByteArray()
        }

        fun inflate(b: ByteArray): ByteArray {
            val f = Inflater(true)
            f.setInput(b + byteArrayOf(0))   // nowrap では末尾に1バイト足す決まり
            val out = ByteArrayOutputStream()
            val buf = ByteArray(8192)
            while (!f.finished()) {
                val n = f.inflate(buf)
                if (n == 0 && (f.needsInput() || f.needsDictionary())) break
                out.write(buf, 0, n)
                if (out.size() > 4_000_000) break
            }
            f.end()
            return out.toByteArray()
        }
    }
}

/**
 * Wi-Fiでつながらないときに、PCへBluetoothで直接送る(iPhone版 BLELink.swift と同じ)。
 * このスマホが周辺機器になって知らせを出し、PCの pc_monitor が見つけてつなぎに来る(心電計とのつながりはそのまま)。
 * 周辺機器になれない機種もある(Android 5.x の一部)。そのときは unsupported に理由を入れる。
 */
@SuppressLint("MissingPermission")
class BleSideLink(
    private val ctx: Context,
    private val handler: Handler,
    private val prefs: Prefs,
    private val label: () -> String,
    private val onChanged: () -> Unit,
    private val onCommand: (JSONObject) -> Unit,
    private val onLinked: () -> Unit,
) {
    enum class State { OFF, UNAVAILABLE, WAITING, CHECKING, LINKED }

    var state = State.OFF; private set
    var unsupported = ""; private set
    var wanted = false; private set
    var pendingFp: String? = null; private set
    val linked get() = state == State.LINKED
    /** つながらないときに原因を見分けるための数(画面に出す) */
    var sentBytes = 0L; private set
    var gotChunks = 0; private set
    var gotMessages = 0; private set
    var problem = ""; private set

    private val manager = ctx.getSystemService(Context.BLUETOOTH_SERVICE) as BluetoothManager
    private val adapter: BluetoothAdapter? get() = manager.adapter
    private var server: BluetoothGattServer? = null
    private var dataChar: BluetoothGattCharacteristic? = null
    private var advertising = false
    private var central: BluetoothDevice? = null
    private var mtu = 23
    private var inbox: ByteArrayOutputStream? = null
    private val queue = ArrayDeque<ByteArray>()
    private var queued = 0
    private var sending = false
    private val crypto = SideCrypto()
    private var heldEph: ByteArray? = null
    private val rejected = HashSet<String>()
    private val prepared = HashMap<String, ByteArrayOutputStream>()   // 長い書き込み(分けて届く)をためる
    private var sendSeq = 0

    private fun set(s: State) { if (state != s) { state = s; onChanged() } }

    private fun onWork(block: () -> Unit) {
        if (Looper.myLooper() == handler.looper) block() else handler.post(block)
    }

    fun start() {
        if (wanted) return
        wanted = true
        set(State.WAITING)
        activate()
    }

    /** やめる。つながっていれば、PCに「別の経路に移った」と知らせてから切る。 */
    fun stop() {
        if (!wanted) return
        wanted = false
        if (linked) {
            send("{\"bye\":true}")
            handler.postDelayed({ if (!wanted) { deactivate(); endSession() } }, 1500)
        } else {
            deactivate(); endSession()
        }
    }

    fun forget() {
        rejected.clear()
        if (state == State.CHECKING || linked) {
            deactivate(); endSession()
            if (wanted) activate()
        }
    }

    // ---- 周辺機器として知らせを出す ----

    private fun activate() {
        val a = adapter
        if (a == null || !a.isEnabled) { set(State.UNAVAILABLE); handler.postDelayed({ if (wanted && server == null) activate() }, 5000); return }
        if (!a.isMultipleAdvertisementSupported || a.bluetoothLeAdvertiser == null) {
            unsupported = "この機種は周辺機器になれないため、Bluetoothで送れません"
            set(State.UNAVAILABLE)
            return
        }
        if (server == null) {
            val s = try { manager.openGattServer(ctx, callback) } catch (_: Exception) { null }
            if (s == null) { unsupported = "Bluetoothの待ち受けを始められませんでした"; set(State.UNAVAILABLE); return }
            server = s
            val data = BluetoothGattCharacteristic(DATA, BluetoothGattCharacteristic.PROPERTY_NOTIFY, BluetoothGattCharacteristic.PERMISSION_READ)
            data.addDescriptor(BluetoothGattDescriptor(CCCD,
                BluetoothGattDescriptor.PERMISSION_READ or BluetoothGattDescriptor.PERMISSION_WRITE))
            val cmd = BluetoothGattCharacteristic(CMD,
                BluetoothGattCharacteristic.PROPERTY_WRITE or BluetoothGattCharacteristic.PROPERTY_WRITE_NO_RESPONSE,
                BluetoothGattCharacteristic.PERMISSION_WRITE)
            val svc = BluetoothGattService(SERVICE, BluetoothGattService.SERVICE_TYPE_PRIMARY)
            svc.addCharacteristic(data); svc.addCharacteristic(cmd)
            dataChar = data
            if (!s.addService(svc)) { unsupported = "Bluetoothの待ち受けを始められませんでした"; set(State.UNAVAILABLE); return }
        }
        advertise()
    }

    private fun advertise() {
        val adv = adapter?.bluetoothLeAdvertiser ?: return
        if (advertising) return
        val settings = AdvertiseSettings.Builder()
            .setAdvertiseMode(AdvertiseSettings.ADVERTISE_MODE_LOW_LATENCY)
            .setTxPowerLevel(AdvertiseSettings.ADVERTISE_TX_POWER_HIGH)
            .setConnectable(true).setTimeout(0).build()
        // PCはサービスの番号で見つける(名前は入れない。端末名が長いと知らせに収まらないため)
        val data = AdvertiseData.Builder().addServiceUuid(ParcelUuid(SERVICE)).setIncludeDeviceName(false).build()
        try { adv.startAdvertising(settings, data, advCb); advertising = true } catch (_: Exception) { advertising = false }
    }

    private val advCb = object : AdvertiseCallback() {
        override fun onStartSuccess(s: AdvertiseSettings) { onWork { unsupported = ""; onChanged() } }
        override fun onStartFailure(errorCode: Int) = onWork {
            advertising = false
            unsupported = if (errorCode == ADVERTISE_FAILED_FEATURE_UNSUPPORTED) "この機種は周辺機器になれないため、Bluetoothで送れません"
                else "Bluetoothの知らせを出せませんでした(コード $errorCode)"
            set(State.UNAVAILABLE)
        }
    }

    private fun deactivate() {
        try { if (advertising) adapter?.bluetoothLeAdvertiser?.stopAdvertising(advCb) } catch (_: Exception) {}
        advertising = false
        central?.let { c -> try { server?.cancelConnection(c) } catch (_: Exception) {} }
        try { server?.close() } catch (_: Exception) {}
        server = null
        dataChar = null
        central = null
        flush()
    }

    private fun flush() { queue.clear(); queued = 0; sending = false }

    // ---- 手順 ----

    private fun beginSession() {
        sentBytes = 0; gotChunks = 0; gotMessages = 0; problem = ""
        heldEph = null
        if (pendingFp != null) pendingFp = null
        set(State.CHECKING)
        transmit(crypto.hello(label()))
    }

    private fun endSession() {
        crypto.reset()
        heldEph = null
        pendingFp = null
        handler.removeCallbacks(ping)
        set(if (wanted) State.WAITING else State.OFF)
    }

    private fun receive(m: ByteArray) {
        if (m.isEmpty()) return
        gotMessages++
        onChanged()
        val first = m[0].toInt().toChar()
        if (first == 'J') {
            if (crypto.ready) return
            val o = try { JSONObject(String(m, 1, m.size - 1, Charsets.UTF_8)) } catch (_: Exception) {
                problem = "PCの返事が読めませんでした(${m.size}バイト)"; onChanged(); return
            }
            if (o.optString("type") != "auth") return
            val (fp, pcEph) = crypto.check(o) ?: run { problem = "PCの名乗り(署名)を確かめられませんでした"; onChanged(); return }
            if (fp in rejected) return
            if (prefs.isTrusted(fp)) finish(pcEph) else { heldEph = pcEph; pendingFp = fp; onChanged() }
        } else if (first == 'E') {
            val o = crypto.open(m) ?: return
            if (o.has("ping")) return
            onCommand(o)
        }
    }

    /** 確認コードが一致した。 */
    fun trust() {
        val fp = pendingFp ?: return
        val e = heldEph ?: return
        prefs.trust("Bluetooth", fp)
        pendingFp = null; heldEph = null
        finish(e)
    }

    fun reject() {
        pendingFp?.let { rejected.add(it) }
        pendingFp = null; heldEph = null
        onChanged()
    }

    private fun finish(pcEph: ByteArray) {
        if (!crypto.finish(pcEph)) { problem = "共通鍵を作れませんでした"; onChanged(); return }
        set(State.LINKED)
        // 心電計が無くてもつながりが切れていないことをPCに知らせる(PCは20秒届かないと切る)
        handler.removeCallbacks(ping)
        send("{\"ping\":true}")
        handler.postDelayed(ping, 5000)
        onLinked()
    }

    private val ping = object : Runnable {
        override fun run() {
            if (!linked) return
            send("{\"ping\":true}")
            handler.postDelayed(this, 5000)
        }
    }

    fun send(text: String) { crypto.seal(text)?.let { transmit(it) } }

    // ---- 送る: 1回に送れる長さに分け、先頭1バイト(1=始まり 2=終わり)を付ける ----

    private fun transmit(m: ByteArray) {
        if (central == null) return
        val step = maxOf(19, mtu - 3 - 1)
        var i = 0
        do {
            val end = minOf(i + step, m.size)
            var flag = 0
            if (i == 0) flag = flag or 1
            if (end == m.size) flag = flag or 2
            val chunk = byteArrayOf(flag.toByte()) + m.copyOfRange(i, end)
            queue.addLast(chunk); queued += chunk.size
            i = end
        } while (i < m.size)
        if (queued > MAX_QUEUED) {
            // 送り切れていない。古い分を捨てる(PCは途中から届いた分を捨て、次の「始まり」から受け直す)
            while (queued > MAX_QUEUED / 2 && queue.isNotEmpty()) queued -= queue.removeFirst().size
        }
        pump()
    }

    /** 通知は1つずつ(送り終わりの知らせ onNotificationSent を待ってから次)。 */
    private fun pump() {
        if (sending) return
        val s = server ?: return
        val ch = dataChar ?: return
        val c = central ?: return
        val next = queue.firstOrNull() ?: return
        val ok = try {
            if (Build.VERSION.SDK_INT >= 33) {
                s.notifyCharacteristicChanged(c, ch, false, next) == BluetoothGatt.GATT_SUCCESS
            } else {
                @Suppress("DEPRECATION") run { ch.value = next; s.notifyCharacteristicChanged(c, ch, false) }
            }
        } catch (_: Exception) { false }
        if (ok) {
            queue.removeFirst(); queued -= next.size
            sentBytes += next.size
            sending = true
            // 送り終わりの知らせが来ない機種のため、少し待っても来なければ次へ(その後に別の通知を送っていれば何もしない)
            val mine = ++sendSeq
            handler.postDelayed({ if (sending && sendSeq == mine) { sending = false; pump() } }, 200)
        } else {
            handler.postDelayed({ pump() }, 20)
        }
    }

    // ---- GATT サーバーの返事(Bluetooth のスレッドに来るので、作業スレッドに移す) ----

    private val callback = object : BluetoothGattServerCallback() {
        override fun onConnectionStateChange(device: BluetoothDevice, status: Int, newState: Int) = onWork {
            if (newState != BluetoothProfile.STATE_CONNECTED && device.address == central?.address) {
                central = null
                flush()
                endSession()
            }
        }

        override fun onMtuChanged(device: BluetoothDevice, m: Int) = onWork {
            if (device.address == central?.address || central == null) mtu = m
        }

        override fun onNotificationSent(device: BluetoothDevice, status: Int) = onWork {
            sending = false
            pump()
        }

        override fun onDescriptorWriteRequest(
            device: BluetoothDevice, requestId: Int, descriptor: BluetoothGattDescriptor,
            preparedWrite: Boolean, responseNeeded: Boolean, offset: Int, value: ByteArray?,
        ) {
            if (responseNeeded) try { server?.sendResponse(device, requestId, BluetoothGatt.GATT_SUCCESS, offset, value) } catch (_: Exception) {}
            val v = value?.copyOf()
            onWork {
                if (descriptor.uuid != CCCD || descriptor.characteristic?.uuid != DATA || !wanted) return@onWork
                val on = v != null && v.isNotEmpty() && (v[0].toInt() and 1) != 0
                if (on) {
                    if (linked && central != null && central?.address != device.address) return@onWork   // 先につながったPCを優先する
                    central = device
                    inbox = null
                    flush()
                    beginSession()
                } else if (device.address == central?.address) {
                    central = null
                    flush()
                    endSession()
                }
            }
        }

        override fun onDescriptorReadRequest(device: BluetoothDevice, requestId: Int, offset: Int, descriptor: BluetoothGattDescriptor) {
            val v = if (device.address == central?.address) BluetoothGattDescriptor.ENABLE_NOTIFICATION_VALUE
                else BluetoothGattDescriptor.DISABLE_NOTIFICATION_VALUE
            try { server?.sendResponse(device, requestId, BluetoothGatt.GATT_SUCCESS, 0, v) } catch (_: Exception) {}
        }

        override fun onCharacteristicWriteRequest(
            device: BluetoothDevice, requestId: Int, ch: BluetoothGattCharacteristic,
            preparedWrite: Boolean, responseNeeded: Boolean, offset: Int, value: ByteArray?,
        ) {
            if (responseNeeded) try { server?.sendResponse(device, requestId, BluetoothGatt.GATT_SUCCESS, offset, value) } catch (_: Exception) {}
            val v = value?.copyOf() ?: return
            if (ch.uuid != CMD) return
            onWork {
                if (preparedWrite) {
                    // 1回に送れる長さより長い書き込みは、分けて届き、最後に「実行」が来る(onExecuteWrite)
                    val b = prepared.getOrPut(device.address) { ByteArrayOutputStream() }
                    if (offset == 0) b.reset()
                    b.write(v)
                } else {
                    written(device, v)
                }
            }
        }

        override fun onExecuteWrite(device: BluetoothDevice, requestId: Int, execute: Boolean) {
            try { server?.sendResponse(device, requestId, BluetoothGatt.GATT_SUCCESS, 0, null) } catch (_: Exception) {}
            onWork {
                val b = prepared.remove(device.address) ?: return@onWork
                if (execute) written(device, b.toByteArray())
            }
        }
    }

    /** PCからの書き込み1つ(先頭1バイト 1=始まり 2=終わり)。 */
    private fun written(device: BluetoothDevice, v: ByteArray) {
        if (device.address != central?.address || v.isEmpty()) return
        gotChunks++
        val flag = v[0].toInt()
        if (flag and 1 != 0) inbox = ByteArrayOutputStream()
        val box = inbox ?: return
        box.write(v, 1, v.size - 1)
        if (box.size() > 1_000_000) { inbox = null; return }
        if (flag and 2 != 0) { inbox = null; receive(box.toByteArray()) }
    }

    companion object {
        val SERVICE: UUID = UUID.fromString("8E3F1A00-5D6B-4C7E-9A21-6F0B2C4D7E01")
        val DATA: UUID = UUID.fromString("8E3F1A01-5D6B-4C7E-9A21-6F0B2C4D7E01")   // スマホ → PC(通知)
        val CMD: UUID = UUID.fromString("8E3F1A02-5D6B-4C7E-9A21-6F0B2C4D7E01")    // PC → スマホ(書き込み)
        val CCCD: UUID = UUID.fromString("00002902-0000-1000-8000-00805f9b34fb")
        const val MAX_QUEUED = 400_000
    }
}
