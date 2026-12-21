# Friday

Linux x86_64 CPU 适配的独立环境、ARL 入口、验证范围和平台边界见[Linux CPU 运行时](docs/linux-runtime.md)。

一个本地优先的家庭控制面：在同一界面查看米家房间、设备、自动化、摄像头和私有录像。Agent 可协助部署依赖、解释状态并生成操作预览；实际控制仍由本地权限与设备能力校验决定。

Friday 不包含任何真实家庭的设备清单、户型、方向、成员、录像或登录状态。首页可直接查看房间与设备总数、打开设备列表或调整户型。尚未导入户型时，首页按房间列出设备和读数。选择设备即可打开详情。进入首页或设备页先显示设备列表，优先更新开关、温度等主要状态。看到“待更新”表示对应读数尚未返回。开关所需的状态到齐后即可操作，无需等全屋更新完。窗口打开时，米家上报的变化会自动更新。若顶部提示“更新失败”，可点“刷新状态”重试。示例家庭标有 simulated。

[桌面首页](docs/screenshots/friday-home-rooms.png) · [深色首页](docs/screenshots/friday-home-dark.png) · [手机首页](docs/screenshots/friday-home-mobile.png) · [四路状态](docs/deployment.md#首页怎样看四路状态) · [恢复米家授权](docs/deployment.md#米家授权过期怎么办) · [Friday KTV](docs/ktv-development.md#电视开场与演唱) · [四路识别验证](docs/development.md#四路识别与可用时间)

## 五分钟运行示例

需要 Python 3.11+ 和 [uv](https://docs.astral.sh/uv/getting-started/installation/)。在项目根目录执行：

```sh
./scripts/install-home.sh
./bin/home doctor
./bin/home serve
```

打开 **http://127.0.0.1:8740**。默认使用合成 Simulator，无需 HA、米家账号、模型或硬件。实际安装耗时取决于网络和主机。服务仅监听本机，不要直接转发到公网。

## 让 Agent 帮助部署

把下面这段交给你的编程 Agent，并让它在仓库根目录工作：

> 阅读 AGENTS.md、docs/deployment.md 和 docs/privacy.md。运行 python3 scripts/setup-dependencies.py plan，核对本机环境和 Miloco 目标版本，再安装 Friday。使用已授权的 Miloco 接入米家家庭。需要部署或升级 Miloco 时，先准备经过校验的官方安装器，再按对应平台的指南操作。分别记录安装、登录、设备状态读回和实物验收。

```sh
python3 scripts/setup-dependencies.py plan
python3 scripts/setup-dependencies.py prepare
```

`prepare` 把通过 SHA-256 校验的官方安装器保存到项目的私有部署目录。需要安装时按[部署指南](docs/deployment.md)操作。

## 连接自己的家庭

1. 在 Miloco 官方界面登录小米账号并选择自己的家庭。
2. 打开 Friday 核对米家设备目录、房间和当前读数。相同名称的设备按登记标识区分。
3. 米家设备可用的属性、事件与动作取决于该设备的 MIoT 规格、账号授权和连接状态。
4. 在米家取得自己的 BakeData/楼层 JSON，再用 `scripts/embodied/import_home_layout.py` 预览与导入。缺失设备坐标保持未放置，不生成猜测户型或朝向。
5. 摄像头、麦克风、人物识别、自动运行、云端模型与播报是可选功能，需要单独配置和授权。发现设备不会启用动作。

[能力与限制](docs/capabilities.md) · [房型导入](docs/layout.md) · [架构](docs/architecture.md) · [隐私](docs/privacy.md)

可在“设置 → 智能服务”选择 ARL · Codex、OpenAI API、API 优先或仅本地功能，分别配置
每日请求、文本 Token、图片与语音上限。额度不足时按设置回退，基础设备控制、规则和
KTV 播放保留。云端语音输入与逐曲背景各自单独开启，见[智能通道与用量](docs/intelligence.md)。

## 日常使用

在“设备”展开设备状态，点“查看全部米家属性”可按需读取该设备的分区、持续时间等详情。日常列表按上报更新，并补齐过期读数。首页点“自动任务”可直接查看自动运行状态、待检查的任务和规则。[页面示例和常见问题](docs/deployment.md#自动化和提醒为什么能分别打开)

切换“互动控制”“家庭游戏”“米家设备”“家中提醒”和“看护记录”时，顶部显示当前家庭的连接状态。首次进入会先核对连接。已连接的 Miloco 短暂中断时，窗口保留当前页面并等待恢复。若提示账号授权失效，再到设置重新授权。个别属性没有读数时，可在“米家设备”核对原始回报，详见[连接排查](docs/deployment.md)。

- **我的家** 按导入户型显示立体房间。在房间内点灯泡，或在房间旁开关设备、调节空调设定温度、开合或停止窗帘。小屏上的成组操作排在户型下方。点「陈设示意」可隐藏示意家具。没有安装坐标的设备只归到房间，房间灯泡表示快捷开关，位置不代表实际安装点。
- **还原陈设** 在「我的家」打开[陈设编辑器](docs/screenshots/furniture-editor.png)，选择房间并添加家具。已开启且正在识别的镜头可生成草图。按房间轮廓核对位置、大小和朝向，点「保存到户型」。详见[使用说明](docs/deployment.md#怎样从摄像头还原家具)。
- **设备** 默认显示可操作设备。搜索名称或选择「所有类型」能找到传感器。[设备页](docs/screenshots/console-dark-device.png)和[米家目录](docs/screenshots/miloco-directory.png)使用示例数据。灯光、电路开关、窗帘、空调和摄像头采用对应控件。可配置按键按注册模式区分动作触发与电路通断。点设备名称可展开详情，再点一次收起。空调的加减按设备支持的温度步进调整。窗帘未能确认到位时，可展开查看[设备上报值和状态码](docs/screenshots/cover-report.png)。
- **米家设备**（设备 → 米家设备）按房间、名称或型号搜索当前家庭。打开设备可核对每条 MIoT 属性的原始读数、单位及 IID。可写属性和动作各自授权，按规格填写参数后执行，页面显示 Miloco 回报。可随时撤销单项授权。需要核对属性变化时点击“刷新读数”。设备页的“事件规格”可查看中枢公开的事件 IID、参数类型及单位。[模拟设备页](docs/screenshots/miloco-device-capabilities.png)
- **互动控制**支持语音、手势和指向设备。已授权且打开的镜头可同时收音。说出配置的唤醒词，或在确认注视时直接说出指令。处于自动跟随模式的收音镜头可在唤醒后根据新画面转向。
  说“打开台灯”时先找收音镜头所在的房间。跨房间请说出房间和设备名，例如“打开书房台灯”。有多个匹配项时，Friday 会请你说得更具体。
  标记位置时自动选中唯一的镜头，有多个镜头时可选择，镜头关闭时由用户主动打开。状态读取中断后保留已收到的语音结果，可以在原页重新读取。
  单人可自动成为操作者。多人时持续比 OK 可以选择自己或接管，再放下手进行已绑定的动作。体感游戏期间自动暂停同房间镜头的设备手势，退出后放松手臂即可重新使用。
  可在摄像头详情用「语音与手势」暂停单台镜头的家居互动。已配置房间参考的自动镜头可用米家预置位回到已确认的覆盖范围。画面正常但感知结果过期时单独显示感知延迟。参见[摄像头状态与操作说明](docs/deployment.md#摄像头状态与间歇感知)。
- **自动化**：运行米家提供的手动场景，管理 Friday 自有规则。外部名称和配置快照保留来源，重建规则需要先处理原有规则；不声称直接编辑上游自动化。
- **看护记录**：查看各镜头感知状态、当日镜头和重点区域覆盖、近期观察及重点原片。打开「看护记录」选择日期，展开单路明细查看断流和识别延迟。可配置重点原片自动留档、活动复核和微信群额外感知来源。在工作台「通知设置」选择 Slack、企业微信、Telegram 或 Notion 目录，以及发送时间和可选查看请求。从「摄像头」可开启自动巡航，重点事件会临时保持当前视角。详见 [看护 MVP](docs/care-mvp.md)。
- **回看**：Mac 后台服务自动检查并恢复已保存的 SMB 录像共享，新挂载使用只读模式。回看时静音播放本机保护预览，支持时间线定位和后续片段预取。默认整帧保护；选择性遮挡需要本机模型与相应许可，见[隐私回看](docs/privacy-playback.md)。
- **人物**：相似的匿名观察形成待确认组，可核对、拆分、合并和撤销。归组不是身份认证，登记姓名仍需本人确认。

设备报告、接入成功与实际物理效果分别展示。摄像头授权、网络连接、镜头遮蔽和暂停也分别表达；后台恢复不会开启已关闭镜头。

浏览器返回键可回到上一个页面。Web 控制台和 macOS 窗口跟随系统外观和减少动态效果设置。[深色设备详情（合成示例）](docs/screenshots/console-dark-device.png)

- **家庭游戏 → 家庭 KTV**：电视开房后扫码点歌。Mac 上可管理歌单、制备进度、音源授权、缓存和逐曲背景；电视在内网检查家庭 NAS 发布的已签名更新。见 [KTV 使用与部署](docs/ktv-development.md)。

## 开发与验证

```sh
uv sync --locked --python 3.12 --group dev
.venv/bin/python -m pytest -q --basetemp=/tmp/friday-tests
.venv/bin/python scripts/check_architecture.py
node --test tests/audio.test.mjs
.venv/bin/ruff check --select E9,F63,F7,F82 homeplane friday scripts tests
python3 scripts/audit_publication.py
```

Node.js 24.5+ 用于 JS 测试及可选米家极客版 worker。首次使用 worker：`npm --prefix workers/geek ci --ignore-scripts`。Miloco 原生 SDK、ARL 私有候选包与真实硬件测试需要额外本机输入，缺失时会明确跳过对应外部集成测试。默认开发测试不需要家庭凭据。

完整媒体回归还需安装 FFmpeg（包含 `ffprobe`）：macOS 使用 `brew install ffmpeg`，
Debian/Ubuntu 使用 `sudo apt-get install ffmpeg`。CI 会安装它们并执行真实合成媒体检查；
本机缺少工具时，相应集成测试明确跳过。

macOS 桌面源码位于 `native/FridayDesktop/`，用 SwiftPM 构建；[桌面构建说明](docs/FRIDAY-DESKTOP-BUILD.md) 说明本机运行环境与签名边界。基础 Web Console 支持 macOS/Linux，无需桌面打包。

页面与组件的布局、交互和视觉约定见[设计规范](DESIGN.md)，后续界面扩展沿用同一套规则。

开发和 CI 使用显式准备、逐文件校验的固定公开 ARL SDK 输入；准备与清理步骤见桌面构建说明，公开客户端和完整宿主的测试边界见[开发说明](docs/development.md)。这不会安装 ARL 宿主、模型或修改已有 Python 环境。

LG TV 菜单栏、电源和系统音量工具由独立项目维护。[LGTVMenu](https://github.com/Geeprox/LGTVMenu)

代码采用 [MIT](LICENSE)。外部服务、SDK 与模型保持各自许可，见 [第三方声明](THIRD_PARTY_NOTICES.md)。Miloco、HA、ARL 应用和模型权重不随 Friday 分发。桌面候选可附带经来源与摘要校验的 MIT ARL Python SDK；它只提供客户端与共享契约，不包含 ARL 宿主、模型或账户材料。
