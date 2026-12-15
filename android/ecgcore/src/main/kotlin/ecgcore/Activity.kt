package ecgcore

import kotlin.math.abs
import kotlin.math.sqrt

/** 状態(安静 / 軽い動き / 運動)の推定。iPhone版 Activity.swift(元は Python版 realtime/activity.py)と同じ規則・閾値。 */
object ActivityConst {
    const val GYRO_HZ = 30.0
    const val MOTION_WINDOW_SEC = 2.0
    const val MOTION_SMOOTH_SEC = 6.0
    const val T_LIGHT = 250.0
    const val T_EXERCISE = 1000.0
    const val HR_REST = 60.0
    const val HR_HIGH_DELTA = 40.0
    const val HR_WINDOW_SEC = 30.0
    const val HR_MIN_BEATS = 10
    const val HR_VALID_LOW = 40.0
    const val HR_VALID_HIGH = 200.0
    const val HR_RR_DISPERSION_MAX = 0.20
    const val GYRO_TIMEOUT_SEC = 3.0
    const val HOLD_SEC = 3.0
}

enum class ActivityState(val label: String) {
    REST("安静"), LIGHT("軽い動き"), EXERCISE("運動"), UNKNOWN("不明")
}

class ActivityEstimator {
    private class G(val t: Double, val x: Double, val y: Double, val z: Double)
    private val g = ArrayDeque<G>()
    private val mHist = ArrayDeque<Pair<Double, Double>>()
    var state = ActivityState.UNKNOWN
        private set
    var note = "ジャイロ待ち"
        private set
    private var cand: ActivityState? = null
    private var candSince = 0.0
    var motion = Double.NaN
        private set
    var hr = Double.NaN
        private set
    var hrOk = false
        private set

    /** ジャイロの18個(6サンプル×3軸)を足す。先頭6個がx、次の6個がy、最後の6個がz。 */
    fun addGyro(time: Double, v: IntArray) {
        if (v.size < 18) return
        for (i in 0 until 6) {
            g.addLast(G(time + (i - 5) / ActivityConst.GYRO_HZ, v[i].toDouble(), v[6 + i].toDouble(), v[12 + i].toDouble()))
        }
        val cap = (ActivityConst.GYRO_HZ * 120).toInt()
        while (g.size > cap) g.removeFirst()
    }

    private fun motionNow(now: Double): Double {
        val w = g.filter { now - it.t <= ActivityConst.MOTION_WINDOW_SEC }
        if (w.size.toDouble() < ActivityConst.GYRO_HZ * ActivityConst.MOTION_WINDOW_SEC * 0.6) return Double.NaN
        val n = w.size.toDouble()
        fun variance(a: List<Double>): Double {
            val mean = a.sum() / n
            return a.fold(0.0) { acc, v -> acc + (v - mean) * (v - mean) } / n
        }
        return sqrt(variance(w.map { it.x }) + variance(w.map { it.y }) + variance(w.map { it.z }))
    }

    /** 直近30秒の拍から心拍(中央値)を求める。雑音らしければ ok が false。 */
    fun hrEstimate(beats: List<BeatResult>, nowS: Double): Pair<Double, Boolean> {
        val r = beats.takeLast(120).filter { nowS - it.timeS <= ActivityConst.HR_WINDOW_SEC }
        if (r.size < ActivityConst.HR_MIN_BEATS) return Double.NaN to false
        val hr = median(r.map { it.hrBpm })
        val rr = r.map { it.rriMs }
        val med = median(rr)
        val disp = if (med > 0) median(rr.map { abs(it - med) }) / med else 9.0
        val ok = ActivityConst.HR_VALID_LOW <= hr && hr <= ActivityConst.HR_VALID_HIGH &&
            disp <= ActivityConst.HR_RR_DISPERSION_MAX
        return hr to ok
    }

    /** 状態を更新して返す。time: 心電計の本体時刻[秒]、nowS: 心電図の経過秒。 */
    fun update(time: Double, beats: List<BeatResult>, nowS: Double, signalBad: Boolean = false): ActivityState {
        val last = g.lastOrNull()
        if (last == null || time - last.t > ActivityConst.GYRO_TIMEOUT_SEC) {
            state = ActivityState.UNKNOWN
            note = "ジャイロが届いていません"
            return state
        }
        val m = motionNow(time)
        if (!m.isNaN()) {
            mHist.addLast(time to m)
            val cap = (ActivityConst.GYRO_HZ * 2).toInt()
            while (mHist.size > cap) mHist.removeFirst()
        }
        val ms = mHist.filter { time - it.first <= ActivityConst.MOTION_SMOOTH_SEC }.map { it.second }
        motion = if (ms.isEmpty()) Double.NaN else median(ms)
        val (h, ok) = hrEstimate(beats, nowS)
        hr = h; hrOk = ok
        if (signalBad) hrOk = false
        if (motion.isNaN()) return state
        val high = hrOk && hr >= ActivityConst.HR_REST + ActivityConst.HR_HIGH_DELTA
        val s: ActivityState
        var n: String
        if (motion >= ActivityConst.T_EXERCISE) {
            s = ActivityState.EXERCISE; n = "動きが大きい"
        } else if (motion >= ActivityConst.T_LIGHT) {
            if (high) { s = ActivityState.EXERCISE; n = "動き+心拍が高い" } else { s = ActivityState.LIGHT; n = "動きは中程度" }
        } else {
            s = ActivityState.REST
            n = if (high) "動きは小さいが心拍が高め" else "動きが小さい"
        }
        if (!hrOk) n += "(心拍は使わずジャイロだけで判定)"
        if (s != state) {
            if (cand != s) { cand = s; candSince = time }
            if (time - candSince >= ActivityConst.HOLD_SEC || state == ActivityState.UNKNOWN) state = s
        } else {
            cand = null
        }
        note = n
        return state
    }
}
