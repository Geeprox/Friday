import SwiftUI
import AppKit

struct ContentView: View {
    @ObservedObject var service: ServiceManager
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    var body: some View {
        Group {
            #if DEBUG
            if let scene = FridayVisualPreview.scene {
                FridayVisualPreviewScreen(scene: scene)
            } else {
                liveContent
            }
            #else
            liveContent
            #endif
        }
        .frame(minWidth: 760, minHeight: 560)
    }
    private var liveContent: some View {
        Group {
            if service.phase == .starting {
                FridayServiceState(title: "正在打开你的家", detail: "正在启动本机家庭服务。", busy: true)
                    .transition(.opacity)
            } else if service.phase == .running {
                ConsoleView(url: service.status?.presentsHome == true
                    ? FridayPaths.endpoint
                    : FridayPaths.endpoint.appendingPathComponent("desktop/setup"))
                    .safeAreaInset(edge: .top) {
                        if service.statusReadAvailable, let status = service.status, status.presentsHome && !status.homeReadable {
                            Text("家庭服务正在恢复连接。").font(.callout).foregroundStyle(.secondary).padding(6)
                        } else if !service.statusReadAvailable, let message = service.message {
                            Text(message).font(.callout).foregroundStyle(.secondary).padding(6)
                        }
                    }
            } else {
                FridayServiceState(
                    title: service.phase == .stopping ? "正在停止服务" : service.phase == .stopped ? "家庭服务已暂停" : "Friday 暂时无法启动",
                    detail: service.phase == .stopped ? "恢复运行后，继续查看房间与设备。" : service.phase == .stopping ? "请稍候。" : "重新启动本机服务后再试一次。",
                    busy: service.phase == .stopping,
                    diagnostic: service.message,
                    actionTitle: service.phase == .stopped ? "恢复运行" : "重新启动"
                ) { Task { await service.start(userInitiated: true) } }
                .transition(.opacity)
            }
        }
        .animation(reduceMotion ? nil : .easeOut(duration: 0.16), value: service.phase)
    }
}

/// Shared by service lifecycle screens; it never starts a service on appearance.
struct FridayServiceState: View {
    let title: String
    let detail: String
    var busy = false
    var diagnostic: String? = nil
    var actionTitle = "重新启动"
    var action: () -> Void = {}

    var body: some View {
        VStack(alignment: .leading, spacing: 28) {
            HStack(spacing: 10) {
                Image(nsImage: NSImage(named: NSImage.applicationIconName) ?? NSImage()).resizable().frame(width: 28, height: 28).accessibilityHidden(true)
                Text("Friday")
            }
                .font(.system(size: 17, weight: .semibold))
                .foregroundStyle(.primary)
            VStack(alignment: .leading, spacing: 10) {
                Text(title).font(.title2.weight(.semibold)).accessibilityAddTraits(.isHeader)
                Text(detail).font(.body).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
            }
            if busy {
                ProgressView().controlSize(.small).accessibilityLabel(title)
            } else {
                Button(actionTitle, action: action)
                    .buttonStyle(.borderedProminent).controlSize(.large)
                    .keyboardShortcut(.defaultAction)
            }
            if let diagnostic, !diagnostic.isEmpty {
                DisclosureGroup("查看详情") {
                    Text(diagnostic).font(.callout).foregroundStyle(.secondary)
                        .textSelection(.enabled).padding(.top, 8)
                }
            }
        }
        .frame(maxWidth: 400, alignment: .leading)
        .padding(40)
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .background(Color(nsColor: .windowBackgroundColor))
    }
}
