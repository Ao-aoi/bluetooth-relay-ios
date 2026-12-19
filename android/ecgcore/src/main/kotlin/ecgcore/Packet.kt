package ecgcore

/** 心電計の心電パケット(105バイト)。先頭4バイト: 本体時刻 [時][分][秒][1/256秒]、続く100バイト: 50サンプル(uint16 LE)。 */
class EcgPacket private constructor(val seconds: Double, val samples: IntArray) {
    companion object {
        fun parse(d: ByteArray): EcgPacket? {
            if (d.size < 104) return null
            val s = u(d[0]) * 3600.0 + u(d[1]) * 60.0 + u(d[2]) + u(d[3]) / 256.0
            return EcgPacket(s, IntArray(50) { i -> u(d[4 + 2 * i]) or (u(d[5 + 2 * i]) shl 8) })
        }
    }
}

/** 心電計の動きのパケット(41バイト)。先頭4バイト: 本体時刻、続く36バイト: 18個(uint16 LE。6サンプル×3軸)。 */
class GyroPacket private constructor(val seconds: Double, val values: IntArray) {
    companion object {
        fun parse(d: ByteArray): GyroPacket? {
            if (d.size < 40) return null
            val s = u(d[0]) * 3600.0 + u(d[1]) * 60.0 + u(d[2]) + u(d[3]) / 256.0
            return GyroPacket(s, IntArray(18) { i -> u(d[4 + 2 * i]) or (u(d[5 + 2 * i]) shl 8) })
        }
    }
}

internal fun u(b: Byte): Int = b.toInt() and 0xFF

/** 受信したパケットの記録ファイル。1件 = [種類 1バイト][長さ 1バイト][BLEパケット](iPhone版と同じ形式)。 */
object Recording {
    fun encode(kind: Int, d: ByteArray): ByteArray {
        if (d.size > 255) return ByteArray(0)
        return byteArrayOf(kind.toByte(), d.size.toByte()) + d
    }

    /** 記録を読み出す。末尾が途中で切れている件は捨てる。 */
    fun decode(b: ByteArray): List<Pair<Int, ByteArray>> {
        val out = ArrayList<Pair<Int, ByteArray>>()
        var i = 0
        while (i + 2 <= b.size) {
            val n = u(b[i + 1])
            if (i + 2 + n > b.size) break
            out.add(u(b[i]) to b.copyOfRange(i + 2, i + 2 + n))
            i += 2 + n
        }
        return out
    }

    /** 記録を最初から流し直して、解析を受信時と同じ状態にする。 */
    fun replay(b: ByteArray, into: EcgSession, progress: ((Double) -> Unit)? = null) {
        val recs = decode(b)
        val step = maxOf(1, recs.size / 100)
        for ((i, r) in recs.withIndex()) {
            if (r.first == 0x01) EcgPacket.parse(r.second)?.let { into.onPacket(it) }
            else if (r.first == 0x02) GyroPacket.parse(r.second)?.let { into.onGyro(it) }
            if (i % step == 0) progress?.invoke(i.toDouble() / recs.size)
        }
    }
}
