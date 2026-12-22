package io.github.aoaoi.btrelay

import android.content.Context
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.Paint
import android.graphics.Path
import android.view.View

/** 心電図(前処理後の直近5秒)と、検出したR波を描く。 */
class WaveView(ctx: Context) : View(ctx) {
    private var wave = FloatArray(0)
    private var peaks = IntArray(0)
    private val line = Paint().apply { color = Color.rgb(30, 30, 30); strokeWidth = 2f; style = Paint.Style.STROKE; isAntiAlias = true }
    private val dot = Paint().apply { color = Color.rgb(214, 39, 40); style = Paint.Style.FILL; isAntiAlias = true }
    private val bg = Paint().apply { color = Color.rgb(245, 245, 245) }
    private val path = Path()

    fun set(w: FloatArray, p: IntArray) { wave = w; peaks = p; invalidate() }

    override fun onDraw(c: Canvas) {
        c.drawRect(0f, 0f, width.toFloat(), height.toFloat(), bg)
        if (wave.size < 2) return
        var lo = Float.MAX_VALUE; var hi = -Float.MAX_VALUE
        for (v in wave) { if (v < lo) lo = v; if (v > hi) hi = v }
        if (hi - lo < 1e-3f) hi = lo + 1f
        val n = 1250f       // 5秒ぶんの幅で描く(足りないときは右に寄せる)
        val off = n - wave.size
        fun x(i: Int) = (off + i) / (n - 1) * width
        fun y(v: Float) = height - 4 - (v - lo) / (hi - lo) * (height - 8)
        path.reset()
        path.moveTo(x(0), y(wave[0]))
        for (i in 1 until wave.size) path.lineTo(x(i), y(wave[i]))
        c.drawPath(path, line)
        for (p in peaks) if (p in wave.indices) c.drawCircle(x(p), y(wave[p]), 5f, dot)
    }
}
