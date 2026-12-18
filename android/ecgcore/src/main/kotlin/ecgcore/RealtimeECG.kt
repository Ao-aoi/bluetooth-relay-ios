package ecgcore

import kotlin.math.PI
import kotlin.math.abs
import kotlin.math.cos
import kotlin.math.round
import kotlin.math.sin
import kotlin.math.sqrt

/**
 * R波の検出の設定。T波やU波をR波と取り違えるときに、見ながら変えられる。
 * 既定値は、設定が無かったころの検出と同じ結果になる値。iPhone版 DetectSettings の書き写し。
 */
data class DetectSettings(
    /** R波どうしの最短の間隔[秒]。これより近い山は数えない。既定は心拍数230bpm相当(約0.26秒)。 */
    val minRRSec: Double = DEFAULT_MIN_RR_SEC,
    /** しきい値。前処理後の波形のばらつき(中央絶対偏差)の何倍突き出た山をR波の候補にするか。 */
    val threshold: Double = 4.0,
    val polarity: Polarity = Polarity.UP,
    /** 直近のR波の振幅(中央値)に対して、これより小さい山は捨てる割合。0なら使わない。 */
    val ampGate: Double = 0.0,
) {
    /** R波の向き。電極の付け方でR波が下向きになることがある。 */
    enum class Polarity(val key: String) { UP("up"), DOWN("down"), BOTH("both") }

    /** 変えられる範囲に収める(PCから届いた値にも使う)。 */
    fun clamped() = DetectSettings(
        minRRSec.coerceIn(0.2, 0.6), threshold.coerceIn(1.5, 15.0), polarity, ampGate.coerceIn(0.0, 0.9),
    )

    val isDefault: Boolean get() = this == DetectSettings()
    /** この間隔で数えられる最大の心拍数[bpm] */
    val maxHR: Double get() = 60.0 / minRRSec

    companion object {
        val DEFAULT_MIN_RR_SEC = 60.0 / RiRConst.MAX_HR
    }
}

/**
 * 250Hzの心電図(記録値)を少しずつ受け取り、R波検出 → RRIの補正 → RiR まで計算する。
 * iPhone版 RealtimeECG.swift(元は Python版 realtime/pipeline.py)の書き写し。
 */
class RealtimeECG(
    val fs: Int = 250, hr0: Double = 60.0, validSpan: Double = 120.0, intSpan: Double = 180.0,
    sumrirSpan: Double = 120.0, winSec: Double = 10.0, lookaheadSec: Double = 0.6,
    private val tailBeats: Int = 300, detect: DetectSettings = DetectSettings(),
) {
    /** R波の検出の設定。途中で変えると、その後に確定するR波から効く。 */
    @Volatile var detectSettings: DetectSettings = detect
    private val win = (winSec * fs).toInt()
    private val lookahead = (lookaheadSec * fs).toInt()
    private var m = DoubleArray(0)
    private var maHist = DoubleArray(4)
    /** これまでに受け取ったサンプル数 */
    var n = 0
        private set
    /** 直近 win のフィルタ後の波形 */
    var f = DoubleArray(0)
        private set
    /** 直近 win の記録値 */
    var adc = DoubleArray(0)
        private set
    private var fOff = 0
    private var lastConf = -1_000_000_000
    private val cand = ArrayList<Int>()
    private val amp = HashMap<Int, Double>()
    /** ②の後に残ったピーク(通し番号) */
    var kept: List<Int> = emptyList()
        private set
    private var committedSample = -1
    val rir = RealtimeRiR(hr0, validSpan, intSpan, sumrirSpan)
    val beats = ArrayList<BeatResult>()
    var droppedClip = 0
        private set
    /** 小さすぎて捨てた山(ampGate) */
    var droppedSmall = 0
        private set
    private var lastGated = -1_000_000_000
    private val gatedPeaks = ArrayList<Int>()   // 「小さい波を除く」で捨てた山の通し番号(直近の分)
    var gaps = 0
        private set
    var lostSamples = 0
        private set

    private fun tail(a: DoubleArray, b: DoubleArray, keep: Int): DoubleArray {
        val total = a.size + b.size
        if (total <= keep) return a + b
        val out = DoubleArray(keep)
        val drop = total - keep
        var k = 0
        for (i in drop until a.size) out[k++] = a[i]
        val bStart = maxOf(0, drop - a.size)
        for (i in bStart until b.size) out[k++] = b[i]
        return out
    }

    /** 受け取ったサンプル(uint16。下位14bitが心電図)を足して、解析を進める。 */
    fun push(raw: IntArray) {
        if (raw.isEmpty()) return
        val a = DoubleArray(raw.size) { (raw[it] and 0x3FFF).toDouble() }
        if (n == 0) maHist = DoubleArray(4) { a[0] - 8192 }
        val x = DoubleArray(a.size) { a[it] - 8192.0 }
        val ext = maHist + x
        val ma = DoubleArray(x.size) { i -> (ext[i] + ext[i + 1] + ext[i + 2] + ext[i + 3] + ext[i + 4]) / 5 }
        maHist = ext.copyOfRange(ext.size - 4, ext.size)
        m = tail(m, ma, win)
        adc = tail(adc, a, win)
        f = if (m.size > 60) BandPass.filtfilt(m) else m.copyOf()
        n += ma.size
        fOff = n - f.size
        detect()
    }

    /** 受信の欠落。0.5秒以内は直前の値で埋める。それより長いときは波形とピークを捨てて検出をやり直す。 */
    fun gap(missing: Int) {
        if (missing <= 0) return
        gaps++
        if (missing <= (0.5 * fs).toInt()) {
            val last = if (adc.isNotEmpty()) adc[adc.size - 1] else 8192.0
            push(IntArray(missing) { last.toInt() })
            return
        }
        n += missing
        m = DoubleArray(0); f = DoubleArray(0); adc = DoubleArray(0)
        fOff = n
        maHist = DoubleArray(4) { maHist[3] }
        lastConf = -1_000_000_000
        lastGated = -1_000_000_000
        gatedPeaks.clear()
        cand.clear(); kept = emptyList(); amp.clear()
        lostSamples += missing
    }

    private fun detect() {
        if (f.size < fs * 3) return
        val med = median(f)
        var mad = median(DoubleArray(f.size) { abs(f[it] - med) })
        if (mad == 0.0) mad = 1.0
        val ds = detectSettings
        val sig = detectionSignal(ds.polarity, med)
        val dist = (fs * ds.minRRSec).toInt()
        val pk = findPeaks(sig, dist, mad * ds.threshold)
        val mask = BeatCleaning.clipDropoutMask(adc, round(0.15 * fs).toInt())
        var new = false
        for (p in pk) {
            val g = p + fOff
            if (g > n - 1 - lookahead) continue
            if (g - lastConf < dist) continue
            if (ds.ampGate > 0) {
                // 直近のR波より小さすぎる山(T波・U波など)は、R波として数えない。
                // 基準は直近8個の山のうち大きい方の半分の中央値
                val ref = cand.takeLast(8).mapNotNull { amp[it] }.sorted()
                if (ref.size >= 4 && abs(f[p]) < ds.ampGate * median(ref.subList(ref.size / 2, ref.size).toDoubleArray())) {
                    if (g > lastGated) {
                        lastGated = g
                        droppedSmall++
                        gatedPeaks.add(g)
                        if (gatedPeaks.size > 64) gatedPeaks.subList(0, gatedPeaks.size - 64).clear()
                    }
                    continue
                }
            }
            lastConf = g
            if (mask[p]) { droppedClip++; continue }
            cand.add(g)
            amp[g] = abs(f[p])
            new = true
        }
        if (new) afterNewPeak()
    }

    /** R波を探す波形。向きの設定に合わせて、前処理後の波形を裏返したり、振れの大きさにしたりする。 */
    private fun detectionSignal(p: DetectSettings.Polarity, med: Double): DoubleArray = when (p) {
        DetectSettings.Polarity.UP -> f
        DetectSettings.Polarity.DOWN -> DoubleArray(f.size) { -f[it] }
        DetectSettings.Polarity.BOTH -> DoubleArray(f.size) { abs(f[it] - med) }
    }

    /**
     * 通し番号 since 以降で、R波として数えなかった山とその理由。確定した範囲(末尾 lookahead より前)だけ。
     * 表示のための診断で、検出の結果は変えない。iPhone版 rejectedPeaks の書き写し。
     */
    fun rejectedPeaks(since: Int): List<Pair<Int, RejectReason>> {
        if (f.size < fs * 3) return emptyList()
        val ds = detectSettings
        val med = median(f)
        var mad = median(DoubleArray(f.size) { abs(f[it] - med) })
        if (mad == 0.0) mad = 1.0
        val sig = detectionSignal(ds.polarity, med)
        val lo = maxOf(since, fOff)
        val hi = n - 1 - lookahead
        if (lo > hi) return emptyList()
        val d = maxOf(1, fs / 5)
        val strong = findPeaks(sig, d, mad * ds.threshold).map { it + fOff }
        val weak = findPeaks(sig, d, mad * ds.threshold * 0.5)
        fun near(list: List<Int>, g: Int) = list.any { abs(it - g) <= 3 }
        val accepted = kept.filter { it >= lo - 5 }
        val ref = accepted.takeLast(8).mapNotNull { amp[it] }
        val big = if (ref.isEmpty()) 0.0 else 0.5 * median(ref)
        val out = ArrayList<Pair<Int, RejectReason>>()
        for (p in weak) {
            val g = p + fOff
            if (g < lo || g > hi || near(accepted, g)) continue
            when {
                near(gatedPeaks, g) -> out.add(g to RejectReason.SMALL)
                near(strong, g) -> out.add(g to RejectReason.INTERVAL)
                abs(f[p]) >= big && big > 0 -> out.add(g to RejectReason.THRESHOLD)
            }
        }
        return out
    }

    private fun afterNewPeak() {
        val n0 = cand.size
        kept = if (n0 < 6) ArrayList(cand)
        else BeatCleaning.sanitizeCausal(cand, amp, fs, maxOf(1, (n0 * 0.12).toInt()), minRRSec = detectSettings.minRRSec)
        val k = kept
        if (k.size < 2) return
        val lo = maxOf(0, k.size - tailBeats - 1)
        val kt = DoubleArray(k.size - lo) { k[lo + it].toDouble() }
        val s = DoubleArray(kt.size - 1) { kt[it + 1] }
        val r0 = DoubleArray(kt.size - 1) { (kt[it + 1] - kt[it]) / fs * 1000.0 }
        val r = BeatCleaning.repairCausal(r0, s)
        val cnt = r.size
        var limit = cnt - 1
        if (cnt > 0 && r[cnt - 1].isNaN()) {
            var ps = cnt - 1
            while (ps > 0 && r[ps - 1].isNaN()) ps--
            limit = minOf(limit, ps)
        }
        if (limit <= 0) return
        for (i in 0 until limit) {
            if (s[i].toInt() <= committedSample) continue
            committedSample = s[i].toInt()
            if (r[i].isNaN()) continue
            val out = rir.beat(s[i] / fs, r[i])
            if (out != null) {
                out.sampleIndex = s[i].toInt()
                beats.add(out)
            }
        }
    }

    /** 直近の信号品質。データが足りないうちは null。 */
    fun quality(): SignalQuality? {
        if (adc.size < 1000 || f.size < 500) return null
        val a = adc.copyOfRange(adc.size - 1000, adc.size)
        val mean = a.sum() / 1000
        var re = 0.0; var im = 0.0; var hsum = 0.0
        for (i in 0 until 1000) {
            val h = 0.5 - 0.5 * cos(2 * PI * i / 999)
            val v = (a[i] - mean) * h
            val ang = 2 * PI * 200 * i / 1000
            re += v * cos(ang)
            im -= v * sin(ang)
            hsum += h
        }
        val mains = 2 * sqrt(re * re + im * im) / hsum
        val ft = f.copyOfRange(f.size - 1000, f.size)
        val fm = median(ft)
        val noise = median(DoubleArray(ft.size) { abs(ft[it] - fm) })
        val recent = kept.takeLast(10).mapNotNull { amp[it] }
        val qrs = if (recent.isEmpty()) null else median(recent)
        val rail = a.count { it <= 1 || it >= 16382 }.toDouble() / 1000
        val level = if (mains < 20) 0 else if (mains < 200) 1 else 2
        return SignalQuality(mains, noise, qrs, rail, level)
    }
}

/** 信号品質(電極の接触の目安)。level: 0=良好 / 1=注意 / 2=不良 */
data class SignalQuality(val mains: Double, val noise: Double, val qrs: Double?, val rail: Double, val level: Int)

/** パケット単位の入口。本体時刻から欠落を見つけて RealtimeECG に伝え、状態も更新する。 */
class EcgSession(val ecg: RealtimeECG = RealtimeECG()) {
    val activity = ActivityEstimator()
    private var lastDevTime: Double? = null
    var packets = 0
        private set
    var lost = 0
        private set

    fun onPacket(p: EcgPacket) {
        val last = lastDevTime
        if (last != null) {
            var gap = p.seconds - last
            if (gap < -43200) gap += 86400.0
            if (gap <= 0.01) return
            val miss = round(gap / 0.2).toInt() - 1
            if (miss > 0) {
                lost += miss
                ecg.gap(50 * miss)
            }
        }
        lastDevTime = p.seconds
        ecg.push(p.samples)
        packets++
        activity.update(p.seconds, ecg.beats, ecg.n.toDouble() / ecg.fs, ecg.quality()?.level == 2)
    }

    fun onGyro(p: GyroPacket) = activity.addGyro(p.seconds, p.values)
}

/** R波として数えなかった山の理由(心電図に印を付けて、設定を変えたときに本物のR波を落としていないか見るため)。 */
enum class RejectReason(val key: String) {
    INTERVAL("interval"),    // 直前のR波に近すぎる(最短間隔、または間隔の短すぎる偽ピークの除去)
    SMALL("small"),          // 「小さい波を除く」で捨てた
    THRESHOLD("threshold"),  // しきい値に届かなかった(R波と同じくらいの大きさの山だけを挙げる)
}
