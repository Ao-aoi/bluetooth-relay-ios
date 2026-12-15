package io.github.aoaoi.btrelay

import android.Manifest
import android.app.Activity
import android.app.AlertDialog
import android.bluetooth.BluetoothAdapter
import android.bluetooth.BluetoothManager
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.Color
import android.graphics.Typeface
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.provider.Settings
import android.text.InputType
import android.view.Gravity
import android.view.View
import android.view.ViewGroup
import android.widget.Button
import android.widget.CheckBox
import android.widget.EditText
import android.widget.FrameLayout
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView
import java.util.Locale

/**
 * 画面(iPhone版の「接続」「設定」タブに当たるもの)。3つのタブ: 心電計 / PC / 設定。
 * 中身は Engine が持ち、この画面は 0.3秒ごとに Engine.snapshot を読んで表示を更新する。
 */
class MainActivity : Activity() {
    private val main = Handler(Looper.getMainLooper())
    private var shownVersion = -1L
    private lateinit var tabs: List<Pair<Button, View>>

    // 心電計タブ
    private lateinit var btText: TextView
    private lateinit var scanButton: Button
    private lateinit var foundBox: LinearLayout
    private lateinit var devBox: LinearLayout
    private var foundKeys = listOf<String>()
    private val cards = LinkedHashMap<String, Card>()

    // PCタブ
    private lateinit var wifiText: TextView
    private lateinit var pcBox: LinearLayout
    private lateinit var pcSearch: Button
    private lateinit var hostEdit: EditText
    private lateinit var relayButton: Button
    private lateinit var relayText: TextView
    private lateinit var mirrorButton: Button
    private lateinit var mirrorText: TextView
    private var pcKeys = listOf<String>()
    private var dialog: AlertDialog? = null
    private var dialogCode: String? = null

    private class Card(
        val root: LinearLayout, val title: TextView, val status: TextView, val values: TextView,
        val detail: TextView, val wave: WaveView,
    )

    private val dp get() = resources.displayMetrics.density
    private fun px(v: Int) = (v * dp).toInt()

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        Engine.init(this)
        setContentView(build())
        askPermissions()
    }

    override fun onResume() { super.onResume(); main.post(poll) }
    override fun onPause() { super.onPause(); main.removeCallbacks(poll) }

    // ---------------- 権限 ----------------

    private fun needed(): List<String> {
        val l = ArrayList<String>()
        if (Build.VERSION.SDK_INT >= 31) {
            l += Manifest.permission.BLUETOOTH_SCAN; l += Manifest.permission.BLUETOOTH_CONNECT
        } else {
            l += Manifest.permission.ACCESS_FINE_LOCATION
        }
        return l
    }

    private fun askPermissions() {
        val want = needed().toMutableList()
        if (Build.VERSION.SDK_INT >= 33) want += Manifest.permission.POST_NOTIFICATIONS
        val missing = want.filter { checkSelfPermission(it) != PackageManager.PERMISSION_GRANTED }
        if (missing.isEmpty()) ready() else requestPermissions(missing.toTypedArray(), 1)
    }

    override fun onRequestPermissionsResult(code: Int, perms: Array<out String>, results: IntArray) {
        super.onRequestPermissionsResult(code, perms, results)
        if (needed().all { checkSelfPermission(it) == PackageManager.PERMISSION_GRANTED }) ready()
        else btText.text = "Bluetooth(付近のデバイス)の許可がないと心電計につなげません。\n設定 → アプリ → Bluetooth Relay → 権限 で許可してください。"
    }

    private fun ready() {
        val adapter = (getSystemService(BLUETOOTH_SERVICE) as BluetoothManager).adapter
        if (adapter != null && !adapter.isEnabled) {
            try { startActivity(Intent(BluetoothAdapter.ACTION_REQUEST_ENABLE)) } catch (_: Exception) {}
        }
        startForegroundService(Intent(this, RelayService::class.java))
    }

    // ---------------- 画面を作る ----------------

    private fun text(s: String = "", size: Float = 15f, bold: Boolean = false) = TextView(this).apply {
        text = s; textSize = size; setTextColor(Color.rgb(20, 20, 20))
        if (bold) setTypeface(typeface, Typeface.BOLD)
        setPadding(0, px(4), 0, px(4))
    }

    private fun button(s: String, onClick: () -> Unit) = Button(this).apply {
        text = s; isAllCaps = false; setOnClickListener { onClick() }
    }

    private fun row(vararg v: View) = LinearLayout(this).apply {
        orientation = LinearLayout.HORIZONTAL
        for (x in v) addView(x, LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f))
    }

    private fun column() = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL }

    private fun page(content: LinearLayout) = ScrollView(this).apply {
        content.setPadding(px(16), px(8), px(16), px(24))
        addView(content)
    }

    private fun build(): View {
        val root = column()
        val body = FrameLayout(this)
        val pages = listOf(buildDevicesPage(), buildPcPage(), buildSettingsPage())
        val names = listOf("心電計", "PC", "設定")
        val bar = LinearLayout(this).apply { orientation = LinearLayout.HORIZONTAL }
        tabs = names.indices.map { i ->
            val b = button(names[i]) { select(i) }
            bar.addView(b, LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f))
            body.addView(pages[i])
            b to pages[i]
        }
        root.addView(bar)
        root.addView(body, LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, 0, 1f))
        root.fitsSystemWindows = true
        select(0)
        return root
    }

    private fun select(i: Int) {
        for ((k, t) in tabs.withIndex()) {
            t.second.visibility = if (k == i) View.VISIBLE else View.GONE
            t.first.setTypeface(null, if (k == i) Typeface.BOLD else Typeface.NORMAL)
        }
    }

    private fun buildDevicesPage(): View {
        val c = column()
        btText = text()
        scanButton = button("心電計を探す") {
            if (Engine.snapshot.scanning) Engine.stopScan() else Engine.startScan()
        }
        c.addView(btText)
        c.addView(row(scanButton, button("全部つなぐ") { Engine.connectAll() }))
        c.addView(text("見つけた心電計(押すとつなぐ)", 13f))
        foundBox = column(); c.addView(foundBox)
        c.addView(text("つないでいる心電計", 16f, bold = true))
        devBox = column(); c.addView(devBox)
        devBox.addView(text("(まだありません。「心電計を探す」で見つけて押す)", 13f))
        c.addView(button("全部切断") { Engine.disconnectAll() })
        return page(c)
    }

    private fun buildPcPage(): View {
        val c = column()
        wifiText = text("", 13f)
        c.addView(wifiText)
        pcSearch = button("PCを探す") { Engine.searchPC() }
        c.addView(pcSearch)
        pcBox = column(); c.addView(pcBox)
        c.addView(text("PCのIPアドレス(見つからないときは手で入れる)", 13f))
        hostEdit = EditText(this).apply {
            setText(Engine.prefs.lastHost); hint = "例: 192.168.1.10"
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_URI
            isSingleLine = true
        }
        c.addView(hostEdit)
        c.addView(text("生データの送信(pc_receiver)", 16f, bold = true))
        relayButton = button("PCへの送信を始める") {
            if (Engine.snapshot.relay?.running == true) Engine.stopRelay() else host()?.let { Engine.startRelay(it) }
        }
        relayText = text("", 13f)
        c.addView(relayButton); c.addView(relayText)
        c.addView(text("解析結果の表示(pc_monitor)", 16f, bold = true))
        mirrorButton = button("PCに解析結果を表示") {
            if (Engine.snapshot.mirror?.running == true) Engine.stopMirror() else host()?.let { Engine.startMirror(it) }
        }
        mirrorText = text("", 13f)
        c.addView(mirrorButton); c.addView(mirrorText)
        c.addView(text(""))
        c.addView(button("覚えたPCを忘れる") {
            AlertDialog.Builder(this).setMessage("覚えたPC(確認コード)を全部忘れます。次につなぐときに、もう一度確認コードを照合します。")
                .setPositiveButton("忘れる") { _, _ -> Engine.forgetPCs() }.setNegativeButton("やめる", null).show()
        })
        return page(c)
    }

    private fun host(): String? {
        val h = hostEdit.text.toString().trim()
        if (h.isEmpty()) { hostEdit.error = "PCを選ぶか、IPアドレスを入れてください"; return null }
        return h
    }

    private fun buildSettingsPage(): View {
        val c = column()
        val p = Engine.prefs
        fun field(label: String, value: String, numeric: Boolean): EditText {
            c.addView(text(label, 13f))
            return EditText(this).apply {
                setText(value); isSingleLine = true
                inputType = if (numeric) InputType.TYPE_CLASS_NUMBER or InputType.TYPE_NUMBER_FLAG_DECIMAL else InputType.TYPE_CLASS_TEXT
            }.also { c.addView(it) }
        }
        c.addView(text("PCの画面に出す名前", 16f, bold = true))
        val label = field("空ならスマホの名前(今: ${p.deviceLabel})。2台のスマホで別の名前にする", p.deviceLabelSetting, false)
        c.addView(text("解析", 16f, bold = true))
        val s = p.analysis
        fun fmt(v: Double) = if (v == Math.floor(v)) v.toLong().toString() else v.toString()
        val hr0 = field("安静時心拍 [bpm]", fmt(s.hr0), true)
        val intSpan = field("平均する時間 [秒]", fmt(s.intSpan), true)
        val validSpan = field("RiRが有効になるまでの時間 [秒]", fmt(s.validSpan), true)
        val sumrir = field("ΣRiRの積算時間 [秒]", fmt(s.sumrirSpan), true)
        c.addView(button("保存する(解析は最初からやり直し)") {
            p.deviceLabelSetting = label.text.toString().trim()
            fun num(e: EditText, d: Double) = e.text.toString().toDoubleOrNull()?.takeIf { it > 0 } ?: d
            val n = AnalysisSettings(num(hr0, s.hr0), num(intSpan, s.intSpan), num(validSpan, s.validSpan), num(sumrir, s.sumrirSpan))
            if (n != p.analysis) Engine.applySettings(n)
            AlertDialog.Builder(this).setMessage("保存しました").setPositiveButton("OK", null).show()
        })
        val auto = CheckBox(this).apply {
            text = "起動時に、前回の心電計につなぎ直して、心電計とPCを探す"
            isChecked = p.autoStart
            setOnCheckedChangeListener { _, v -> p.autoStart = v }
        }
        c.addView(auto)
        c.addView(text("画面を消しても止まらないように", 16f, bold = true))
        c.addView(text("通知に「Bluetooth Relay」が出ている間は動き続けます。止まるときは、このアプリの電池の最適化を「最適化しない」にしてください。", 13f))
        c.addView(button("電池の最適化の設定を開く") {
            try { startActivity(Intent(Settings.ACTION_IGNORE_BATTERY_OPTIMIZATION_SETTINGS)) } catch (_: Exception) {}
        })
        c.addView(text("記録ファイル", 16f, bold = true))
        c.addView(text("受信したデータは心電計ごとに保存します(iPhone版と同じ形式)。PCにUSBでつなぐと次の場所に見えます:\n" +
            "内部ストレージ/Android/data/$packageName/files/recordings", 13f))
        c.addView(text(""))
        c.addView(button("アプリを終了する(全部切断)") {
            startService(Intent(this, RelayService::class.java).setAction(RelayService.ACTION_STOP))
            finish()
        })
        val ver = try { packageManager.getPackageInfo(packageName, 0).versionName } catch (_: Exception) { "" }
        c.addView(text("版 $ver", 12f))
        return page(c)
    }

    // ---------------- 表示の更新 ----------------

    private val poll = object : Runnable {
        override fun run() {
            val s = Engine.snapshot
            if (s.version != shownVersion) { shownVersion = s.version; render(s) }
            main.postDelayed(this, 300)
        }
    }

    private fun fmt(v: Double, digits: Int) = String.format(Locale.US, "%.${digits}f", v)

    private fun render(s: Snapshot) {
        btText.text = when {
            !s.bluetoothOn -> "Bluetoothがオフです。オンにしてください。"
            s.scanError.isNotEmpty() -> s.scanError
            s.scanning -> "心電計を探しています…(60秒で止まります)"
            else -> "Bluetooth: オン"
        }
        scanButton.text = if (s.scanning) "探すのを止める" else "心電計を探す"

        val fk = s.found.map { it.address }
        if (fk != foundKeys) {
            foundKeys = fk
            foundBox.removeAllViews()
            for (f in s.found) foundBox.addView(button("${f.name}  電波 ${f.rssi} dBm  (${f.address.takeLast(5)})") { Engine.connect(f.address) })
        } else {
            for ((i, f) in s.found.withIndex()) (foundBox.getChildAt(i) as? Button)?.text = "${f.name}  電波 ${f.rssi} dBm  (${f.address.takeLast(5)})"
        }
        if (s.found.isEmpty() && foundBox.childCount == 0) foundBox.addView(text("(なし)", 13f))

        val dk = s.devices.map { it.address }
        if (dk != cards.keys.toList()) {
            devBox.removeAllViews(); cards.clear()
            for (d in s.devices) { val c = makeCard(d.address); cards[d.address] = c; devBox.addView(c.root) }
            if (s.devices.isEmpty()) devBox.addView(text("(まだありません。「心電計を探す」で見つけて押す)", 13f))
        }
        for (d in s.devices) cards[d.address]?.let { fill(it, d) }

        // PC
        wifiText.text = if (s.wifiBound) "Wi-Fi: つながっています(PCへの通信は Wi-Fi を使います)" else "Wi-Fi: 見つかりません。PCと同じ Wi-Fi につないでください"
        pcSearch.text = if (s.searchingPC) "PCを探しています…" else "PCを探す"
        val pk = s.pcs.map { it.ip }
        if (pk != pcKeys) {
            pcKeys = pk
            pcBox.removeAllViews()
            for (pc in s.pcs) pcBox.addView(button("${pc.name}  (${pc.ip})") { hostEdit.setText(pc.ip); hostEdit.error = null })
        }
        s.relay?.let {
            relayButton.text = if (it.running) "PCへの送信を止める" else "PCへの送信を始める"
            relayText.text = linkText(it) + "\nためている件数 ${it.buffered} ・ 送った件数 ${it.sent}"
        }
        s.mirror?.let {
            mirrorButton.text = if (it.running) "PCへの表示を止める" else "PCに解析結果を表示"
            mirrorText.text = linkText(it)
        }
        val code = s.relay?.pendingCode ?: s.mirror?.pendingCode
        if (code != null && code != dialogCode) {
            dialog?.dismiss()
            dialogCode = code
            dialog = AlertDialog.Builder(this)
                .setTitle("初めてつなぐPCです")
                .setMessage("確認コード: $code\n\nPCの画面(pc_receiver は黒い画面、pc_monitor はウィンドウ)のコードと同じなら「信頼する」を押してください。違うときは押さないでください。")
                .setPositiveButton("信頼する") { _, _ -> Engine.trustPending(); dialogCode = null }
                .setNegativeButton("やめる") { _, _ -> Engine.rejectPending(); dialogCode = null }
                .setCancelable(false)
                .show()
        } else if (code == null && dialogCode != null) {
            dialog?.dismiss(); dialog = null; dialogCode = null
        }
    }

    private fun linkText(l: LinkView): String = when {
        !l.running -> "止まっています"
        l.connected -> "つながっています(${l.host})"
        l.mismatch -> "前に信頼したときと違うPCです。つなぎません(${l.host})。本当に同じPCなら「覚えたPCを忘れる」"
        l.pendingCode != null -> "確認コードの照合待ち"
        else -> "つながっていません。3秒ごとに試しています(${l.host})" + if (l.error.isNotEmpty()) "\n理由: ${l.error}" else ""
    }

    private fun makeCard(address: String): Card {
        val root = column().apply {
            setPadding(px(10), px(8), px(10), px(8))
            setBackgroundColor(Color.rgb(250, 250, 252))
        }
        val lp = LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT)
        lp.setMargins(0, px(6), 0, px(6)); root.layoutParams = lp
        val title = text("", 16f, bold = true)
        val status = text("", 13f)
        val values = text("", 20f, bold = true)
        val detail = text("", 12f)
        val wave = WaveView(this)
        root.addView(title); root.addView(status); root.addView(values)
        root.addView(wave, LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, px(90)))
        root.addView(detail)
        root.addView(button("この心電計を切断") { Engine.disconnect(address) }.apply { gravity = Gravity.CENTER })
        return Card(root, title, status, values, detail, wave)
    }

    private fun fill(c: Card, d: DevView) {
        c.title.text = d.label
        c.status.text = d.status
        val hr = d.hr?.let { "心拍 ${fmt(it, 0)} bpm" } ?: "心拍 --"
        val rir = d.rir?.let { "RiR ${fmt(it, 3)}" } ?: "RiRが出るまで ${fmt(d.validSec, 0)}/${fmt(d.validSpan, 0)}秒"
        c.values.text = "$hr   $rir"
        val q = when (d.quality) { 0 -> "良好"; 1 -> "注意"; 2 -> "不良"; else -> "--" }
        c.detail.text = "信号品質 $q ・ 状態 ${d.state} ・ 心電図の欠落パケット ${d.lost} ・ 受信 ${d.ecgCount}" +
            (d.recording?.let { "\n記録: $it" } ?: "")
        c.wave.set(d.wave, d.peaks)
    }
}
