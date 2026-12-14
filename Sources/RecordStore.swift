import Foundation

/// 記録ファイル1つ。
struct RecordFile: Identifiable, Hashable {
    let url: URL
    let start: Date          // 記録を始めた時刻(ファイル名から)
    let modified: Date       // 最後に書き込んだ時刻
    let bytes: Int
    let tag: String          // 心電計ごとの識別子(ファイル名から。複数台対応より前の記録は空)
    var id: URL { url }
    /// おおよその記録時間[秒]。心電(107バイト)と動き(43バイト)が1秒に5個ずつ届く前提。
    var approxSeconds: Double { Double(bytes) / 750.0 }
}

/// 記録ファイルの置き場所(アプリの「書類」フォルダの recordings)。
/// ファイルAppの「このiPhone内 > Bluetooth Relay」からも見える。
enum RecordStore {
    static var folder: URL {
        let d = FileManager.default.urls(for: .documentDirectory, in: .userDomainMask)[0]
            .appendingPathComponent("recordings", isDirectory: true)
        try? FileManager.default.createDirectory(at: d, withIntermediateDirectories: true)
        return d
    }

    static let nameFormat: DateFormatter = {
        let f = DateFormatter()
        f.locale = Locale(identifier: "en_US_POSIX")
        f.dateFormat = "yyyyMMdd_HHmmss"
        return f
    }()

    /// 記録の tag(機器の識別子から作った文字列)と、その心電計の製造番号の対応。履歴で製造番号を出すのに使う。
    private static let serialKey = "serialByTag"

    static func setSerial(_ serial: String, forTag tag: String) {
        var m = UserDefaults.standard.dictionary(forKey: serialKey) as? [String: String] ?? [:]
        guard m[tag] != serial else { return }
        m[tag] = serial
        UserDefaults.standard.set(m, forKey: serialKey)
    }

    /// tag の心電計の製造番号。まだ読めていなければ nil。
    static func serial(forTag tag: String) -> String? {
        (UserDefaults.standard.dictionary(forKey: serialKey) as? [String: String])?[tag]
    }

    /// tag(心電計ごとの識別子)を付けると rec_日時_tag.bin、無ければ rec_日時.bin。
    static func newURL(tag: String) -> URL {
        let stem = "rec_\(nameFormat.string(from: Date()))" + (tag.isEmpty ? "" : "_\(tag)")
        return folder.appendingPathComponent("\(stem).bin")
    }

    /// 新しい順。
    static func list() -> [RecordFile] {
        let keys: [URLResourceKey] = [.contentModificationDateKey, .fileSizeKey]
        let urls = (try? FileManager.default.contentsOfDirectory(at: folder, includingPropertiesForKeys: keys)) ?? []
        return urls.filter { $0.pathExtension == "bin" }.compactMap { u in
            let v = try? u.resourceValues(forKeys: Set(keys))
            let stem = u.deletingPathExtension().lastPathComponent.replacingOccurrences(of: "rec_", with: "")
            guard stem.count >= 15, let start = nameFormat.date(from: String(stem.prefix(15))) else { return nil }
            let tag = stem.count > 16 ? String(stem.dropFirst(16)) : ""
            return RecordFile(url: u, start: start, modified: v?.contentModificationDate ?? start,
                              bytes: v?.fileSize ?? 0, tag: tag)
        }.sorted { $0.start > $1.start }
    }
}

/// 受信したパケットを記録ファイルに書き足す。書いた分は、アプリを終了されても残る。
final class Recorder {
    private(set) var url: URL? = nil
    private var handle: FileHandle? = nil
    private let tag: String

    init(tag: String) { self.tag = tag }

    /// 既存のファイルに続けて書く。
    func resume(_ u: URL) {
        close()
        guard let h = try? FileHandle(forWritingTo: u) else { return }
        h.seekToEndOfFile()
        url = u; handle = h
    }

    func write(kind: UInt8, _ d: Data) {
        if handle == nil {
            let u = RecordStore.newURL(tag: tag)
            FileManager.default.createFile(atPath: u.path, contents: nil)
            url = u
            handle = try? FileHandle(forWritingTo: u)
        }
        handle?.write(Data(Recording.encode(kind: kind, [UInt8](d))))
    }

    /// 今のファイルを閉じる。次に書くときは新しいファイルになる。
    func close() {
        try? handle?.close()
        handle = nil
        url = nil
    }
}
