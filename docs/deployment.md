# 部署自己的 Friday

Linux x86_64 CPU 适配的独立环境、ARL 入口、验证范围和平台边界见[Linux CPU 运行时](linux-runtime.md)。

## 1. 基础控制面

安装 Python 3.11+、uv，克隆后运行 `./scripts/install-home.sh`。基础环境仅包含
Web 控制面与合成示例，不下载模型、Miloco SDK 或家庭数据。

`./bin/home doctor` 报告当前依赖与连接边界。`./bin/home serve` 在
`http://127.0.0.1:8740` 提供 Console。默认只读示例不能控制真实设备。

独立语音服务使用 `friday.live.example.json` 作为家庭配置模板。复制为私有的
`friday.home.json`，将 `miloco_url` 指向本机已绑定账号的 Miloco，然后用
`FRIDAY_CONFIG=friday.home.json ./scripts/start-legacy.sh` 启动。桌面和控制台通过「连接」选择米家家庭。
原有 `scripts/start-stack.sh` 也可沿用。它在官方 Miloco 环境启动同一规划页，Miloco 服务独立管理。仍保有旧项目内置后台且未安装官方 CLI 时，该入口继续一起启动和关闭两个本地进程。

### 米家授权过期怎么办

若 Friday 提示需要重新授权，打开本机 Miloco 控制台，在米家中重新绑定原账号并核对所选家庭。回到 Friday，点「已完成授权，重新读取」。在常驻服务中，授权恢复后也会自动重读。先检查房间和设备数量，再看最新读数。主动断开后需要手动连接。

本机有连接记录时，米家授权仍可能过期。若只是网络暂时中断，先等连接恢复。不要清除配置或反复提交设备指令。

![模拟授权失效时的恢复入口](screenshots/miloco-reauthorize.png)

### 自动化和提醒为什么能分别打开

“自动化”先显示场景，打开“自动运行”或新建规则时再读取设备与授权。点“一键场景”查看已保存的场景，点“自动运行”管理规则。两份列表分别加载。若场景暂时无法读取，可直接查看规则，或点“重新读取”。授权和运行是两个独立操作。

![示例家庭中的自动化工作区](screenshots/automation-overview.png)

“家中提醒”显示监测状态和最近事件。“看护记录”的镜头状态、提醒、录像索引和通知各自更新。列表为空与监测暂停是两种状态。切回窗口会重新读取。

### 为什么总览只显示部分读数

按设备展开“设备状态”，点“查看全部米家属性”。也可从“米家设备”搜索目标，打开后点“刷新读数”。多区域传感器的各区时长在这里读取。个别属性返回错误时会保留返回码，其他属性仍可用。先核对具体属性是否获准读取。仅当家庭账号提示授权失效时再走重新授权流程。

### 为什么摄像头在暂停列表里

仍属于所选家庭、但暂停接入的镜头只显示房间和名称，不提供预览和控制。此状态与已接入镜头关闭或全局暂停感知分开显示。进入页面不会恢复接入。

![示例家庭中的暂停接入列表](screenshots/camera-suspended.png)

### 首页怎样看四路状态

在「我的家 → 家庭感知」逐路查看识别、延迟和视角。选择一行打开对应的摄像头页面。首页不会请求预览画面，也不会开启已关闭的镜头。页面中的毫秒数从摄像头数据到达本机算到识别完成，不代表语音响应时间。

「2 / 3 台感知中」表示当前有三个未关闭的镜头，其中两个正在识别。第四个镜头若已关闭，会单列「已关闭」。视角受限时即使识别仍在运行，画面也可能看不到需要关注的区域。连接、恢复和关闭期间不会沿用上次的延迟。

![合成家庭中的四路状态](screenshots/friday-camera-status.png)

[查看手机深色外观](screenshots/friday-camera-status-mobile.png)

### 如何确认正在看示例家庭

状态栏显示「示例家庭 · simulated」。首页按玄关和客厅列出示例设备，灯和入户门的开关状态来自模拟数据。模拟连接中断时显示不可用，不会向真实家庭发送操作。

### 为什么云台不再向同一方向移动

自动巡航只走当前镜头用实际画面验证过的路线。手动转向后等待画面稳定。若同一位置连续看到稳定画面且没有位移，Friday 会停止向该方向重复驱动，可反向退出。重连或重启后仍会保留同一镜头、同一定位参考下最近的无位移记录。软件根据画面判断位移，无法读出机械角度。若听到异常响声，先停止巡航。

### 摄像头状态与间歇感知

在“互动控制 → 对镜头说话”查看全屋镜头状态：

- “识别中”计入可用镜头；“画面正常 · 感知延迟”表示仍有新鲜预览，但感知结果没有及时更新，暂不计为可用。
- “感知恢复中”表示识别程序正在恢复；“连接中断”或“画面已中断”且没有新鲜预览时，再检查摄像头连接。
- “镜头已关闭”保留用户的隐私选择。不要通过反复开关镜头或重启来掩盖感知延迟。
- 状态读取失败会撤下旧的可用读数。服务恢复后自动读取，页面刷新不代表镜头或感知已经恢复。

在摄像头详情中点击「查看实时画面」，镜头识别到稳定手势时，画面下方会显示对应名称，例如「拇指向下」。可以在动作练习中查看保持进度。

![摄像头详情使用合成画面展示识别结果，预览下方显示「刚识别到拇指向下」](screenshots/camera-preview-gesture.png)

**怎样用语音唤醒镜头？** 开启语音控制后，说出设置里的唤醒词，默认是 Friday。自动跟随模式
下，收到唤醒词的镜头会根据当前画面确认人物，画面无人时短时查看两侧。看向稳定画面的镜头
说出指令时，Friday 也可以根据确认的注视接收。要使用已关闭的镜头，请先在米家打开它。

在摄像头详情用「语音与手势」暂停或恢复这台镜头的家居互动。其他镜头、该镜头的预览和独立启用的监测照常运行。设置在重启后保留。恢复后重新说一次指令，或先放下手再重新做动作。

![摄像头详情显示语音与手势开关，合成示例](screenshots/camera-interaction-settings.png)

**运动训练时可以保留窗帘手势规则吗？** 可以。进入体感游戏后，主镜头和登记在同一房间
的副镜头暂停设备手势。退出游戏后，先放松手臂，再重新做一次绑定动作。家庭语音和其他房间的
设备手势继续可用。镜头归属以自己的房间登记为准。

**为什么能看到画面，互动却时断时续？** 采集和感知分别计时。房间配准、
人物识别或隐私状态读回耗时较长时，感知结果可能超过原有 1.5 秒有效期。
过期结果不能用于动作或异常判断。处理方式是减少帧的等待和重复解码，保留
新鲜度门槛，并分别核对画面连续性、感知连续性和实际使用效果。

下图使用固定合成输入，不连接设备；参见[感知状态示例](../fixtures/homeplane/camera-perception.html)。

![互动控制中的画面、感知延迟和镜头关闭状态（合成示例）](screenshots/camera-perception-status.png)

### 自动回到房间视角

已经登记并允许云台接管的镜头可为已有的米家预置位保存一张空房参考。光线变化较大的房间可以在同一预置位加最多两份备用参考。处于自动模式且空闲时，镜头发现覆盖偏离会尝试返回。新画面确认覆盖后，状态才显示房间视角可用。手动接管、互动、游戏和待复核事件优先。

```sh
python -m homeplane.embodied.camera_view_reference --camera "$camera_id" --preset "$preset" < "$reference_jpeg"
python -m homeplane.embodied.camera_view_reference --camera "$camera_id" --preset "$preset" --alternate < "$alternate_jpeg"
python -m homeplane.embodied.camera_view_reference --camera "$camera_id" --preset "$preset" --additional < "$additional_jpeg"
```

在摄像头识别环境运行，先把镜头标识、预置位编号和自己的空房 JPEG 路径填入上述变量。需要移除某份备用参考时，将该份的选项与 `--clear` 一起使用。已有参考继续使用原镜头登记和预置位，换机或更换预置位后需重新确认画面。

## 2. 准备 Miloco

运行 `python3 scripts/setup-dependencies.py plan`，查看本机工具、Miloco CLI 和目标版本。模拟器可独立运行。要连接自己的米家家庭，使用已经登录的 Miloco，或在支持的 macOS、Linux 主机准备官方固定版安装器。

```sh
python3 scripts/setup-dependencies.py prepare
```

工具校验官方下载的字节后才生成 `data/deployment/miloco/v2026.10.16/install.sh`。已有同版本安装器会再次校验。离线准备可传入 `--installer /path/to/install.sh`。准备操作到这里结束，服务启动和登录各有单独的步骤。

需要安装或升级时，阅读[固定版本平台指南](https://github.com/XiaoMi/xiaomi-miloco/blob/v2026.10.16/scripts/install-guide.md)，按实际宿主选择 OpenClaw 或 Hermes。以下展示 OpenClaw 的准备阶段。

```sh
./scripts/install-miloco.sh data/deployment/miloco/v2026.10.16/install.sh --agent-platform=openclaw --agent-prepare
```

按上游输出打开本机页面，完成小米账号绑定，再按同一平台指南运行 `--agent-finish` 及所需参数。Friday 的安装入口复核脚本摘要，并在官方安装阶段成功后登记授权恢复组件。需要查阅离线指南时，`python3 scripts/setup-dependencies.py miloco-source` 会核对版本对应的 Git 提交并返回源码目录。已有可用家庭服务的日常启动不重复安装。桌面会读取官方 Miloco 运行配置里的本机凭据路径。通过 `MILOCO_HOME` 或部署专用凭据路径指定的独立实例仍然优先。

## 3. 摄像头与媒体

摄像头使用各自的 SDK、媒体协议及家庭授权。旧版兼容服务的地址和绑定检查只用于对应的媒体入口。

控制面可选的媒体解码依赖：`uv sync --locked --no-dev --extra camera-media`。
原生 SDK 不打包到本仓，按上游许可证及平台限制安装。不要将旧版本 SDK 的一次成功
扩展为新版本兼容性保证。`homeplane/embodied/runtime-manifest.json` 仅是可选组件的
版本/摘要参考，不是已经安装或授权的证明。

## 4. 设备、房型、Agent

从旧版升级时，Friday 保留私有设置里的 HA 来源。请在本机 Miloco 完成小米账号授权，然后在 Friday 的连接设置选择米家家庭。

Friday 通过米家授权家庭目录识别设备和房间，按 MIoT 规格区分可读属性、可写属性、通知和动作。多个同名对象需选择具体设备。动作使用已登记的家庭和设备标识，属性或动作无法对应时显示不可用。

[房型导入](layout.md) 使用你自己的米家导出，默认不包含房型、方向或设备坐标。
可选 ARL 只连接你自己的实例；`scripts/install-arl-sdk.sh /path/to/ARL` 安装本机 SDK。
ARL 不属于基础依赖，缺少可信身份/任务契约时模型功能明确不可用，确定性控制可独立运行。
桌面应用会向既有 ARL 注册名称、图标与场景，并维持会话；注册本身不运行模型。
应用平台版本要求、场景套餐及界面连接字段见 [ARL 应用会话](arl-application.md)。

摄像头、人物识别和动作实验主要面向 macOS，并需要独立的本地模型、原生构建和 SDK。
`uv sync --locked --extra vision --extra camera-media` 只安装声明的软件依赖，不下载
模型或获取授权。`python3 scripts/embodied/runtime.py --check` 列出缺失输入，
`--build-native` 编译当前主机的 Vision worker 与摄像头 socket helper，不安装或启动它们。

可选声音复核使用 macOS SoundAnalysis，不下载第三方声音模型。源码部署可通过
`python3 scripts/embodied/runtime.py --build-sound` 显式编译到本机可选运行环境；编译
不会开启摄像头、声音输入或运行分类器。随后在“家中提醒 → 监测设置”开启声音复核。
首次处理已授权镜头的声音时，才核对系统分类器实际提供的类别。构建中间文件使用
用户指定的 CodexBuilds.noindex 缓存；声音原始数据只在有界内存中处理。

可选的 [本机画面复核](local-video-review.md) 使用独立、按需加载的 MLX 子进程。
默认关闭，不随基础部署下载模型或开启监测。

### 米家一键场景与自动化

「自动化 → 一键场景」显示 Miloco 当前账号所选家庭的手动场景。通过本机接口 `GET /api/home/miloco/scenes` 读取场景目录、家庭范围及各场景的授权状态。上游家庭目录只提供场景 ID 和名称，编辑内容、涉及的设备及其状态需在米家核对。

同一家庭的同名场景通过各自的稳定 ID 区分。允许单个场景时，页面使用 `PUT /api/home/miloco/scenes/{scene_id}/grant` 提交目录返回的 `scope`、`revision` 与 `enabled`。运行使用 `POST /api/home/miloco/scenes/{scene_id}/trigger`，另带一次请求的 UUID。Friday 校验当前账号、所选家庭、场景及其本机授权；同一 UUID 的结果保存在本机，未收到回复时显示结果未知。接受回执只表示 Miloco 已接收请求。固定版本的场景创建接口返回 HTTP 501，新场景请在米家创建。[小米官方场景接口](https://github.com/XiaoMi/xiaomi-miloco/blob/a48c1812562e786806647ca06abf02c0a3226485/backend/miloco/src/miloco/miot/router.py)

| 类型 | Friday 接入范围 |
| --- | --- |
| 米家手动场景 | 当前家庭的场景列表、允许或撤回单个场景、触发及本机请求回执。 |
| Friday 规则与计划 | 「自动运行」管理自有规则和计划。「其他平台的规则」展示已导入的米家与极客版记录。 |
| Miloco 规则与任务 | 「Miloco 规则与任务」显示该服务保存的规则与任务、完整定义、逐规则与全局日志、IoT 诊断、任务记录/归档和汇总。在条目详情可创建、修改、启停或删除，也可触发已有规则、编辑任务动作和维护进度、事件、计时记录。 |

官方接口按类型分别定义。[Miloco 规则路由](https://github.com/XiaoMi/xiaomi-miloco/blob/a48c1812562e786806647ca06abf02c0a3226485/backend/miloco/src/miloco/rule/router.py) · [Miloco 任务路由](https://github.com/XiaoMi/xiaomi-miloco/blob/a48c1812562e786806647ca06abf02c0a3226485/backend/miloco/src/miloco/task/router.py)

Friday 通过 `GET /api/home/miloco/automations` 提供服务目录，两个分类使用 `rules` 和 `tasks`。条目详情位于 `/{kind}/{id}`，运行日志与记录位于 `/{kind}/{id}/history`。服务汇总、规则日志和诊断分别位于 `/tasks/summary`、`/rules/logs` 和 `/rules/iot/diagnostics`，任务记录可通过 `/tasks/{id}/record/compute` 计算。以上相对路径均接在目录地址之后。Miloco 原生库没有逐条家庭字段，界面标明服务来源。

管理表单将 `scope`、`pause_generation`、`revision`、`request_id`、`operation` 和 `arguments` 原样发到条目的 `PUT /grant` 与 `POST /execute`。授权只适用于当前内容与 UUID，派发前重新核对家庭和条目，服务返回部分成功或指令结果未知时保留原回执。Miloco 生成新规则 ID，新建规则时授权目标是父任务。规则手动触发运行进入条件的动作；任务通过启停和规则运行，官方没有直接运行整个任务的接口。任务启停或删除返回的 `agent_pending` 由原调度器处理。[小米任务记录接口](https://github.com/XiaoMi/xiaomi-miloco/blob/a48c1812562e786806647ca06abf02c0a3226485/backend/miloco/src/miloco/task_record/router.py)

## 5. 验收顺序

依次记录基础服务健康 → Miloco 的小米账号绑定 → 授权家庭的目录与 MIoT 属性读取 → 自己的户型导入 →
单设备动作预览/授权 → 实际用户确认 → 可选摄像头/音频/模型。发现、注册、HTTP200、
ACK、playing 或帧数都不能证明物理效果、音画同步或识别准确率。

## 6. 设备控制权限

米家账号绑定后可读取已授权的设备。首次连接可以先查看状态。
控制范围由本机操作员单独设置，不能通过登录回调或发现结果扩大权限。

在控制台打开“米家设备”，选择设备并给需要的属性或动作授权。授权绑定当前家庭、设备、IID 和规格版本。日常控制、语音和手势会复用这些授权。其中，设置亮度需要同时授权同一照明服务的电源与亮度属性。窗帘的目标位置可以写入，位置到达则从设备单独回报的当前位置核对。设备规格未说明常用操作的含义时，可以在米家设备页按精确 IID 查看或操作。

在基础设备详情中，可以先预览已授权的电源、色温或空调模式，再按计划执行。结果待核对时，点击「重新读取状态」查看设备回报。[色温调整预览（合成家庭）](screenshots/miloco-console-action.png)

“连接 → 高级连接设置 → 家庭数据”可暂停或恢复 Friday 的家庭控制，包括设备、场景及本机待派发的 Miloco 管理操作。只包含场景或任务的家庭也可暂停。恢复后需重新发起操作。已经在 Miloco 启用的规则和外部定时器继续按原配置运行。界面分别显示中枢接受、属性读回和实物确认。缺少采样时间的读数供人查看，依赖时效的自动化需等待合格的上报。

### Miloco 摄像头授权的后台恢复

本机使用 Miloco 共享登录时，Friday 只保留客户端、账号和区域绑定。Miloco 负责续期。预览、控制和采集建立连接前只读当前访问凭据，不保存刷新凭据。独立米家登录仍可单独使用。迁移现有同账号国内配置时，先停止旧的摄像头服务，使用设备运行环境的 Python 调用 `homeplane.embodied.miot_session.MiSession().bind_miloco()`。迁移前须配置正确的 `FRIDAY_EMBODIED_DATA`。账号或客户端不一致时不替换绑定。

同一账号在 Miloco 重新登录后，下一次连接自动使用新凭据。短暂降级期间仍可使用尚未过期的凭据。数据库不可读、账号变化或凭据已过期时停止新连接，不切回旧授权。官方程序如变更私有库接口，应先核对版本再更新适配。以下后台组件适用于可安装该组件的 Miloco 源码环境。

使用前述固定版安装入口，按官方指南完成账号绑定。在已有 Miloco 部署上，可一次性运行 `python3 integrations/miloco_recovery/lifecycle.py enable` 接入相同流程。这些命令在实际运行 Miloco 的用户账号下执行。

安装成功后，macOS 的 launchd 或 Linux 的 systemd 用户定时器保管维护任务。兼容的网页升级、命令行重装和虚拟环境替换都会在安装结束后得到检查，通常在两分钟内补回组件；若当前受管后台正在运行，只为新组件重启一次。Linux 需有可用的 systemd 用户管理器。组件保存在用户数据目录，安装完成后可以移走 Friday 源码。巡检随 Miloco 的账号生命周期启动和退出，复用其串行续期和退避逻辑。每分钟检查一次；续期逾期且超过 20 分钟没有进展，连续两次确认无换票任务和待确认的换票记录，才重新启动续期循环。两次停滞恢复至少间隔两小时。已退出的续期任务会在下次检查后重新创建。

小米明确拒绝续期时，macOS 通过通知中心提醒，Linux 桌面使用登录用户的通知总线和 `notify-send`。通知成功后，同一次失效只提醒一次。确认账号恢复后，巡检清除这次记录。无桌面的主机可在 Miloco 网页查看绑定状态。

本适配器针对带授权健康状态的 Miloco v2026.10.16。安装器校验接入位置并支持重复执行。遇到上游不兼容的续期接口会保留原包并记录 `check_failed`。macOS 可查用户目录下的 `Library/Application Support/Friday/miloco-components/maintenance.log`，Linux 可查 `journalctl --user -u local.friday.miloco-components.service`。

## 家庭状态暂时没有更新怎么办

**切换页面后需要重新登录吗？** 离开页面取消读取不会清除家庭连接。已建立会话遇到网络波动时，Friday 在原页显示恢复提示。账号解绑或凭据失效才需要重新核对登录。单个属性的权限错误仅针对相应读数。若多台设备同时读不到，先核对 Miloco 的账号绑定、中枢连接以及服务日志里的本地超时和重连记录。中枢会话重连期间，设备读回可能变慢。

更新受管组件时，维护任务只重载原来运行中的 Miloco 服务，停服后留出 22 秒释放中枢会话。若升级中断，下轮检查会依据本机记录补启动。用原有的 `lifecycle.py enable` 入口更新组件，确认 `miloco-cli service status`、本地中枢建联以及具体设备的读回结果。

米家目录已连接时，部分设备仍可能显示“待更新”。窗口可见时会自动接收状态变化并补读。点击“刷新状态”会重新读取全屋属性，可能需要等待慢设备完成。单台没有读数时，可在“米家设备”核对原始属性和在线情况。

## Mac 录像共享掉挂怎么办

使用常驻服务并保存 SMB 录像地址后，启动时及运行中每分钟核对服务器和共享路径。缺少挂载时借用 macOS 保存的会话以只读方式恢复，临时故障按 30 秒到 5 分钟退避。已挂载的共享保持原状态。认证被拒后自动挂载会暂停。可在 Finder 重新连接原共享，再打开“回看”复核。不影响单独配置的文件服务或本地目录。
