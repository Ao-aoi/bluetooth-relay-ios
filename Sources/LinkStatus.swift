import SwiftUI
import UIKit

/// PCとの接続がうまくいかないときの理由を、画面に出す言葉にする。
/// ボタンを押しても何も変わらないように見えると、押せたのか失敗したのか分からないため。
enum LinkError {
    /// 10秒待ってもPCから返事が無いとき(端末どうしの通信を止めているWi-Fi、ファイアウォール、別のWi-Fi など)。
    static let noAnswer = "PCから返事がありません。PCとiPhoneが同じWi-Fiか、PCのファイアウォールでpc_monitorが許可されているかを確かめてください。学校などのWi-Fiでは、PCをiPhoneのテザリングにつなぐのが確実です"
    static let lost = "PCとの接続が切れました。つなぎ直しています"

    /// URLSession のエラーを言葉にする。止めたときなど、出さなくてよいものは nil。
    static func describe(_ error: Error) -> String? {
        let e = error as NSError
        guard e.domain == NSURLErrorDomain else { return "つながりませんでした(\(e.domain) \(e.code))" }
        switch e.code {
        case NSURLErrorCancelled:
            return nil
        case NSURLErrorTimedOut:
            return noAnswer
        case NSURLErrorCannotConnectToHost:
            return "このIPアドレスにPCが見つからないか、pc_monitorが起動していません。PCの画面に出ているIPアドレスと同じかを確かめてください"
        case NSURLErrorNotConnectedToInternet:
            return "iPhoneがWi-Fiにつながっていないか、このアプリのローカルネットワークの許可がオフです(設定 > プライバシーとセキュリティ > ローカルネットワーク)"
        case NSURLErrorCannotFindHost, NSURLErrorBadURL, NSURLErrorUnsupportedURL:
            return "IPアドレスの書き方が正しくありません(例 192.168.0.12)"
        case NSURLErrorNetworkConnectionLost:
            return lost
        case NSURLErrorSecureConnectionFailed, NSURLErrorServerCertificateUntrusted, NSURLErrorServerCertificateHasBadDate,
             NSURLErrorServerCertificateNotYetValid, NSURLErrorServerCertificateHasUnknownRoot, NSURLErrorClientCertificateRejected:
            return "暗号化の接続に失敗しました。PCのpc_monitorを起動し直してください"
        default:
            return "つながりませんでした(エラー番号 \(e.code))"
        }
    }

    /// ボタンを押したことが手に伝わるよう、軽く振動させる。
    static func tap() {
        UIImpactFeedbackGenerator(style: .light).impactOccurred()
    }
}

/// PCとの接続の状態の欄。いまどうなっているか、つないでいる最中か、うまくいかない理由を出す。
struct LinkStatusView: View {
    let status: String
    let connected: Bool
    let busy: Bool
    let error: String?
    let lastTry: Date?

    var body: some View {
        HStack {
            Text("PCとの接続")
            Spacer()
            if busy { ProgressView().padding(.trailing, 4) }
            Text(status).foregroundColor(connected ? .green : (error == nil ? .secondary : .orange))
        }
        if let error, !connected {
            Text(error).font(.footnote).foregroundColor(.red)
        }
        if busy, let lastTry {
            Text("最後に試した時刻 \(lastTry.formatted(date: .omitted, time: .standard))")
                .font(.caption).foregroundColor(.secondary)
        }
    }
}
