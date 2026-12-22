package ecgcore

import kotlin.math.abs

/** R波検出の後始末(偽の拍の除去、異常なRRIの補正)。iPhone版 BeatCleaning.swift の書き写し。 */
object BeatCleaning {
    private const val ADC_MAX = 0x3FFF

    /** ①記録値が下限/上限に張り付いた区間と、その直後 margin 点を true にする。 */
    fun clipDropoutMask(adc: DoubleArray, margin: Int): BooleanArray {
        val rail = BooleanArray(adc.size) { adc[it] <= 1 || adc[it] >= (ADC_MAX - 1).toDouble() }
        if (!rail.contains(true) || margin <= 0) return rail
        val out = BooleanArray(rail.size)
        var lastRail = -1 - margin - 1
        for (i in rail.indices) {
            if (rail[i]) lastRail = i
            out[i] = (i - lastRail) <= margin
        }
        return out
    }

    /** ②直前の拍との間隔が短すぎる偽ピークを除く(振幅の小さい方を除く)。 */
    fun sanitizeCausal(
        pk: List<Int>, amp: Map<Int, Double>, fs: Int, maxRemoved: Int,
        emaAlpha: Double = 0.15, minRRSec: Double = 60.0 / RiRConst.MAX_HR,
    ): List<Int> {
        val kept = arrayListOf(pk[0])
        var ema: Double? = null
        var removed = 0
        for (p0 in pk.drop(1)) {
            var p: Int? = p0
            var rrNew: Double
            while (true) {
                rrNew = (p0 - kept[kept.size - 1]).toDouble() / fs
                if (ema == null) ema = rrNew
                val tooShort = rrNew < maxOf(minRRSec, 0.55 * ema!!)
                if (!(tooShort && removed < maxRemoved && kept.size >= 2)) break
                if (amp[kept[kept.size - 1]]!! < amp[p0]!!) {
                    kept.removeAt(kept.size - 1)
                    removed++
                    continue
                } else {
                    p = null
                    removed++
                    break
                }
            }
            if (p != null) {
                ema = (1 - emaAlpha) * ema!! + emaAlpha * ((p - kept[kept.size - 1]).toDouble() / fs)
                kept.add(p)
            } else {
                ema = (1 - emaAlpha) * ema!! + emaAlpha * rrNew
            }
        }
        return kept
    }

    /** 異常と判定した拍を、前後の正常拍のRRIから時刻基準の直線で埋める。片側に正常拍が無い拍は NaN。 */
    internal fun fillLinear(rri: DoubleArray, t: DoubleArray, fixed: BooleanArray): DoubleArray {
        val out = rri.copyOf()
        val n = rri.size
        var j = 0
        while (j < n) {
            if (!fixed[j]) { j++; continue }
            var k = j
            while (k < n && fixed[k]) k++
            val hasPrev = j > 0
            val hasNext = k < n
            if (hasPrev && hasNext) {
                val t0 = t[j - 1]; val t1 = t[k]
                val y0 = rri[j - 1]; val y1 = rri[k]
                for (m in j until k) {
                    out[m] = if (t1 > t0) y0 + (y1 - y0) * (t[m] - t0) / (t1 - t0) else 0.5 * (y0 + y1)
                }
            } else {
                for (m in j until k) out[m] = Double.NaN
            }
            j = k
        }
        return out
    }

    /** ③異常なRRIの補正(逐次処理、線形補間)。 */
    fun repairCausal(
        rri: DoubleArray, sampleIndex: DoubleArray, win: Int = 10,
        low: Double = 0.6, high: Double = 1.5, zThresh: Double = 6.0, minScaleMs: Double = 8.0,
    ): DoubleArray {
        val n = rri.size
        if (n < win + 1) return rri
        val fixed = BooleanArray(n)
        for (j in 0 until n) {
            val a = maxOf(0, j - win)
            val window = rri.copyOfRange(a, j + 1)
            val med = median(window)
            val madScale = median(DoubleArray(window.size) { abs(window[it] - med) }) * 1.4826
            val scale = maxOf(madScale, minScaleMs)
            val ratioBad = med > 0 && (rri[j] < low * med || rri[j] > high * med)
            val zBad = abs(rri[j] - med) > zThresh * scale
            if (ratioBad || zBad) fixed[j] = true
        }
        if (!fixed.contains(true)) return rri
        return fillLinear(rri, sampleIndex, fixed)
    }
}
