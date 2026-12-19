import Foundation

struct ARLApplicationStatus: Decodable, Equatable {
    var appID: String?
    var connected: Bool
    var state: String
    var error: String?
    var modelServiceAccepted: Bool
    var identityBasis: String?
}

struct ARLStatus: Decodable, Equatable {
    var status: String
    var sdkVersion: String?
    var ready: Bool
    var inferenceAttempted: Bool
    var metadataFreshness: String? = nil
    var refreshPending: Bool? = nil
    var connectionState: String? = nil
    var taskReadiness: String? = nil
    var identityVerified: Bool? = nil
    var modelCapabilityVerified: Bool? = nil
    var applicationSession: ARLApplicationStatus? = nil

    // The legacy ready field represents health metadata, never task permission.
    var connectionPhase: String {
        if refreshPending == true { return "refreshing" }
        if metadataFreshness == "last_known" { return "stale" }
        guard metadataFreshness == "current" || metadataFreshness == "unavailable" else { return "unknown" }
        if status == "ready" && ready && metadataFreshness == "current" {
            if applicationSession?.connected == true && applicationSession?.state == "connected" { return "connected" }
            if applicationSession?.state == "upgrade_required" { return "upgrade_required" }
            return applicationSession?.state == "registering" ? "registering" : "handshake_required"
        }
        switch status {
        case "disconnected": return "disconnected"
        case "not_running": return "not_running"
        case "sdk_missing": return "sdk_missing"
        case "user_disabled": return "disabled"
        case "unsafe_home": return "unsafe_configuration"
        case "starting": return "starting"
        default: return "unknown"
        }
    }

    var connectionDetail: String {
        if connectionPhase == "stale" {
            if status == "ready" && ready { return "ARL 上次健康通信正常；当前连接待核对，身份与模型能力尚未验证。" }
            if status == "disconnected" { return "ARL 上次连接检查失败；当前连接待核对。" }
            return "ARL 仅有上次检查记录；当前连接待核对。"
        }
        if connectionPhase == "refreshing" {
            if metadataFreshness != "last_known" {
                return "ARL 连接状态正在检查，尚无最近确认记录。"
            }
            if status == "ready" && ready {
                return "ARL 上次健康通信正常；正在刷新，身份与模型能力尚未验证。"
            }
            if status == "disconnected" { return "ARL 上次连接检查失败；正在刷新。" }
            return "ARL 正在刷新，保留上次检查结果；当前连接状态待确认。"
        }
        switch connectionPhase {
        case "connected": return "Friday 已完成 ARL 应用握手；模型能力尚未实测，家庭操作权限单独校验。"
        case "upgrade_required": return "ARL 健康通信正常；当前 SDK 或服务尚不支持应用握手。"
        case "registering": return "ARL 健康通信正常；Friday 正在注册应用会话。"
        case "handshake_required": return "ARL 健康通信正常；Friday 尚未完成应用握手。"
        case "disconnected": return "ARL 连接检查失败，健康通信暂不可用。"
        case "not_running": return "ARL 尚未运行。"
        case "sdk_missing": return "本机尚未安装 ARL SDK。"
        case "disabled": return "ARL 已停用。"
        case "unsafe_configuration": return "ARL 本机配置未通过安全检查。"
        case "starting": return "ARL 正在启动，连接就绪状态待确认。"
        default: return "ARL 连接状态尚未确认。"
        }
    }

    var connectionRecovery: String {
        switch connectionPhase {
        case "connected": return "在本次任务预览中核对模型能力与授权。"
        case "upgrade_required": return "更新 ARL 和配套 SDK 后，Friday 会重新握手。"
        case "registering": return "等待注册确认；若 ARL 重启，会自动重新握手。"
        case "handshake_required": return "启动 Friday 的家庭服务，完成应用注册后再提交模型任务。"
        case "disconnected": return "检查本机 ARL 服务后重新读取。"
        case "not_running": return "在本机启动已配置的 ARL 后重新读取。"
        case "sdk_missing": return "按部署指南安装 ARL SDK 后重新读取。"
        case "disabled": return "需要使用时，在 ARL 本机设置中启用后重新读取。"
        case "unsafe_configuration": return "在本机检查 ARL 配置与文件权限后重新读取。"
        case "starting": return "等待启动完成后重新读取。"
        case "refreshing": return "等待本次检查完成后重新读取。"
        case "stale": return "重新读取连接状态；历史记录不能确认当前连接。"
        default: return "重新读取连接状态；若仍不可读，在 Mac 版检查 ARL 服务。"
        }
    }
}

struct DesktopStatus: Decodable, Equatable {
    var connection: String
    var source: String
    var deviceWrites: String
    var simulated: Bool
    var pid: Int32
    var arl: ARLStatus
    var lifetime: String?

    var failure: String? = nil
    var homeReadable: Bool { connection == "connected" }
    // 已建立的家庭会话在网络恢复期间保留当前页面。明确的授权失败仍进入设置。
    var presentsHome: Bool {
        homeReadable || (source == "miloco" && failure == "miloco_unavailable")
    }
}

enum ServicePhase: String {
    case stopped, starting, running, stopping, failed
}
