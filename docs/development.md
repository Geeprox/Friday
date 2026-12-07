# 开发与验证

可选 ARL/API 通道的数据流和用量语义见[智能通道](intelligence.md)。新增回归使用合成
HTTP/WebSocket 与 JPEG、PNG，正常测试不需要真实 API Key。`tests/test_intelligence_*` 覆盖
并发预留、跨日、降级、设置和主动语音生命周期；`tests/test_ktv_background.py` 覆盖歌曲
媒体票据与可选图片故障。纯 Java 状态测试需显式 `FRIDAY_TEST_JAVA_HOME`，缺少时跳过，
不会触发系统 Java 安装器。浏览器检查使用独立示例服务，不能据此宣称真实付费调用或电视验收。

先阅读 [AGENTS.md](../AGENTS.md)，核对当前任务的实现、验证与授权范围。公共约定在[元仓库开发规范](https://github.com/lijunfeng722/friday-project-index/blob/main/docs/development.md)统一维护，本仓库保留部署、隐私、设备发现与公开历史要求。

## 开发环境

使用锁定依赖和合成测试数据。回归环境使用 Python 3.12，包括固定的抽象语法树（AST）契约检查。创建环境：

```sh
uv sync --locked --python 3.12 --group dev --extra airplay --extra nas-connection --extra privacy-playback --extra ktv
```

完整测试套件运行前，使用 `npm --prefix workers/geek ci --ignore-scripts` 安装可选 Geek 工作进程的测试依赖；完整回归的依赖参数以 [CI 工作流](../.github/workflows/ci.yml)为准。基础控制台安装仍支持 Python 3.11 及以上版本。

Python 依赖边界由 `uv run --no-sync python scripts/check_architecture.py` 检查。CI 拒绝新增循环边
和已经失效的历史例外。查看完整的静态导入图可追加 `--graph`。原生、部署和动态调用的边界由
[架构治理](architecture-governance.md)记录。

控制台、家庭资料和文件管家的 Schema 导出共用 `homeplane/schema_export.py`。
用 `tests/test_schema_exports.py` 复现现有三个入口并检查已跟踪结果。历史差异由该测试列出；
同步时核对公开文件的消费方和兼容版本，然后撤掉已解除的记录。

完整回归包含 KTV 的真实 PNG 二维码生成，因此须选择已锁定的 `ktv` extra；
`qrcode` 本身不包含 `PyPNGImage` 所需的 PyPNG。无需为运行测试启动 KTV、登录、扬声器或电视。

体感游戏的 Node 回归通过 `FRIDAY_TEST_PYTHON` 显式选择同一锁定测试环境的 Python；没有设置时才兼容本地 `.venv/bin/python`。独立源码导出与 CI 应设置该变量，不必在导出目录复制环境或建立兼容软链。这只调整测试入口，不改变用户操作或产品画面。

照片处理的 Pillow 与 HEIF 解码器由主依赖锁定；[照片处理说明](PHOTO-EDITING.md)
记录真实编解码、子进程预算和取消责任。依赖解析使用 `uv lock`，不以精确同步已有
运行环境代替锁文件更新；当前安装版和旧环境继续单独保留。

## ARL 客户端与完整宿主测试

按[桌面构建说明](FRIDAY-DESKTOP-BUILD.md)显式准备固定公开 SDK 后，可在新测试进程中
使用 `PYTHONPATH=<该输入目录>` 和 `FRIDAY_TEST_ARL_SDK_INPUT=<该输入目录>` 运行客户端
及消费者回归。SDK 只参与合成协议与回执验证；CI 也使用同一固定清单，不要求开发者私有目录。
常规 Python 导入也必须设置 `PYTHONDONTWRITEBYTECODE=1`，避免在固定输入中生成
`__pycache__`；额外文件仍会使来源核验和清理拒绝，不能用忽略缓存的方式放宽清单。

独立规划页使用的私有配置已启用 `arl_model_tasks_enabled` 时，可从仓库根目录运行
`FRIDAY_CONFIG=friday.home.json .venv/bin/python -m scripts.check_planner`。该命令向 ARL
提交两个使用合成设备的规划请求，核对卧室排除、条件控温与调光，结果写入
`data/planner-verification.json`，包含规划步骤与耗时。

Laya 的推理和有界日志归 `shared_laya_engine.py`，ARL 宿主启动、进程身份和关闭顺序
归 `shared_laya_service.py`。按安装器的无 `--apply` 清单重建最小源码目录，测试隔离加载。
有 `arl.service` 时执行宿主 RPC 身份回归，其余 Laya 测试直接使用合成引擎输入。

CI 通过 `scripts/run_ci_regression.py` 为每个回归进程创建独占的 `/tmp/fci-*`，同时将它设为
`TMPDIR`，并把 pytest `--basetemp` 放在其 `p/` 子目录。这样 SQLite 仍遵守原本的
本机临时位置校验，Unix socket 也保留短路径余量；回归期间持有锁，结束后核对来源、
Git、类型和打开句柄再回收，保留外部小型 JSON 回执。引用不明时保留现场并使 job 失败。
默认 cacheprovider 保持启用，`cache_dir` 显式设为同一独占根的 `pytest-cache/` 并随之回收。
`RUNNER_TEMP` 只保留 SDK 输入和准备回执，不直接用作 pytest 数据库目录。
本机开发仍遵守项目缓存命名空间；设置 `TMPDIR` 时须指向本任务已创建的隔离目录，
需要短 socket 的测试才使用有来源记录、可回收的 `/tmp` 例外。
该例外使用两平台都有的 `/tmp`；macOS 将其解析到 `/private/tmp`，不把该 macOS 路径写死在 Linux 测试中。
回归目录、固定 SDK 和 KTV 构建目录使用同一打开引用检查。在 macOS 上读取进程提供的
设备号和 inode，避免对其他挂载点执行 stat；在 Linux 上按目标目录扫描。已知的挂载表
回退诊断不会阻断 macOS 本地检查，未知诊断、扫描失败和打开引用都会保留现场。

Python 回归用 `sys.executable` 启动隔离子进程。Geek 安装测试只在合成目录准备测试用
`.venv/bin/python` 文件，覆盖正式安装的路径判断。KTV 测试用实际解释器启动合成 worker，
收到就绪证据后才触发取消并核对进程已回收。

打包门禁测试的稀疏合成 App 和校验回执放在正式认可的项目缓存中，以独占锁、清单及
清理回读管理；测试数据的位置不能绕过正式 App 根目录、SDK 来源或副作用检查。

`tests/test_arl_priority_consumer.py` 覆盖真实公开 SDK 的 v2 协商、首次优先级提交、回执、
上下文撤销、取消与不重放。完整宿主的身份生产器、资源租约及代次替换由原有四个集成用例
单独覆盖；它们需要显式的 `FRIDAY_TEST_ARL_PRIORITY_HOST_SOURCE`，不能把公开客户端
缺少 `friday_profile` 或 `priority_host` 当作应扩充冻结 SDK 的理由。

完整宿主集成须在全新进程中把所选、已审阅的完整 SDK 根目录置于 `PYTHONPATH`，然后
设置上述变量运行 `tests/test_homeplane_arl_planning_priority.py`。未提供时明确跳过该
宿主范围；显式输入缺接口或与已导入 SDK 不同则失败，禁止替换已导入命名空间。
原生 sealed actor 用例也要求该明确来源及其候选；源 seal、身份和授权断言继续保留。
普通 CI 不提供私有宿主组合，不能将其跳过写成宿主或真实模型验收。

默认 API 测试分别注入无外部传输的会话或调用方持有的运行时，仍检查创建/启动/关闭
次数及 API、HA 订阅原有行为。线程异常视为错误，不吞掉 socket 越界尝试来消除警告。
桌面诊断日志回归也显式注入合成会话，保留网络拒绝、日志内容及服务生命周期断言。
这些是开发与验证入口变化，无终端用户功能、使用步骤或产品截图变化。

## 验证与隐私

首页状态的生命周期回归覆盖后台创建、首次读取、过期、返回前台、手动刷新及退出取消；后台定时轮询仍暂停。此修复恢复既有首页的状态显示，不新增用户操作步骤；当前渲染证据与真实家庭验收分别记录。

常规测试不创建真实家庭会话，也不运行真实模型或硬件。使用隔离临时目录，生成证据放在 `.artifacts/`，公开前分别检查源码工作区和独立导出的源码副本。

聚类挂起回归先等待合成子进程完成冷导入，再交给原有识别进程管理器运行；包含超过工作预算的
启动延迟样例，避免导入时间耗尽预算而误测其他分支。工作时限、停止与回收预算及未确认退出断言保持不变。

KTV 的 HTTP 协议夹具关闭后台健康刷新，完整就绪断言前须用原有文件和数据库探针更新证据；
同时验证过期证据被拒绝。保留生产健康有效期及全部就绪闸门，慢测试不能靠放宽门槛通过。
手机状态读取在同一个 SQLite 快照内查询协调会话，避免与电视心跳的提交互相等待。
隔离回归使电视心跳在手机持有读事务时进入提交，并校验两边都能完成。用户操作和界面无需调整。
手机回到前台时独立请求房间快照。遇到短时连接故障，快照在常规长轮询以外退避重试，
恢复后回到常规校准间隔。隔离回归覆盖长轮询挂起时的重试和页面隐藏时的取消。

ARL 迟到回执测试用事件明确扣住提交和取消返回，分别触发 deadline 与调用方取消，
验证 busy 锁及无积压后再等待真实工作线程退出，不用固定休眠猜测线程调度。

运行事件使用固定、有界的事件码，不记录凭据、原始转写、媒体、原始名称或异常正文。隐私测试应验证实际数据边界，不能只检查界面提示文字。

## 跨仓库交付

新增人工提交、解释性注释和协作规范正文使用中文，保留必要的文件名、命令与技术术语。运行 `python3 scripts/check_dev_policy.py check` 检查当前约定；有明确任务基线时用 `--base` 核对新提交，保留旧历史和上游信息。

新增用户可见能力或操作变化时同步用户手册的步骤、限制和 FAQ；架构、接口、授权或部署变化时更新对应技术说明和必要 Mermaid 图。涉及依赖安装器时同步用户手册的下载副本与 SHA256 清单，涉及跨仓库维护入口时更新元仓库。纯内部变更说明无用户文档影响及理由。

PR 模板记录三类文档影响，检查工作流验证固定版本的规则和新增人工提交；注释质量、文档覆盖与真实设备效果仍由审查和对应实测确认。
