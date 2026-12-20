# Miloco 设备与状态订阅

Friday 通过本机 Miloco 的家庭目录发现设备与 MIoT 规格。同一台设备的可读属性、可写属性、通知属性和动作分别由规格决定。多通道设备保留服务 IID 和住户命名。用户界面的授权绑定 Miloco 来源、账号、家庭、设备、能力和规格版本。设备移出家庭、账号变化或能力被替换后，原授权自动失效。[小米设备接口](https://github.com/XiaoMi/xiaomi-miloco/blob/v2026.10.16/backend/miloco/src/miloco/miot/router.py)

## 读数与控制

新建家庭对话时，Friday 从当前账号的米家目录登记可见房间和设备功能，随后按问题读取设备属性。涉及控制、自动化任务或家庭模式时，对应功能仍会核对所需的设备状态和授权。

打开总览或查询房间时，Friday 重新核验账号、家庭和设备目录。同一轮刷新共用 HTTP 连接池。受管组件的 `POST /api/miot/friday/device/status-batch` 接收按设备列出的可读属性，在中枢内并行调用官方状态接口，保留每个属性的结果码、缺报和采集时间未知的标记。中枢没有该路由时，Friday 通过官方逐设备接口读取。已开始读取后发起的刷新会重新采样。

- `GET /api/home/miloco/devices` 读取所选家庭及每台设备的规格。各条目的 `authorized` 显示当前写授权。构造连接和浏览目录均不会授权设备。
- `GET /api/home/miloco/devices/{did}/properties?home_id=…&iid=prop.2.1&iid=prop.2.2` 在一次上游查询中读取同一设备的多个属性。漏报保留为空，失败保留上游结果码。固定发行版未给此次读数提供采集时刻。
- `GET /api/home/miloco/devices/{did}/reports?home_id=…&scope=…` 返回本次连接收到的纯通知属性。特殊 DID 使用 `/api/home/miloco/device/reports` 并带上 `did` 查询参数。每行保留原值、来源和 Friday 接收时间 `received_at`。推送的 `source_reported_at` 是中枢接收时间，对齐或重新核对的同一字段是中枢记录变化的时间。硬件采样时间 `measured_at` 为空。客户端刷新这些属性时只核对当前家庭和设备目录。
- 本机同源请求可以用 `PUT /api/home/miloco/devices/{did}/grants/{iid}` 保存或撤回授权。请求带目录中的 `scope`、`revision` 和 `enabled`。即使 Miloco 离线也可以凭原范围和规格版本撤回。
- `POST /api/home/miloco/devices/{did}/control` 需要 `scope`、UUID 格式的 `request_id`，以及 `values` 属性映射或 `action` 与顺序参数 `params`。同一请求号重试只读取已记录的派发结果。网关可能已经收到请求时，结果显示 `unknown`。设备的实际状态要通过独立读回或实物确认判断。

桥接设备的 DID 有时含斜线。普通设备的 `addressing` 为 `path`，仍使用上述路径。安装受管中枢组件后，这类桥接设备可通过 `addressing=query` 的固定入口使用同一套授权和控制。使用 `/api/home/miloco/device/properties`、`/device/grants/{iid}` 或 `/device/control` 并把完整 DID 放在 `did` 查询参数中。组件缺失时目录仍会显示该设备及其规格，并标记 `addressable=false`。中枢状态容器会跳过含斜线的设备路径，逐设备读回与写入走独立接口。

`GET /api/home/miloco/device/events?home_id=…&did=…` 按需读取设备完整 MIoT 规格中的事件、参数 IID 和格式。在「米家设备」里展开「事件规格」，点击「刷新事件状态」可看到该设备的订阅情况、最近收到的参数和中枢接收时间。云端 MIPS 在此版本提供属性推送，原始设备事件需要支持本地推送且已经连通的中枢网关。[小米完整规格解析器](https://github.com/XiaoMi/xiaomi-miloco/blob/v2026.10.16/backend/miot/src/miot/spec.py) [云端订阅接口](https://github.com/XiaoMi/xiaomi-miloco/blob/v2026.10.16/backend/miot/src/miot/mips_cloud.py)

![合成无线按键的事件规格、接收时间和实际参数](screenshots/miloco-device-events.png)

家庭首页将同一按键服务的单击、双击和长按合成一项“动作按键”。每种手势在规则中仍有独立的事件 IID。支持有线和无线模式切换的墙壁开关，在同一通道回报有线模式后可以控制继电器。无线模式显示动作按键，模式未知时显示“按键模式待确认”。

![示例家庭中的纯事件按键、无线模式、待确认模式和有线开关](screenshots/miloco-button-channels.png)

设备的 `delivery` 为 `unavailable` 时可查看规格；`scope_disabled` 表示设备或相关镜头已在 Miloco 停用。`local_available` 表示当前家庭有本地路由。每条事件的 `local_requested` 表示网关订阅请求已发出，`local_report` 表示当前连接已收到该事件，`last_report.arguments` 按属性 IID 保存收到的值。`local_unregistered` 表示本次未取得该主题的处理器，后端会继续重试。规格读取和打开详情都不会向设备发送动作。

## 状态变更

固定版 v2026.10.16 将米家云和本地中枢的变化写进同一个状态容器。Friday 的受管组件在该进程中为所选家庭提供 `GET /api/miot/friday/changes`。组件沿用该服务的 Bearer 认证和家庭范围，复用已有米家连接。启用步骤沿用项目部署说明中的 Miloco 受管安装和维护入口。[上游状态写入](https://github.com/XiaoMi/xiaomi-miloco/blob/v2026.10.16/backend/miloco/src/miloco/miot/state_push.py) [状态容器](https://github.com/XiaoMi/xiaomi-miloco/blob/v2026.10.16/backend/miloco/src/miloco/state/store.py)

`MilocoDevices.changes()` 提供异步迭代器。一次连接的 `open`、`property`、`availability` 带 `scope`、`stream_id` 和连续的 `seq`。来源为 `iot_push` 时记录米家推送的属性值，`iot_align`、`iot_reconcile` 表示对齐或重新核对。毫秒字段 `received_at_ms` 是中枢收到属性报告或记录状态变化的时刻。`open.property_reports=miot_proxy` 表示复用中枢现有的属性推送，多次同值上报会逐条保留并标记 `report_kind=report`。同一上报写入状态树的副本会略过。仅能使用状态容器时，相同值重复上报可能合并。

原始事件流沿用服务令牌、已启用家庭和设备成员关系。后台按有本地推送路由的设备解析规格，相同设备规格在同一次连接中复用。`event_catalog` 公布本次已申请订阅的 `event.S.E`，`device_event` 记录来自 `local_central` 的真实上报及其参数。设备详情显示上游收到这包消息的时间，硬件采样时间仍未知。一次请求使用独立的连接校验值，帧使用连接 ID 和连续序号。网关保留包、明确标记的重传、来自旧套接字的消息和重复的流帧会被丢弃。两次独立按键即使参数相同，也分别记录。对未标记重传且没有独立硬件事件标识的报告，无法判定两包是否源自同一次物理动作。[本地事件订阅与分发](https://github.com/XiaoMi/xiaomi-miloco/blob/v2026.10.16/backend/miot/src/miot/mips_local.py#L788-L827)

设备详情里的上游收包时间只表示中枢收到消息。Friday 会再核对来源、序号、事件规格与参数。若已登记参数的类型或数值范围有误，Friday 会拒收整条事件，保留同一连接中的其他读数。被拒收的事件不会出现在家庭事件记录里，也不会触发规则。健康摘要的 `rejected_events` 只保留当前家庭累计拒收数和最近一项的期望、实际类型。切换家庭或退出连接后清零。未知参数标识、来源不符或序号缺失仍须断开复核。

关闭流会释放本读者的注册，最后一个读者离开后，受管组件撤回自己持有的主题。同一设备的精确主题和通配主题均已有订阅者时，Friday 复用到达当前网关连接的报文，原订阅者继续接收。网关变更、断线或家庭切换会撤销旧连接。云端 MQTT 重连、队列溢出、状态移除或序号跳变也会产生 `gap`。消费端在退避后重新读取当前家庭，可从快照恢复此刻的状态。缺口期间的瞬时事件无法补录。组件尚未安装时返回 `bridge_unavailable`。

家庭规则可对已登记的事件选用 RuleIR 的 `event` 触发器。以设备的事件实体、事件名称和 `value=true` 表示该事件发生。要按参数值匹配，在同一个事件实体上把 `capability` 设为参数 IID，例如 `prop.7.6`，把 `value` 设为相应的布尔、数字或字符串。完整参数保存在事件记录的 `arguments` 中。只有当前连接收到的、经过 MQTT 消息来源核对且在规则时限内的报告能进入执行。同一条历史记录不能重新触发。

受管安装器先预检已安装的 Miloco 发行版本与目标路由，再安装组件和记录摘要。如果本机维护者另行改过同名文件，会保留修改并给出诊断。需要在保留 Miloco 的情况下卸载 Friday 受管组件时，先禁用项目的 Miloco 组件维护，再使用该 Miloco 后台的 Python 运行 `integrations/miloco_recovery/install.py --uninstall`。下一次已获授权的后台重启会加载变更后的路由。

## 重连后核对在线状态

普通的 `device_list` 可以一直返回 Miloco 已经持有的清单。断线时丢失的状态推送不一定会再次送达。仅重读 Friday 页面或核对目录指纹无法解决这种情况。

家庭事件订阅收到云端连通的开场帧后，由该连接管理一个目录复核任务。清单中存在离线项，或接到新的离线事件时，等 2 秒合并同批变化。任务在独立请求上调用 Miloco 的 `GET /api/miot/refresh_miot_devices`。请求前确认授权健康，前后校验账号、唯一家庭、服务地址、凭据和流代次。复核产生的清单只用于核对在线标记，不提供控制权限或属性值。过期响应和复核期间与事件流冲突的结果不直接更新页面。

同一订阅的两次请求至少间隔 15 秒。若仍有离线项或本次调用失败，按 20 秒、2 分钟、10 分钟退避，之后每 10 分钟复核一次。新上线和离线事件可打断长等待。全部在线时停止定时请求。订阅中断时撤销当前任务。复核本身不占用设备发送锁，不触发全屋属性读取。窗口收到目录变化通知后沿用正常的按需补读，控制前仍逐次检查权限及状态。

运行日志的 `miloco.directory.refresh` 阶段表示一次目录复核，成功不代表所有设备都在线。用 `tests/test_miloco_directory_recovery.py` 模拟断线、漏报、恢复、迟到的响应、家庭或凭据切换及后台退出。

## 查看每台设备的实际通信能力

在「米家设备」点开一台设备，再展开「本地控制与推送」。Friday 读取当前家庭内该 DID 的中枢记录。SDK 分别判断本地控制和本地属性推送，两者可各自成立。控制处于超时冷却期间时，SDK 会暂走云端。未安装固定版本受管组件、组件尚未加载或 SDK 无对应信息时，界面显示未知。[小米中枢路由实现](https://github.com/XiaoMi/xiaomi-miloco/blob/v2026.10.16/backend/miot/src/miot/central_hub.py#L370-L407)

![示例设备本地控制与推送分别使用不同通道](screenshots/miloco-device-routes.png)

「当前登记的推送通道」读取 SDK 收到订阅确认后保存的设备通道。云端已断开时会明确标出。单次推送包含中枢本地接收时刻。动作回执保留 SDK 给出的来源，并在 SDK 实测到往返时展示本次请求通道和毫秒数。属性读取和写入回包缺少统一的路由证据。[小米 SDK 订阅与控制](https://github.com/XiaoMi/xiaomi-miloco/blob/v2026.10.16/backend/miot/src/miot/client.py) [动作回执定义](https://github.com/XiaoMi/xiaomi-miloco/blob/v2026.10.16/backend/miot/src/miot/action_result.py#L68-L92)

固定版本的 `device_history` 记录各设备最近查过或控制过的能力标识。它没有历史测量值或设备采样时刻。Friday 的读数和时间依据见前文的属性读回与推送说明。[小米最近访问接口](https://github.com/XiaoMi/xiaomi-miloco/blob/v2026.10.16/backend/miloco/src/miloco/miot/router.py#L450-L461)

## Friday 规则读取米家推送

家庭首页和「米家设备」会显示纯通知属性的最近上报。「刷新读数」可查看新到达的值。订阅断开、设备离线或被替换后，需要等本次连接重新收到上报。米家推送、中枢对齐和重新核对使用各自的来源标记。

![示例门磁本次连接收到 false 和 0，防拆状态仍在等候上报](screenshots/miloco-property-reports.png)

家庭规则使用当前选中家庭的 MIoT 属性标识。可通知的属性在收到两次有效且数值不同的实时上报后，才能触发“状态变化”。首次连接、重连、对账和重复值可更新显示。订阅中断会使旧连接的待执行规则失效。家庭模式关联当前账号、家庭和设备授权，切换来源后需要重新核对。

灯光等设备的保持状态有新推送时可供规则短期使用。数值测量继续记录自身的采样依据。窗帘的位置和照度的采样时间缺失时，界面保留未知。桌面的相对亮度指令在加减前向同一设备读取开关和亮度。

窗帘的故障属性存在时，只有明确回报无故障，当前位置才能进入到位判断。设备返回未定义的代码时，「设备」页保留代码和可解析的上报值，详情说明无法确认到位。此值仅供排查，不用于手势、规则或控制确认。新增说明沿用已有读数，不增加设备查询。

窗帘的“最后设置”来自目标属性。显示实际开合度需要设备提供有效的当前位置。已校准的梦幻帘在同一米家家庭、设备及属性匹配时，会沿用叶片调光语义。对标记为反馈不可靠的设备，Friday 保留指令回执并把实际角度显示为待确认。体感画面按已登记摄像头在米家的房间读取唯一窗帘，房间里有多台窗帘或设备故障时，实际位置显示为未知。

## 家庭规划界面

使用原有 Friday 家庭规划界面时，在 Miloco 中选择家庭，然后点击「同步设备」即可查看各房间的读数。灯、窗帘、风扇等设备服务按本机 Friday 中逐项授予的权限进入控制和指令规划。已保存的别名和相机标定保留，含原生 DID 与匹配属性的既有灯具配置可继续使用。只保存旧平台实体名的配置需要重新绑定正式米家标识。操作回执分别显示设备报告与状态读回，实物效果仍需住户确认。

![家庭规划界面中的 Miloco 连接和同步设备按钮](screenshots/miloco-planner-connection.png)

在「播报音箱」选择「家庭屏」时，Friday 会列出当前家庭确切声明单一字符串输入的 `play-text` 动作。在「米家设备」授权该设备的对应动作后，即可把它选为播报目标。原先只保存通知实体或媒体播放器名称的配置会提示重新选择。也可选择本机扬声器或已配对的 HomePod。设备确认收到播报请求和实际听见声音是两项独立验收。

![示例家庭中已授权和待授权的播放文本动作](screenshots/miloco-panel-speech.png)

### KTV 的局域网连接

电视上的选歌、加入房间和伴奏走 Friday KTV 自有连接。Mac 上另有独立的网络音箱试听工具。选定接收器后，工具会核对其 RAOP 标识与当前地址，从同一设备的 UPnP 媒体渲染服务读取播放、静音与音量；支持 MRP 的接收器也可提供自身播放状态与音量。只有取得有效状态才会发出这一次音频。回执记录协议完成情况，房间里是否听到需另行确认。
