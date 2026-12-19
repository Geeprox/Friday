package local.friday.ktv;

/** 主屏只显示点歌和播放所需的状态。 */
public final class CoordinatorStatus {
    // 与 NAS 的电视在线窗口一致，跨过个别连接超时。
    private static final long ROOM_STALE_MS = 12_000;
    // 电视能力每三秒上报一次。至少跨过一轮上报再显示异常。
    private static final long DEVICE_ISSUE_MS = 3_000;

    private enum DeviceIssue { NONE, OUTPUT, STORAGE }

    private String dependency = "";
    private long roomSeenAt = -1;
    private boolean rejected;
    private long issueSince;
    private DeviceIssue issue = DeviceIssue.NONE;

    public void reset() {
        dependency = "";
        rejected = false;
        roomSeenAt = -1;
        issue = DeviceIssue.NONE;
        issueSince = 0;
    }

    public void observeRoom(long receivedAt, boolean outputUnavailable, boolean storageUnavailable) {
        rejected = false;
        roomSeenAt = receivedAt;
        DeviceIssue reported = outputUnavailable ? DeviceIssue.OUTPUT
            : storageUnavailable ? DeviceIssue.STORAGE : DeviceIssue.NONE;
        if (issue != reported) {
            issue = reported;
            issueSince = receivedAt;
        }
    }

    /** 只信当前房间上报。二维码可见不代表曲库、存储与电视都已连通。 */
    public void dependencies(boolean ready, boolean storage, boolean worker, boolean television, boolean invitation) {
        dependency = !storage ? "正在连接曲库存储" : !worker ? "正在连接点歌服务"
            : !television ? "正在确认电视连接" : !invitation ? "正在更新点歌二维码"
            : !ready ? "正在核对房间服务" : "";
    }

    void rejectCredentials() { rejected = true; }

    boolean disconnected(long now) {
        return rejected || (roomSeenAt >= 0 && now - roomSeenAt >= ROOM_STALE_MS);
    }

    public String text(long now, boolean hasRoomQr, boolean playing) {
        if (rejected) return "连接密钥未通过验证，请按菜单键检查";
        if (roomSeenAt < 0) return "";
        if (disconnected(now)) {
            return playing ? "房间连接中 · 本地播放继续" : "正在重新连接房间…";
        }
        if (!hasRoomQr) return "正在准备点歌二维码…";
        if (roomSeenAt - issueSince >= DEVICE_ISSUE_MS) {
            if (issue == DeviceIssue.OUTPUT) return "电视暂时无法播放";
            if (issue == DeviceIssue.STORAGE) return "电视存储暂不可用";
        }
        return dependency.isEmpty() ? "房间已就绪" : dependency;
    }
}
