import SwiftUI

/// 画面全体。下のタブで 解析 / 接続 / 履歴 / 設定 を切り替える。
struct ContentView: View {
    let relay: RelayClient
    @ObservedObject var ble: BLEManager
    @StateObject private var finder = PCFinder()
    @AppStorage("autoScanDevice") private var autoScanDevice = false
    @AppStorage("autoFindPC") private var autoFindPC = false
    @AppStorage("appearance") private var appearance = 0   // 0=端末の設定に合わせる 1=ライト 2=ダーク

    var body: some View {
        let model = ble.selectedModel
        TabView {
            AnalysisTab(model: model, ble: ble)
                .tabItem { Label("解析", systemImage: "chart.xyaxis.line") }
            ConnectionTab(relay: relay, ble: ble, mirror: ble.mirror, finder: finder)
                .tabItem { Label("接続", systemImage: "antenna.radiowaves.left.and.right") }
            HistoryTab(ble: ble)
                .tabItem { Label("履歴", systemImage: "clock.arrow.circlepath") }
            SettingsTab(model: model, ble: ble)
                .tabItem { Label("設定", systemImage: "gearshape") }
        }
        .modifier(PinAlert(relay: relay, mirror: ble.mirror))
        .preferredColorScheme(appearance == 1 ? .light : appearance == 2 ? .dark : nil)
        .onAppear {
            UIApplication.shared.isIdleTimerDisabled = true   // 使っている間は画面を消さない
            if autoFindPC { finder.search() }
            if autoScanDevice { ble.autoStart() }
        }
    }
}

/// 初めてのPCの確認コードを出す。どのタブを開いていても出るよう、タブ全体に付ける
/// (接続タブだけに付けていたころは、設定タブで「登録したPCを消す」を押すと出ないことがあった)。
struct PinAlert: ViewModifier {
    @ObservedObject var relay: RelayClient
    @ObservedObject var mirror: MirrorClient

    func body(content: Content) -> some View {
        content.alert(item: Binding(get: { relay.pending ?? mirror.pending ?? mirror.sidePending },
                                    set: { if $0 == nil { relay.pending = nil; mirror.pending = nil; mirror.sidePending = nil } })) { p in
            // USB・Bluetoothでつないだときは、host が経路の名前になる
            let side = SecureChannel.labels.contains(p.host)
            return Alert(title: Text(side ? "確認コード \(p.code)(\(p.host))" : "確認コード \(p.code)"),
                  message: Text("PCの画面のコードと同じなら「信頼する」を押してください。違う場合は別のPCです。"),
                  primaryButton: .default(Text("信頼する")) {
                      if side {
                          mirror.trustSide(p)
                      } else {
                          relay.trust(p)
                          mirror.trust(p)
                      }
                  },
                  secondaryButton: .cancel(Text("やめる")) {
                      if side {
                          mirror.rejectSide(p)
                      } else if TLSPin.pinned(p.host) == nil {
                          relay.stop(); mirror.stop()
                      }
                  })
        }
    }
}
