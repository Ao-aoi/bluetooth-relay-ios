package ecgcore

import java.io.File
import kotlin.math.abs
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertTrue

/**
 * iPhone版(Analysis/Tests)と同じ正解データ(Python版の結果)で、Kotlin版の解析が一致するかを確かめる。
 * 正解データは Analysis/Tests/EcgCoreTests/Fixtures をそのまま使う(心電図は計算で作った作り物)。
 */
class AnalysisTest {
    private val dir = File(System.getProperty("fixtures") ?: "../../Analysis/Tests/EcgCoreTests/Fixtures")
    private fun lines(name: String) = File(dir, name).readLines().filter { it.isNotEmpty() }
    private fun bytes(name: String) = File(dir, name).readBytes()

    private fun close(a: Double, b: Double, tol: Double = 1e-6) = abs(a - b) <= tol * maxOf(1.0, abs(a), abs(b))
    private fun cell(s: String): Double? = if (s.isEmpty()) null else s.toDouble()
    private fun same(a: Double?, b: Double?): Boolean {
        if (a == null && b == null) return true
        if (a == null || b == null) return false
        return close(a, b)
    }

    @Test fun packetDecode() {
        val b = byteArrayOf(1, 2, 3, 64) + ByteArray(100) { if (it % 2 == 0) 0 else 0x20 }
        val p = EcgPacket.parse(b)!!
        assertEquals(3600 + 120 + 3 + 0.25, p.seconds)
        assertEquals(50, p.samples.size)
        assertEquals(8192, p.samples[0])
    }

    @Test fun bandPassAndPeaks() {
        val l = lines("filter_case.txt")
        val sig = l[0].split(" ").map { it.toDouble() }.toDoubleArray()
        val want = l[1].split(" ").map { it.toDouble() }
        val wantPeaks = l[2].split(" ").map { it.toInt() }
        val y = BandPass.filtfilt(sig)
        assertEquals(want.size, y.size)
        var worst = 0.0
        for (i in y.indices) worst = maxOf(worst, abs(y[i] - want[i]))
        assertTrue(worst < 1e-6, "帯域通過フィルタの最大誤差 $worst")
        val med = median(y)
        val mad = median(DoubleArray(y.size) { abs(y[it] - med) })
        assertEquals(wantPeaks, findPeaks(y, 65, mad * 4))
    }

    @Test fun rirChain() {
        val r = RealtimeRiR()
        var bad = 0; var checked = 0
        for (line in lines("rir_case.csv").drop(1)) {
            val c = line.split(",")
            val out = r.beat(c[0].toDouble(), c[1].toDouble())
            val ok = same(out?.rir, cell(c[2])) && same(out?.sumrir, cell(c[3])) && same(out?.La, cell(c[4]))
            if (!ok) { bad++; if (bad <= 5) println("RiRの不一致: $out 正解=$line") }
            if (out?.rir != null) checked++
        }
        assertEquals(0, bad)
        assertTrue(checked > 1000)
        assertTrue(r.reseeds > 0)
    }

    @Test fun wholePipeline() {
        val b = bytes("synthetic.ecg")
        val gaps = mapOf(1200 to 400, 1800 to 50)
        val ecg = RealtimeECG()
        for (i in 0 until b.size / 2 / 50) {
            gaps[i]?.let { ecg.gap(it) }
            ecg.push(IntArray(50) { j -> val k = i * 50 + j; u(b[2 * k]) or (u(b[2 * k + 1]) shl 8) })
        }
        val want = lines("expected_beats.csv").drop(1).map { it.split(",") }
        assertEquals(want.size, ecg.beats.size, "拍の数")
        var bad = 0
        for (i in want.indices) {
            val s = ecg.beats[i]; val w = want[i]
            val ok = s.sampleIndex == w[1].toInt() && close(s.rriMs, w[2].toDouble()) &&
                same(s.rir, cell(w[4])) && same(s.sumrirPerSpan, cell(w[5])) && same(s.La, cell(w[6]))
            if (!ok) { bad++; if (bad <= 5) println("拍の不一致 $i: $s 正解=$w") }
        }
        assertEquals(0, bad, "一致しない拍の数")
        assertEquals(2, ecg.droppedClip)

        val qw = lines("quality_case.txt")[0].split(" ")
        val q = ecg.quality()!!
        assertTrue(close(q.mains, qw[0].toDouble()), "50Hz混入 ${q.mains}")
        assertTrue(close(q.noise, qw[1].toDouble()), "雑音 ${q.noise}")
        assertTrue(same(q.qrs, qw[2].toDoubleOrNull()), "R波の振幅 ${q.qrs}")
        assertTrue(close(q.rail, qw[3].toDouble()))
        assertEquals(qw[4].toInt(), q.level)
    }

    private fun stamp(i: Int, offset: Int = 0): ByteArray {
        val v = 72000 * 256 + (i * 256) / 5 + offset
        return byteArrayOf((v / (3600 * 256)).toByte(), (v / (60 * 256) % 60).toByte(), (v / 256 % 60).toByte(), (v % 256).toByte())
    }

    @Test fun activity() {
        val b = bytes("synthetic.ecg")
        val gy = bytes("gyro_case.bin")
        val gyro = HashMap<List<Byte>, ByteArray>()
        for (k in 0 until gy.size / 41) {
            val pkt = gy.copyOfRange(k * 41, (k + 1) * 41)
            gyro[pkt.copyOfRange(0, 4).toList()] = pkt
        }
        val skip = (1200 until 1202).toSet() + (1800 until 1808).toSet()
        val states = listOf(ActivityState.REST, ActivityState.LIGHT, ActivityState.EXERCISE, ActivityState.UNKNOWN)
        val want = lines("activity_expected.csv").drop(1).map { it.split(",") }
        val session = EcgSession()
        var row = 0; var bad = 0
        val seen = HashSet<ActivityState>()
        for (i in 0 until b.size / 2 / 50) {
            gyro[stamp(i, 13).toList()]?.let { session.onGyro(GyroPacket.parse(it)!!) }
            if (i in skip) continue
            session.onPacket(EcgPacket.parse(stamp(i) + b.copyOfRange(i * 100, (i + 1) * 100) + byteArrayOf(0))!!)
            val w = want[row++]
            val a = session.activity
            val ok = w[0].toInt() == i && a.state == states[w[1].toInt()] &&
                same(if (a.motion.isNaN()) null else a.motion, cell(w[2])) &&
                same(if (a.hr.isNaN()) null else a.hr, cell(w[3])) && a.hrOk == (w[4] == "1")
            if (!ok) { bad++; if (bad <= 5) println("状態の不一致 $i: ${a.state} ${a.motion} ${a.hr} 正解=$w") }
            seen.add(a.state)
        }
        assertEquals(want.size, row)
        assertEquals(0, bad, "一致しないパケットの数")
        assertEquals(4, seen.size)
        assertEquals(10, session.lost)
    }

    @Test fun recordingReplay() {
        val b = bytes("synthetic.ecg")
        val direct = EcgSession()
        val file = java.io.ByteArrayOutputStream()
        for (i in 0 until 1500) {
            val pkt = stamp(i) + b.copyOfRange(i * 100, (i + 1) * 100) + byteArrayOf(0)
            direct.onPacket(EcgPacket.parse(pkt)!!)
            file.write(Recording.encode(0x01, pkt))
        }
        file.write(byteArrayOf(0x01, 105, 1, 2, 3))
        val again = EcgSession()
        Recording.replay(file.toByteArray(), again)
        assertTrue(direct.ecg.beats.size > 100)
        assertEquals(direct.ecg.beats.size, again.ecg.beats.size)
        assertEquals(direct.ecg.beats.last().sampleIndex, again.ecg.beats.last().sampleIndex)
        assertEquals(1500, again.packets)
    }
}
