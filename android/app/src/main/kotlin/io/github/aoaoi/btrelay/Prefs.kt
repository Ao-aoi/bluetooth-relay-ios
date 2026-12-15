package io.github.aoaoi.btrelay

import android.content.Context
import android.content.SharedPreferences
import android.os.Build
import android.provider.Settings

/** 解析の設定(iPhone版 AnalysisSettings と同じ既定値)。変えると解析を最初からやり直す。 */
data class AnalysisSettings(
    val hr0: Double = 60.0,        // 安静時心拍[bpm]
    val intSpan: Double = 180.0,   // 平均する時間[秒]
    val validSpan: Double = 120.0, // RiRが有効になるまでの時間[秒]
    val sumrirSpan: Double = 120.0,// ΣRiRの積算時間[秒]
)

/** アプリの設定と、覚えておくもの(前回の心電計・PC・信頼したPCの証明書)。 */
class Prefs(private val ctx: Context) {
    private val p: SharedPreferences = ctx.getSharedPreferences("btrelay", Context.MODE_PRIVATE)

    var analysis: AnalysisSettings
        get() = AnalysisSettings(
            p.getFloat("hr0", 60f).toDouble(), p.getFloat("intSpan", 180f).toDouble(),
            p.getFloat("validSpan", 120f).toDouble(), p.getFloat("sumrirSpan", 120f).toDouble(),
        )
        set(s) {
            p.edit().putFloat("hr0", s.hr0.toFloat()).putFloat("intSpan", s.intSpan.toFloat())
                .putFloat("validSpan", s.validSpan.toFloat()).putFloat("sumrirSpan", s.sumrirSpan.toFloat()).apply()
        }

    /** PCの画面に出す名前(空ならスマホの名前)。 */
    var deviceLabelSetting: String
        get() = p.getString("deviceLabel", "") ?: ""
        set(v) { p.edit().putString("deviceLabel", v).apply() }

    val deviceLabel: String
        get() {
            val s = deviceLabelSetting.trim()
            if (s.isNotEmpty()) return s
            val n = try { Settings.Global.getString(ctx.contentResolver, "device_name") } catch (_: Exception) { null }
            return if (!n.isNullOrBlank()) n else Build.MODEL
        }

    var lastHost: String
        get() = p.getString("lastHost", "") ?: ""
        set(v) { p.edit().putString("lastHost", v).apply() }

    /** 前回つないでいた心電計(起動時に自動でつなぐ)。 */
    var savedDevices: Set<String>
        get() = p.getStringSet("devices", emptySet())?.toSet() ?: emptySet()
        set(v) { p.edit().putStringSet("devices", v).apply() }

    /** 起動時に、前回の心電計につなぎ直して探し始めるか。 */
    var autoStart: Boolean
        get() = p.getBoolean("autoStart", true)
        set(v) { p.edit().putBoolean("autoStart", v).apply() }

    // ---- 信頼したPC(証明書の指紋)。iPhone版 TLSPin と同じ考え方 ----
    fun pinned(host: String): String? = p.getString("pin.$host", null)
    private val trusted: Set<String> get() = p.getStringSet("pins", emptySet())?.toSet() ?: emptySet()
    fun isTrusted(fp: String) = fp in trusted
    fun trust(host: String, fp: String) {
        p.edit().putString("pin.$host", fp).putStringSet("pins", trusted + fp).apply()
    }
    fun forgetPins() {
        val e = p.edit()
        for (k in p.all.keys) if (k.startsWith("pin.")) e.remove(k)
        e.remove("pins").apply()
    }

    companion object {
        /** 確認コード: 指紋の先頭8文字を XXXX-XXXX にしたもの(PC側 relay_tls.code() と同じ)。 */
        fun code(fp: String) = fp.substring(0, 4) + "-" + fp.substring(4, 8)
    }
}
