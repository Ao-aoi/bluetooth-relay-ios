package ecgcore

import kotlin.math.exp
import kotlin.math.ln
import kotlin.math.sqrt

// RiR / ΣRiR / La を計算する解析部。
// 基準プログラム Uef190901 (Copyright (c) 2019 Yoshihito Sawaguchi) を、iPhone版 RiRFilters.swift から
// 式を変えずにKotlinへ書き写したもの。式を変更しないこと。

object RiRConst {
    const val FILT_ORD = 4
    const val MAX_HR = 230.0
    const val NG_SPAN = 0.8

    val lfPoles = listOf(Complex(-0.363526, 0.745429), Complex(-0.363526, -0.745429),
        Complex(-0.125191, 0.256712), Complex(-0.125191, -0.256712))
    val lfGains = listOf(Complex(0.085964, -0.383970), Complex(0.085964, 0.383970),
        Complex(-0.085964, 0.104747), Complex(-0.085964, -0.104747))
    val hfPoles = listOf(Complex(-0.754108, 2.107200), Complex(-0.754108, -2.107200),
        Complex(-0.356612, 0.996479), Complex(-0.356612, -0.996479))
    val hfGains = listOf(Complex(0.170497, -0.775944), Complex(0.170497, 0.775944),
        Complex(-0.170497, 0.334776), Complex(-0.170497, -0.334776))
    val vfPoles = listOf(Complex(-1.777153, 5.331460), Complex(-1.777153, -5.331460),
        Complex(-0.888577, 2.665730), Complex(-0.888577, -2.665730))
    val vfGains = listOf(Complex(0.390107, -1.820498), Complex(0.390107, 1.820498),
        Complex(-0.390107, 0.845231), Complex(-0.390107, -0.845231))
}

/** 不等間隔のRRI系列にそのまま掛けられる帯域フィルタ(複素極のフィルタバンク)。 */
class UnevenFilter(
    private val poles: List<Complex>, private val gains: List<Complex>,
    t0: Double, u0: Double, private val ngSpan: Double = RiRConst.NG_SPAN,
) {
    private var prevU = u0
    private var prevT = t0
    var y = 0.0
        private set
    private val g0 = Array(RiRConst.FILT_ORD) { -(gains[it] / poles[it]) }
    private val x = Array(RiRConst.FILT_ORD) { g0[it] * u0 }

    fun filter(t: Double, u: Double) {
        val p = poles
        val g = gains
        val T = t - prevT
        val one = Complex(1.0, 0.0)
        if ((T - (u / 1000.0)) > ngSpan) {
            for (k in 0 until RiRConst.FILT_ORD) {
                val ad = Complex.exp(p[k] * T)
                val bd = (one - ad) * g0[k]
                val scaled = ad * x[k] / prevU
                x[k] = (scaled + bd) * u
            }
            y = -1.0
        } else {
            val du = u - prevU
            for (k in 0 until RiRConst.FILT_ORD) {
                val ad = Complex.exp(p[k] * T)
                val bd = (one - ad) * g0[k]
                val term1 = ad * x[k]
                val term2 = bd * prevU
                val term3 = (bd / T - g[k]) / p[k] * du
                x[k] = term1 + term2 + term3
            }
            var s = Complex.ZERO
            for (k in 0 until RiRConst.FILT_ORD) s = s + x[k]
            y = s.re * s.re
        }
        prevT = t
        prevU = u
    }
}

/** 帯域パワーの移動平均(intSpan 秒)。有効な拍が validSpan 秒ぶん溜まるまで power は -1。 */
class MovAveFilter(
    t0: Double, y0: Double, rri0: Double, private val intSpan: Double, private val validSpan: Double,
    maxHR: Double = RiRConst.MAX_HR,
) {
    private val buflen = (intSpan * maxHR / 20).toInt()
    private val buf = Array(buflen) { DoubleArray(3) }
    private var idx = 1
    private var kmin = 0
    private var itgr = y0 * rri0
    var sumt = rri0
        private set
    var power = -1.0
        private set

    init { buf[0] = doubleArrayOf(t0, y0, rri0) }

    fun filter(t: Double, y: Double, rri: Double) {
        buf[idx] = doubleArrayOf(t, y, rri)
        itgr += (y * rri)
        sumt += rri
        var span = t - buf[kmin][0]
        while (span > intSpan) {
            val newkmin = (kmin + 1) % buflen
            val deltaT = buf[newkmin][0] - buf[kmin][0]
            itgr -= buf[kmin][1] * buf[kmin][2]
            sumt -= buf[kmin][2]
            span -= deltaT
            kmin = newkmin
        }
        idx = (idx + 1) % buflen
        power = if (sumt > (validSpan * 1000)) itgr / sumt else -1.0
    }
}

/** ΣRiR と疲労度 La の推定。 */
class FatigueEstimator(private val hr0: Double, private val sumrirSpan: Double, maxHR: Double = RiRConst.MAX_HR) {
    private val rbuflen = (sumrirSpan * maxHR / 20).toInt()
    var tRecv = 0.0
        private set
    private val buf = Array(rbuflen) { DoubleArray(2) }
    private var idx = 0
    private var kmin = 0
    var sumrir = 0.0
        private set
    var dHR = 0.0
        private set
    var La = 0.0
        private set
    private var sumrdh = 0.0
    private var prevT = -1.0
    private var prevU = 0.0
    private var seeded = false

    fun estimate(t: Double, y: Double, rri: Double) {
        buf[idx] = doubleArrayOf(t, y)
        if (seeded) {
            val prevIdx = (idx - 1 + rbuflen) % rbuflen
            val deltaT = t - buf[prevIdx][0]
            sumrir += (buf[prevIdx][1] + y) * deltaT / 2.0
        } else {
            seeded = true
        }
        idx = (idx + 1) % rbuflen
        var span = t - buf[kmin][0]
        while (span > sumrirSpan) {
            val newkmin = (kmin + 1) % rbuflen
            val deltaT = buf[newkmin][0] - buf[kmin][0]
            if ((span - deltaT) < sumrirSpan) {
                val deltaY = buf[newkmin][1] - buf[kmin][1]
                val newDt = (span - sumrirSpan)
                val newy = (deltaY / deltaT) * newDt + buf[kmin][1]
                sumrir -= (buf[kmin][1] + newy) * newDt / 2.0
                buf[kmin] = doubleArrayOf(t - sumrirSpan, newy)
                break
            }
            sumrir -= (buf[kmin][1] + buf[newkmin][1]) * deltaT / 2.0
            span -= deltaT
            kmin = newkmin
        }
        dHR = ((60000 / rri) - hr0)
        if (y < 0.3) {
            prevT = -1.0
        } else {
            val rdh = dHR * y
            if (prevT > 0) {
                sumrdh += (prevU + rdh) * (t - prevT) / 2
                La = 18 - 14 * exp(-sumrdh / 50000)
                if (La > 4.0) tRecv = 62.2 - 41.2 * sqrt(ln(15.6 / (La - 2.4)))
            }
            prevT = t
            prevU = rdh
        }
    }
}

/** 1拍ぶんの解析結果。値が出ていない項目は null。 */
data class BeatResult(
    val timeS: Double,
    var sampleIndex: Int = 0,
    val rriMs: Double,
    val hrBpm: Double,
    val rir: Double? = null,
    val sumrir: Double? = null,
    val sumrirPerSpan: Double? = null,
    val dHR: Double,
    val La: Double? = null,
)

/** 1拍ずつ与えて RiR を計算する。 */
class RealtimeRiR(
    private val hr0: Double = 60.0, val validSpan: Double = 120.0, private val intSpan: Double = 180.0,
    private val sumrirSpan: Double = 120.0, private val ngSpan: Double = RiRConst.NG_SPAN,
    private val maxHR: Double = RiRConst.MAX_HR,
) {
    private enum class State { WAIT_FIRST_R, WAIT_FILTER_OUTPUT, WAIT_FIRST_RIR, OK }
    private var state = State.WAIT_FIRST_R
    var reseeds = 0
        private set
    private lateinit var ll: UnevenFilter
    private lateinit var hh: UnevenFilter
    private lateinit var vv: UnevenFilter
    private lateinit var lf: MovAveFilter
    private lateinit var hf: MovAveFilter
    private lateinit var vf: MovAveFilter
    private lateinit var fe: FatigueEstimator

    fun beat(rtime: Double, rri: Double): BeatResult? {
        if (state == State.WAIT_FIRST_R) {
            ll = UnevenFilter(RiRConst.lfPoles, RiRConst.lfGains, rtime, rri, ngSpan)
            hh = UnevenFilter(RiRConst.hfPoles, RiRConst.hfGains, rtime, rri, ngSpan)
            vv = UnevenFilter(RiRConst.vfPoles, RiRConst.vfGains, rtime, rri, ngSpan)
            state = State.WAIT_FILTER_OUTPUT
            return null
        }
        ll.filter(rtime, rri); hh.filter(rtime, rri); vv.filter(rtime, rri)
        if (ll.y < 0) { reseeds++; return null }
        if (state == State.WAIT_FILTER_OUTPUT) {
            lf = MovAveFilter(rtime, ll.y, rri, intSpan, validSpan, maxHR)
            hf = MovAveFilter(rtime, hh.y, rri, intSpan, validSpan, maxHR)
            vf = MovAveFilter(rtime, vv.y, rri, intSpan, validSpan, maxHR)
            state = State.WAIT_FIRST_RIR
            return null
        }
        lf.filter(rtime, ll.y, rri); hf.filter(rtime, hh.y, rri); vf.filter(rtime, vv.y, rri)
        val dhr = if (rri > 0) ((60000.0 / rri) - hr0) else 0.0
        val powerValid = !(lf.power < 0 || hf.power < 0 || vf.power < 0)
        val hr = if (rri > 0) 60000.0 / rri else 0.0
        if (!powerValid) return BeatResult(timeS = rtime, rriMs = rri, hrBpm = hr, dHR = dhr)
        val total = lf.power + hf.power + vf.power
        val rir = if (total != 0.0) vf.power / total else 0.0
        if (state == State.WAIT_FIRST_RIR) {
            fe = FatigueEstimator(hr0, sumrirSpan, maxHR)
            state = State.OK
        }
        fe.estimate(rtime, rir, rri)
        return BeatResult(timeS = rtime, rriMs = rri, hrBpm = hr, rir = rir, sumrir = fe.sumrir,
            sumrirPerSpan = fe.sumrir / sumrirSpan, dHR = dhr, La = fe.La)
    }

    /** 途切れずに有効な拍が続いた時間[秒]。validSpan に達すると RiR が出る。 */
    fun validSec(): Double {
        if (state == State.WAIT_FIRST_R || state == State.WAIT_FILTER_OUTPUT) return 0.0
        return lf.sumt / 1000.0
    }
}
