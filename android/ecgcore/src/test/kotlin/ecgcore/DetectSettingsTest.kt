package ecgcore

import java.io.File
import kotlin.math.PI
import kotlin.math.abs
import kotlin.math.exp
import kotlin.math.floor
import kotlin.math.sin
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertTrue

/**
 * R波の検出の設定(DetectSettings)を確かめる。iPhone版 DetectSettingsTests.swift と同じ内容。
 * 既定値では今までと同じ結果になること、向き・最短間隔・小さい波を除く設定が効くこと。
 */
class DetectSettingsTest {
    private val dir = File(System.getProperty("fixtures") ?: "../../Analysis/Tests/EcgCoreTests/Fixtures")

    private fun roundAway(v: Double) = if (v >= 0) floor(v + 0.5) else -floor(-v + 0.5)

    /** 作り物の心電図(250Hz、5分)。R波は0.8秒前後の間隔で、R波の0.3秒後に鋭いT波を付ける。 */
    private fun make(tAmp: Double = 700.0, flip: Boolean = false, secs: Int = 300): Pair<IntArray, List<Int>> {
        val fs = 250.0
        val n = secs * 250
        val y = DoubleArray(n)
        val rpos = ArrayList<Int>()
        var t = 1.0
        while (t < secs - 1.0) {
            rpos.add(roundAway(t * fs).toInt())
            for ((c, a, s) in listOf(Triple(t, 1200.0, 0.012), Triple(t + 0.035, -300.0, 0.01), Triple(t + 0.3, tAmp, 0.03))) {
                val k0 = ((c - 5 * s) * fs).toInt()
                val k1 = ((c + 5 * s) * fs).toInt() + 1
                for (k in maxOf(0, k0) until minOf(n, k1)) {
                    val d = (k / fs - c) / s
                    y[k] += a * exp(-0.5 * d * d)
                }
            }
            t += 0.8 + 0.05 * sin(2 * PI * t / 20)
        }
        for (k in 0 until n) {
            val tt = k / fs
            y[k] += 100 * sin(2 * PI * 0.2 * tt) + 15 * sin(2 * PI * 37.3 * tt)
            if (flip) y[k] = -y[k]
        }
        return IntArray(n) { roundAway(y[it] + 8192).toInt().coerceIn(0, 16383) } to rpos
    }

    private fun run(x: IntArray, d: DetectSettings, switchAt: Int? = null): RealtimeECG {
        val ecg = RealtimeECG(detect = if (switchAt == null) d else DetectSettings())
        var pos = 0
        while (pos + 50 <= x.size) {
            if (switchAt != null && pos == switchAt) ecg.detectSettings = d
            ecg.push(x.copyOfRange(pos, pos + 50))
            pos += 50
        }
        return ecg
    }

    /** a のうち、b の近く(±3サンプル)にあるものの割合 */
    private fun overlap(a: List<Int>, b: List<Int>): Double {
        val set = b.toHashSet()
        val hit = a.count { p -> (-3..3).any { set.contains(p + it) } }
        return hit.toDouble() / maxOf(a.size, 1)
    }

    @Test fun defaultIsUnchanged() {
        val b = File(dir, "synthetic.ecg").readBytes()
        val x = IntArray(b.size / 2) { (b[2 * it].toInt() and 0xFF) or ((b[2 * it + 1].toInt() and 0xFF) shl 8) }
        val a = run(x, DetectSettings())
        val old = RealtimeECG()
        var pos = 0
        while (pos + 50 <= x.size) { old.push(x.copyOfRange(pos, pos + 50)); pos += 50 }
        assertEquals(old.beats.map { it.sampleIndex }, a.beats.map { it.sampleIndex })
        assertEquals(old.kept, a.kept)
        assertTrue(DetectSettings().isDefault)
        assertEquals(65, (250 * DetectSettings().minRRSec).toInt())
    }

    /** 既定ではT波もR波と数えてしまう。「小さい波を除く」か「R波の最短間隔」を上げると、R波だけが残る。 */
    @Test fun tWaveRejection() {
        val (x, r) = make()
        val plain = run(x, DetectSettings())
        val gated = run(x, DetectSettings(ampGate = 0.6))
        val longer = run(x, DetectSettings(minRRSec = 0.4))
        println("T波入り: R波=${r.size} 既定=${plain.kept.size} 小さい波を除く=${gated.kept.size}(除いた山 ${gated.droppedSmall}) 最短0.4秒=${longer.kept.size}")
        assertTrue(plain.kept.size > r.size * 3 / 2, "既定ではT波をR波と数える")
        assertTrue(abs(gated.kept.size - r.size) <= 4)
        assertTrue(gated.droppedSmall > r.size / 2)
        assertTrue(overlap(gated.kept, r) > 0.98)
        assertTrue(abs(longer.kept.size - r.size) <= 4)
        assertTrue(overlap(longer.kept, r) > 0.98)
    }

    /** 測っている途中で「小さい波を除く」を入れても、その後はR波だけになる。 */
    @Test fun switchWhileRunning() {
        val (x, r) = make()
        val ecg = run(x, DetectSettings(ampGate = 0.6), switchAt = 15000)
        val after = ecg.kept.filter { it > 15300 }
        val last = ecg.kept.lastOrNull() ?: 0
        val want = r.filter { it > 15300 && it <= last }
        assertTrue(abs(after.size - want.size) <= 2)
        assertTrue(overlap(after, want) > 0.98)
    }

    /** 電極の向きでR波が下向きになった心電図では、「上向き」だとR波を拾えず、「下向き」なら拾える。 */
    @Test fun polarity() {
        val (x, r) = make(tAmp = 0.0, flip = true)
        val up = run(x, DetectSettings())
        val down = run(x, DetectSettings(polarity = DetectSettings.Polarity.DOWN))
        val both = run(x, DetectSettings(polarity = DetectSettings.Polarity.BOTH))
        println("下向きのR波: R波=${r.size} 上向き=${up.kept.size} 下向き=${down.kept.size} 上下両方=${both.kept.size}")
        assertTrue(overlap(up.kept, r) < 0.5)
        assertTrue(overlap(down.kept, r) > 0.98)
        assertTrue(abs(down.kept.size - r.size) <= 2)
        assertTrue(overlap(both.kept, r) > 0.98)
    }

    /** 数えなかった山には理由が付く。T波(R波の0.3秒後)が「間隔」「小さい波」で除かれたと分かる(iPhone版 testRejectedPeaks と同じ)。 */
    @Test fun rejectedPeaks() {
        val (x, r) = make()
        val tw = r.map { it + 75 }
        val longer = run(x, DetectSettings(minRRSec = 0.4))
        val rejL = longer.rejectedPeaks(longer.n - 2500)
        val gated = run(x, DetectSettings(ampGate = 0.6))
        val rejG = gated.rejectedPeaks(gated.n - 2500)
        val plain = run(x, DetectSettings())
        val rejP = plain.rejectedPeaks(plain.n - 2500)
        println("数えなかった山: 最短0.4秒=${rejL.map { it.second.key }} 小さい波=${rejG.map { it.second.key }} 既定=${rejP.size}")
        assertTrue(rejL.size >= 8)
        assertTrue(rejL.all { it.second == RejectReason.INTERVAL })
        assertTrue(overlap(rejL.map { it.first }, tw) > 0.9)
        assertTrue(rejG.size >= 8)
        assertTrue(rejG.all { it.second == RejectReason.SMALL })
        assertTrue(overlap(rejG.map { it.first }, tw) > 0.9)
        assertEquals(0, rejP.size, "既定ではT波もR波と数えるので、数えなかった山は無い")
    }

    @Test fun clamp() {
        val c = DetectSettings(minRRSec = 5.0, threshold = 0.0, polarity = DetectSettings.Polarity.BOTH, ampGate = 2.0).clamped()
        assertEquals(0.6, c.minRRSec)
        assertEquals(1.5, c.threshold)
        assertEquals(0.9, c.ampGate)
        assertEquals(DetectSettings.Polarity.BOTH, c.polarity)
    }
}
