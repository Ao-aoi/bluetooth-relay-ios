package ecgcore

/** 中央値(偶数個のときは中央2つの平均)。空の配列には使わないこと。 */
fun median(v: DoubleArray): Double {
    val s = v.copyOf(); s.sort()
    val n = s.size
    return if (n % 2 == 1) s[n / 2] else (s[n / 2 - 1] + s[n / 2]) / 2
}

fun median(v: List<Double>): Double = median(v.toDoubleArray())

/**
 * 5〜25Hzの帯域通過フィルタ(バターワース3次、250Hz)。
 * 係数は scipy.signal.butter(3, [5/125, 25/125], btype="band", output="sos") の値(iPhone版と同じ)。
 */
object BandPass {
    private val sos = arrayOf(
        doubleArrayOf(0.010182576736436931, 0.020365153472873862, 0.010182576736436931, -1.5276383342122288, 0.5913983513994712),
        doubleArrayOf(1.0, 0.0, -1.0, -1.3805991856812434, 0.6709398694021094),
        doubleArrayOf(1.0, -2.0, 1.0, -1.895080792170117, 0.9118007928452695),
    )
    private val zi = arrayOf(
        doubleArrayOf(0.6286238217332516, -0.3676064741819706),
        doubleArrayOf(-0.6388063984696887, -0.6388063984696887),
        doubleArrayOf(0.0, 0.0),
    )
    const val PADLEN = 21

    private fun sosfilt(x: DoubleArray, scale: Double): DoubleArray {
        val z = Array(sos.size) { doubleArrayOf(zi[it][0] * scale, zi[it][1] * scale) }
        val out = DoubleArray(x.size)
        for (n in x.indices) {
            var cur = x[n]
            for (s in sos.indices) {
                val c = sos[s]
                val y = c[0] * cur + z[s][0]
                z[s][0] = c[1] * cur - c[3] * y + z[s][1]
                z[s][1] = c[2] * cur - c[4] * y
                cur = y
            }
            out[n] = cur
        }
        return out
    }

    /** 前後から1回ずつ掛ける(scipy.signal.sosfiltfilt と同じ手順)。x の長さは PADLEN より大きいこと。 */
    fun filtfilt(x: DoubleArray): DoubleArray {
        val n = x.size
        require(n > PADLEN)
        val ext = DoubleArray(n + 2 * PADLEN)
        var k = 0
        for (i in PADLEN downTo 1) ext[k++] = 2 * x[0] - x[i]
        for (v in x) ext[k++] = v
        for (i in 1..PADLEN) ext[k++] = 2 * x[n - 1] - x[n - 1 - i]
        var y = sosfilt(ext, ext[0])
        y.reverse()
        y = sosfilt(y, y[0])
        y.reverse()
        return y.copyOfRange(PADLEN, PADLEN + n)
    }
}

/** 山(ピーク)を探す。scipy.signal.find_peaks(x, distance=, prominence=) と同じ手順。 */
fun findPeaks(x: DoubleArray, distance: Int, prominence: Double): List<Int> {
    val n = x.size
    var peaks = ArrayList<Int>()
    var i = 1
    val iMax = n - 1
    while (i < iMax) {
        if (x[i - 1] < x[i]) {
            var iAhead = i + 1
            while (iAhead < iMax && x[iAhead] == x[i]) iAhead++
            if (x[iAhead] < x[i]) {
                peaks.add((i + iAhead - 1) / 2)
                i = iAhead
            }
        }
        i++
    }
    if (peaks.isEmpty()) return peaks

    val keep = BooleanArray(peaks.size) { true }
    val order = peaks.indices.sortedWith { a, b ->
        val xa = x[peaks[a]]; val xb = x[peaks[b]]
        if (xa != xb) xa.compareTo(xb) else a.compareTo(b)
    }
    for (q in peaks.size - 1 downTo 0) {
        val j = order[q]
        if (!keep[j]) continue
        var k = j - 1
        while (k >= 0 && peaks[j] - peaks[k] < distance) { keep[k] = false; k-- }
        k = j + 1
        while (k < peaks.size && peaks[k] - peaks[j] < distance) { keep[k] = false; k++ }
    }
    peaks = ArrayList(peaks.filterIndexed { idx, _ -> keep[idx] })

    val result = ArrayList<Int>()
    for (p in peaks) {
        var leftMin = x[p]
        var k = p
        while (k >= 0 && x[k] <= x[p]) { if (x[k] < leftMin) leftMin = x[k]; k-- }
        var rightMin = x[p]
        k = p
        while (k < n && x[k] <= x[p]) { if (x[k] < rightMin) rightMin = x[k]; k++ }
        if (x[p] - maxOf(leftMin, rightMin) >= prominence) result.add(p)
    }
    return result
}
