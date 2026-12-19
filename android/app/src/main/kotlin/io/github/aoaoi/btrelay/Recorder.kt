package io.github.aoaoi.btrelay

import ecgcore.Recording
import java.io.BufferedOutputStream
import java.io.File
import java.io.FileOutputStream
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

/**
 * 受信したパケットを記録ファイルに書き足す(iPhone版と同じ形式: [種類][長さ][BLEパケット])。
 * 置き場所: 内部ストレージの Android/data/io.github.aoaoi.btrelay/files/recordings/rec_日時_tag.bin
 */
class Recorder(private val folder: File, private val tag: String) {
    var file: File? = null
        private set
    private var out: BufferedOutputStream? = null

    fun write(kind: Int, d: ByteArray) {
        if (out == null) {
            folder.mkdirs()
            val stamp = SimpleDateFormat("yyyyMMdd_HHmmss", Locale.US).format(Date())
            val f = File(folder, "rec_${stamp}_$tag.bin")
            file = f
            out = try { BufferedOutputStream(FileOutputStream(f, true)) } catch (_: Exception) { null }
        }
        try { out?.write(Recording.encode(kind, d)) } catch (_: Exception) {}
    }

    /** 書いた分をファイルに出す(1秒に1回呼ぶ。アプリが落ちても、そこまでは残る)。 */
    fun flush() { try { out?.flush() } catch (_: Exception) {} }

    /** 今のファイルを閉じる。次に書くときは新しいファイルになる。 */
    fun close() {
        try { out?.close() } catch (_: Exception) {}
        out = null
        file = null
    }
}
