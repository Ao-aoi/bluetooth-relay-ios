package io.github.aoaoi.btrelay

import ecgcore.DetectSettings
import ecgcore.EcgPacket
import ecgcore.EcgSession
import ecgcore.GyroPacket
import ecgcore.RealtimeECG
import org.json.JSONArray
import org.json.JSONObject
import java.io.File

/**
 * 心電計1台ぶんの解析と記録(iPhone版 AnalysisModel.swift と同じ働き)。
 * 心電パケット5個(=1秒)ごとに画面用の値をまとめ、PCの pc_monitor へ解析結果を送る。
 * 「続きから」(開き直したときに前の記録を読み込む)は、Android版ではまだ作っていない。
 */
class DeviceAnalysis(private val settings: AnalysisSettings, folder: File, tag: String, private val prefs: Prefs) {
    var session = make(settings)
        private set
    val recorder = Recorder(folder, tag)

    /** R波の検出の設定(この心電計の分)。 */
    var detect = DetectSettings(); private set
    /** 「小さい波を除く」で捨てた山の数 */
    val droppedSmall get() = session.ecg.droppedSmall

    /**
     * PCへ送るときの心電計の識別子(製造番号。読めるまでは名前)。
     * 変わったら、その心電計で覚えているR波の検出の設定に切り替える(覚えていなければ今の設定を引き継ぐ)。
     */
    var deviceID = ""
        set(v) {
            if (v == field) return
            field = v
            val d = prefs.loadDetect(v)
            if (d != null) applyDetect(d) else if (!detect.isDefault) prefs.saveDetect(detect, v)
        }

    /** R波の検出の設定を変える。測定は続けたまま、この後に見つかるR波から効く(画面とPCの両方から呼ぶ)。変わったら true。 */
    fun setDetect(d: DetectSettings): Boolean {
        val c = d.clamped()
        if (c == detect) return false
        applyDetect(c)
        prefs.saveDetect(c, deviceID)
        return true
    }

    private fun applyDetect(d: DetectSettings) {
        detect = d
        session.ecg.detectSettings = d
    }

    var heartRate: Double? = null; private set
    var rir: Double? = null; private set
    var validSec = 0.0; private set
    var quality: Int? = null; private set
    var state = "不明"; private set
    var lostPackets = 0; private set
    var elapsed = 0.0; private set
    /** 短すぎて解析できなかった心電パケットの数(1回に送れる長さが足りず途中で切れたもの) */
    var badEcg = 0; private set

    private var sincePublish = 0
    /** 送った解析結果の通し番号。経路(Wi-Fi・Bluetooth)を切り替えたとき、PCが同じものを2回数えないように付ける */
    private val sid = java.util.UUID.randomUUID().toString().take(8)
    private var seq = 0
    private var mirrored = 0   // PCへ送り終えた拍の数
    private var waveSent = 0   // PCへ送り終えた心電図のサンプル(通し番号)

    private fun make(s: AnalysisSettings) =
        EcgSession(RealtimeECG(hr0 = s.hr0, validSpan = s.validSpan, intSpan = s.intSpan, sumrirSpan = s.sumrirSpan))

    val validSpan get() = settings.validSpan

    /** 心電計から届いたパケット(心電・動き)。記録ファイルに書き、解析に渡す。1秒たったら true。 */
    fun receive(kind: Int, data: ByteArray): Boolean {
        recorder.write(kind, data)
        if (kind == 0x01) {
            val p = EcgPacket.parse(data) ?: run { badEcg++; return false }
            session.onPacket(p)
            sincePublish++
            if (sincePublish >= 5) { publish(); return true }
        } else if (kind == 0x02) {
            GyroPacket.parse(data)?.let { session.onGyro(it) }
        }
        return false
    }

    private fun publish() {
        sincePublish = 0
        val e = session.ecg
        val last = e.beats.lastOrNull()
        heartRate = last?.hrBpm
        rir = last?.rir
        validSec = e.rir.validSec()
        quality = e.quality()?.level
        state = session.activity.state.label
        lostPackets = session.lost
        elapsed = e.n.toDouble() / e.fs
        recorder.flush()
    }

    /** PCの表示とつながった(つながり直した)。直近の拍と心電図をまとめて送り直す。 */
    fun mirrorOpened() {
        mirrored = maxOf(0, session.ecg.beats.size - 3600)
        waveSent = 0
    }

    /**
     * pc_monitor.py へ送る1件(iPhone版 sendMirror と同じ形)。前回送った後に増えた拍と心電図だけを付ける。
     */
    fun mirrorMessage(name: String): String {
        val e = session.ecg
        val beats = e.beats
        val from = minOf(mirrored, beats.size)
        val arr = JSONArray()
        for (i in from until beats.size) {
            val b = beats[i]
            arr.put(JSONArray().put(b.timeS).put(b.hrBpm).put(b.rir ?: JSONObject.NULL))
        }
        if (waveSent > e.n) waveSent = 0
        val waveStart = maxOf(waveSent, e.n - e.adc.size)
        val wave = JSONArray()
        val adc = e.adc
        for (i in adc.size - (e.n - waveStart) until adc.size) wave.put(adc[i].toInt())
        val peaks = JSONArray()
        for (p in e.kept.takeLast(20)) if (p >= e.n - 3 * e.fs) peaks.put(p)
        // R波と数えなかった山(PCの心電図に印を付ける。iPhone版と同じ形 [通し番号, 理由])
        val rejected = JSONArray()
        for ((g, why) in e.rejectedPeaks(e.n - 3 * e.fs)) rejected.put(JSONArray().put(g).put(why.key))
        val o = JSONObject()
            .put("name", name)
            .put("device", deviceID)
            .put("elapsed", elapsed)
            .put("hr", heartRate ?: JSONObject.NULL)
            .put("rir", rir ?: JSONObject.NULL)
            .put("validSec", validSec)
            .put("validSpan", settings.validSpan)
            .put("quality", quality ?: JSONObject.NULL)
            .put("state", state)
            .put("from", from)
            .put("beats", arr)
            .put("fs", e.fs)
            .put("waveStart", waveStart)
            .put("wave", wave)
            .put("peaks", peaks)
            .put("detect", DetectJson.of(detect, e.droppedSmall))
            .put("rejected", rejected)
            .put("sid", sid)
            .put("seq", ++seq)
        mirrored = beats.size
        waveSent = e.n
        return o.toString()
    }

    /** 画面に出す心電図(前処理後の直近5秒)とR波の位置。 */
    fun waveForScreen(): Pair<FloatArray, IntArray> {
        val e = session.ecg
        val f = e.f
        val len = minOf(f.size, 1250)
        val first = e.n - len
        val w = FloatArray(len) { f[f.size - len + it].toFloat() }
        val pk = e.kept.takeLast(40).map { it - first }.filter { it in 0 until len }.toIntArray()
        return w to pk
    }

    fun close() = recorder.close()
}
