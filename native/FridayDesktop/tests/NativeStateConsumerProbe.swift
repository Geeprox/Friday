import AppKit
import Foundation
import ServiceManagement

// 只替换服务注册、状态传输、外部应用和偏好存储边界，在内存中回放宿主生命周期。
@MainActor
enum HouseholdService {
    final class Agent {
        var status: SMAppService.Status = .notRegistered
        func register() throws { status = .enabled }
        func unregister() async throws { status = .notRegistered }
    }
    static let agent = Agent()
    static func pid() -> Int32? { agent.status == .enabled ? 41000 : nil }
    static func processExists(_ pid: Int32) -> Bool { Self.pid() == pid }
}

@MainActor
final class UserDefaults {
    static let standard = UserDefaults()
    var values: [String: Bool] = [:]
    func bool(forKey key: String) -> Bool { values[key] ?? false }
    func set(_ value: Bool, forKey key: String) { values[key] = value }
}

@MainActor
final class NSWorkspace {
    static let shared = NSWorkspace()
    func open(_ url: URL) { preconditionFailure("合成回放不打开应用") }
}

enum FridayPaths {
    static let base = URL(fileURLWithPath: "/synthetic/Friday")
}

@MainActor
struct DesktopClient {
    static var pending: [CheckedContinuation<DesktopStatus, Error>] = []
    func request(_ path: String, includeARL: Bool) async throws -> DesktopStatus {
        precondition(path == "desktop/status" && !includeARL)
        return try await withCheckedThrowingContinuation { Self.pending.append($0) }
    }
}

@main
struct NativeStateConsumerProbe {
    @MainActor static func waiting(_ count: Int) async {
        for _ in 0..<4000 {
            if DesktopClient.pending.count == count { return }
            await Task.yield()
        }
        preconditionFailure("状态请求未到达")
    }
    static func report(_ connection: String = "connected") -> DesktopStatus {
        DesktopStatus(connection: connection, source: "miloco", deviceWrites: "disabled",
                      simulated: false, pid: 41000,
                      arl: ARLStatus(status: "not_checked", sdkVersion: nil, ready: false, inferenceAttempted: false),
                      lifetime: "persistent")
    }
    @MainActor static func main() async {
        var transient = report("failed")
        transient.failure = "miloco_unavailable"
        precondition(!transient.homeReadable && transient.presentsHome)
        transient.failure = "miloco_authorization_required"
        precondition(!transient.presentsHome)
        transient.source = "not_connected"
        transient.failure = "miloco_unavailable"
        precondition(!transient.presentsHome)
        let service = ServiceManager()
        let start = Task { await service.start(userInitiated: true) }
        await waiting(1)
        DesktopClient.pending.removeFirst().resume(returning: report("not_connected"))
        await start.value
        precondition(service.phase == .running && service.status?.homeReadable == false)

        service.setVisible(true)
        await waiting(1)
        service.setVisible(true)
        service.setVisible(false)
        DesktopClient.pending.removeFirst().resume(returning: report())
        try? await Task.sleep(nanoseconds: 3_200_000_000)
        precondition(DesktopClient.pending.isEmpty && service.status?.homeReadable == false)
        service.setVisible(true)
        await waiting(1)
        DesktopClient.pending.removeFirst().resume(returning: report())
        for _ in 0..<4000 where service.status?.homeReadable != true { await Task.yield() }
        precondition(service.status?.homeReadable == true)
        service.setVisible(false)

        let old = Task { await service.refresh() }
        await waiting(1)
        let fresh = Task { await service.refresh() }
        await waiting(2)
        DesktopClient.pending.removeLast().resume(returning: report())
        await fresh.value
        DesktopClient.pending.removeFirst().resume(returning: report("failed"))
        await old.value
        precondition(service.status?.homeReadable == true)

        let interrupted = Task { await service.refresh() }
        await waiting(1)
        DesktopClient.pending.removeFirst().resume(throwing: CocoaError(.fileReadUnknown))
        await interrupted.value
        precondition(!service.statusReadAvailable && service.status?.homeReadable == true)

        let revoked = Task { await service.refresh() }
        await waiting(1)
        DesktopClient.pending.removeFirst().resume(returning: report("failed"))
        await revoked.value
        precondition(service.statusReadAvailable && service.status?.homeReadable == false)
        let stopped = await service.stop()
        precondition(stopped && service.phase == .stopped)

        let late = Task { await service.start(userInitiated: true) }
        await waiting(1)
        let paused = await service.stop()
        precondition(paused)
        DesktopClient.pending.removeFirst().resume(returning: report())
        await late.value
        precondition(service.phase == .stopped && service.status == nil && DesktopClient.pending.isEmpty)
        print("NativeStateConsumerProbe: 合成状态切换与过期响应回归通过")
    }
}
