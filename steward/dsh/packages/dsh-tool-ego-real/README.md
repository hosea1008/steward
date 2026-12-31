# Real robot tools

The default export and `./provider` implement the workstation admission API used by the native `ego-real` profile. `./motion` registers `query_locations`, `query_materials`, `run_composite_skill`, `get_navigation_state`, `navigate_to_pose`, `move_for_duration`, `get_lift_state`, `lift_move`, `wam_operate`, `arms_zero`, `control_gripper`, `record_arms_position`, `list_arms_positions`, `load_arms_position`, `ego_state` and `body_stop` for the real console's native overlay. The model calls existing tools directly; registrations use the normal guarded tool pipeline and are disposed with their plugin.

For recorded turns only, the console loads `./inference-timing` to timestamp main agent model streams. The private JSON subprocess emits one `steward_inference` start per attempt and a terminal status when the stream closes. The attempt number resets with the turn. These events contain no prompt or response content and do not enter the model context or DSH session log.

The console overlay loads `./motion-provider` as the `ctx.ego` provider and `./motion` as its tool consumer. Only the provider receives `endpoint`, a private `token`, and `timeoutMs`; the tool plugin has no connection configuration. The provider exposes the optional `EgoMaterials`, `EgoMotion`, `EgoNavigation` and `EgoManipulation` interfaces declared in `@steward/dsh-ego`, plus cached `summary` and turn-scoped `stop`. It reuses the Ego HTTP client base, but Motion does not implement the base client's other Ego API endpoints. The overlay disables the workstation provider and tools and does not load the simulation bundle. A provider registration alone exposes no model tools.

The console owns the loopback Motion runtime and passes connection settings in its per-turn overlay; neither the token nor device credentials are model parameters. Request aborts close the HTTP call, allowing the runtime to cancel the operation. An ambiguous transport failure must not be retried automatically. Tool results contain an execution `state`; the agent must check it before continuing dependent actions. The Motion runtime and the workstation Runtime remain separate execution owners; using `ctx.ego` does not merge their locks, jobs or control leases.

The [console guide](../../../src/steward/ego/real/console/README.md) owns deployment, parameter units, fixed speed limits, explicit homing, stop guarantees and live-test restrictions. Motion supervises the VeOmni client launched by the configured Piper script. No material names, target coordinates or factory routes are built into these tools.

**Migration for real-console integrations.** Remove calls to `clear_motion_fault`, `ctx.ego.motion.clearFault` and the private `/clear-fault` route. Read `ego_state.last_result` for failure and stop feedback. The console no longer issues `fault_id` or requires a separate clearance. Confirm current device state before issuing a new action. Refresh the console page after upgrading so `POST /api/arms/enable` sends only `generation` and `nonce`. Verify that an interrupted sequence ends without replay and that the next command is evaluated against current conditions.

Build with `pnpm --dir steward/dsh run build` from the repository root. The recorded `test/ego-motion.test.mjs` scenario runs the production overlay against mock model and motion endpoints; `test/ego-motion-service.test.mjs` checks provider substitution, missing capabilities, cancellation and registration disposal; `test/ego-real.test.mjs` covers the separate workstation path.

## 串口报警灯

真机配置启用报警灯且允许设备写入时，provider 提供 `ctx.ego.alarmLight.set` 并注册 `set_alarm_light`。私有 `/alarm-light` 路由与自动任务指示共用 [串口驱动](../../../src/steward/ego/real/drivers/alarm_light.py)。操作员指定的灯光、蜂鸣或组合指令直接选用 `mode`，例如 `red_flash_buzzer`。只有主 Agent 总结任务时自主申请人工介入才用 `attention` 并给出 `reason`。成功仅表示写入串口，详见[模式表与自动恢复规则](../../../src/steward/ego/real/console/README.md#虹明-usb-串口报警灯)。

## 添加真机工具的流程

用现有工具组成任务规程时，优先添加 [Harness skill](../dsh-bundle-ego-real/README.md#添加真机-skill)。技能自动进入真机技能目录，不应为了展示规程而再注册一个同名运动工具。

调用路径固定为：模型工具 → `ctx.ego` 服务接口 → 真机 provider → Python 运行时 → 设备驱动。模型工具只依赖服务定义，不能直接请求 HTTP、打开设备、读取设备凭据或用 `instanceof` 依赖某个具体 provider。Task context 中的物料位置等资料也不属于工具实现。

1. **定义服务能力。** 在 [dsh-ego 服务定义](../dsh-ego/src/index.ts) 中声明参数、返回值和取消语义。导航、升降控制和升降柱状态查询使用可选的 `EgoMotion` 能力，只读导航查询使用独立的可选 `EgoNavigation`；其他 provider 未实现该能力时不应伪造支持。工具插件必须在注册前检查所需能力，缺失时明确报错。新的能力不应为了复用接口而冒充 ESim 预测。
2. **实现运行时和驱动。** 设备协议放在 `steward/src/steward/ego/real/drivers/`，地址来自设备配置，目标来自入参。在 `motion.py` 中完成参数校验和执行分派，复用当前的动作串行化、取消、超时和故障处理。只读查询使用独立连接及取消生命周期；查询失败或取消只关闭查询连接，不停止设备、不覆盖动作结果，并允许禁用运动时诊断。设备访问前拒绝无效参数，固定限速不交给模型修改。明确何时可报告成功、停止有哪些反馈，以及通信失败后哪些结果未知。打开设备不能自动运动。
3. **实现 provider。** 在 [motion-provider.ts](src/motion-provider.ts) 中实现服务方法，将业务参数转换成运行时请求。地址、私有 token、HTTP 路径和传输超时只放在这一层；逐层传递 `AbortSignal`，不自动重试结果不确定的动作。需要新增运行时能力时同时更新服务定义，不能让工具绕过接口补发请求。
4. **注册模型工具。** 在 [motion.ts](src/motion.ts) 中声明 `inject: ['ego', 'tools', 'llm', 'attachments']`，通过 `ctx.effect(() => ctx.tools.register(...))` 注册和释放工具。执行函数只调用 `ctx.ego` 暴露的方法。描述写清用途、物理效果、前提、完成证据和失败处理；参数说明写清单位、坐标系、范围、必填项和互斥关系。Harness 自动把描述和参数定义送入模型请求，代码注释不会替代工具描述。
5. **装配与展示。** 控制台的 [RealChat.patch](../../../src/steward/ego/real/console/chat.py) 为当前 Harness 实例选择一个 Ego provider 和明确的工具插件。不要同时加载仿真工具包或恢复代码执行。网页目录仍从 `Motion.state().tools` 读取，新增动作需要同步该列表；需要中文展示时补充控制台本地化文案。当前流程并非跨 Python、TypeScript 和网页的一处自动注册。
6. **验证。** 用替代的 `ctx.ego` 实现验证工具不依赖具体 provider；验证能力缺失、取消传递、注册释放和运行时参数拒绝。运行录制会话测试，检查模型收到的工具清单与参数、执行结果和对话展示，确保没有仿真工具混入。驱动和运行时测试使用假设备，不用真实运动代替回归测试。同步更新本说明和控制台操作说明中的相关前提。

在 `steward/dsh` 下运行 `pnpm run build`，再运行 `node --test test/ego-motion-service.test.mjs test/ego-motion.test.mjs test/ego-real.test.mjs`。测试环境的 PATH 需要包含 pnpm 和 Python 3.11+；控制台与运动运行时的 Python 回归测试位于 `steward/tests/test_real_console.py` 和 `steward/tests/test_real_motion.py`。

Task context is managed by the [console](../../../src/steward/ego/real/console/README.md#task-context-的保存和发送), not by individual tools. Each turn includes the saved snapshot as logged user data, including an explicit empty value after clearing it. Tool descriptions stay generic so the same tool can act on different operator-provided contexts.

## 库位与物料查询

`query_locations` 经 `ctx.ego.materials.queryLocations` 和私有 `/query-locations` 直接读取库位接口。支持无参数列出全部、只统计数量及按库位编号批量查询。空库位也有位姿，查询本身不发起导航。

`query_materials` 通过 `ctx.ego.materials.query` 和私有 `/query-materials` 读取当前配置的物料系统。驱动按编码关联库存与库位，不选择抓取动作。只读请求支持取消，禁用运动时也能查询。按单取料、规格选择和逐件计数由 Task Context 说明。结果字段与库存一致性见[控制台指南](../../../src/steward/ego/real/console/README.md)，接口联调测试在 `tests/test_real_materials.py`。

## 自动执行组合技能

`run_composite_skill` 通过 `ctx.ego.motion.runCompositeSkill` 和私有 `/execute` 路由调用本轮的组合技能。模型传名称。快速移动组合还要求完整的 `x`、`y`、`heading_deg` 和 `height_mm`，不能覆盖固定参数或提交步骤。新增流程按[组合声明格式](../dsh-bundle-ego-real/README.md#添加组合技能)编辑技能文档。加载及网页保存时由 [composite_plans.py](../../../src/steward/ego/real/console/composite_plans.py) 校验工具、参数和允许的并行组合。校验失败保留原文与可执行版本。

迭代组合通过相同接口提交 `name` 和 `items`。[composite_flow.py](../../../src/steward/ego/real/composite_flow.py) 逐项复用 Motion 的执行和 WAM 监控。收到 `awaiting_review` 时，主 Agent 用 `review_id` 作为 `monitor_wait` 的操作编号。确认分支后只传 `name`、`review_id`、`choice`。每个编号仅在该轮有效且只能消费一次，其他运动、掉落中断或停止使其失效。失败后按已执行步骤核实现场，不能重放整单。

库存、库位、导航状态、升降状态、姿态列表和缓存状态查询通过 DSH 的 `isConcurrencySafe` 允许并发。同一设备的独占读写仍由 Motion 检查。运动工具只在声明允许的组合内并行。

观察组合把左腕图作为 DSH 图片附件返回，文字中保留步骤状态和帧元数据。和单独观察一样，原始 JPEG 不进入 `last_result` 或控制台日志。姿态未到位时不取图，取图失败不重发运动。

[composite.py](../../../src/steward/ego/real/composite.py) 在运动开始前解析流程引用的全部姿态，Motion 持有一次运动权限。每组动作全部完成、驱动关闭且反馈满足条件后才进入下一组。扩展可执行工具范围时，需同步定义设备占用、允许重叠的动作、完成反馈和同组中断处理。用 `tests/test_real_composite.py`、`tests/test_real_skills.py` 覆盖并行、停止、故障和文档更新，用模拟会话核对模型调用。

## 夹爪开闭

`control_gripper` 经 `ctx.ego.manipulation.controlGripper` 调用 Motion 的 `/execute`，复用运动互斥和独立 Piper worker。驱动 [gripper.py](../../../src/steward/ego/real/drivers/gripper.py) 只连接选中的侧，检查硬件状态，打开时先取得各侧最大行程，再向每个选中的夹爪发送一次 `GripperCtrl`。不切换控制模式，不发送关节、归零或双臂急停指令。取消只能阻止尚未发送的指令。失败保留错误和已知下发进度，不自动重试。参数和返回值见[控制台指南](../../../src/steward/ego/real/console/README.md#单独开闭夹爪)。

## 双臂姿态录制

`record_arms_position` 通过 `ctx.ego.manipulation.recordArmsPosition` 和私有 `/record-arms-position` 路由进入 Motion。工具要求操作员给出名称和注释。运行时校验参数、协调取消并阻止并发运动，`drivers/arm_position.py` 被动接收两侧 CAN 反馈，完整采样后以不可覆盖的方式发布单帧 JSON。重名时返回失败，不自动改名。取消或断连不会删除已提交的记录。字段、单位和目录见[控制台指南](../../../src/steward/ego/real/console/README.md#录制双臂单帧姿态)。

## 查询双臂姿态

`list_arms_positions` 不接收参数，通过 `ctx.ego.manipulation.listArmsPositions` 和私有 `/list-arms-positions` 路由读取当前配置的已保存记录。查询与加载共用机器人、设备和轴参数校验。查询不走运动执行入口，不连接设备，也不修改上次动作结果。字段和不完整列表的处理见[控制台指南](../../../src/steward/ego/real/console/README.md#查询双臂姿态)。

## 加载双臂姿态

`load_arms_position` 通过 `ctx.ego.manipulation.loadArmsPosition` 进入 Motion 的 `/execute`。模型传入名称、可选速度（1–100 的整数，默认 80，同时用于插值和 Piper 控制器）和可选的 `follow_gripper`。默认 `false`，只把关节目标传给 worker。仅在明确要求恢复夹爪开度时设为 `true`。运行时按配置读取并校验一次姿态文件，将目标快照交给独立的 Piper worker，避免执行时重读文件。驱动 [arm_restore.py](../../../src/steward/ego/real/drivers/arm_restore.py) 复用录制的单帧反馈读取器以及归零的行程查询、使能流程。每个控制周期对参与运动的轴使用相同的插值进度，持续核对新鲜反馈，沿用运动互斥、取消和故障处理。`arrival_confirmed` 表示关节到位。跟随夹爪时单独读取 `gripper_arrival_confirmed`，开度偏差只产生提示，不触发急停。参数、速率和到位判据见[控制台指南](../../../src/steward/ego/real/console/README.md#加载双臂姿态)。

## 任务监控和观测

控制台根据 `observation.providers()` 设置工具插件的 `localVision`，默认关闭。`monitor_manage` 和 `analyze_scene` 共用视觉后端列表，仅在启用时向模型提供 `local`。事件监控 `events` 只用于 `monitor_manage`。

真机控制台通过 provider 配置 `monitoring: true` 开启可选的 `ctx.ego.monitoring`。新增操作先在 `@steward/dsh-ego` 的 `MonitorRequests` 声明参数，再在 [motion.ts](src/motion.ts) 的 `registerMonitoring` 注册工具。provider 将操作名、参数和取消信号转交给私有 `/monitor`。Python [monitoring.py](../../../src/steward/ego/real/monitoring.py) 管理任务内的事件、策略和观察线程，`TOOLS` 列表供页面展示。模型工具、运行时校验、页面文案、模拟设备测试和会话快照需同步更新。

配置启用 `dropDetection` 时，`detect_drops(live=true)` 经 `ctx.ego.monitoring` 一次读取当前第三人称、头部和持物侧腕相机画面，供 Agent 判断是否掉落及落点。省略 `live` 或设为 `false` 可查看最多五张检测器触发帧。省略 `event_id` 时读取最近一次事件。检测与暂停由运行时自动执行，工具只供复核。见[第三人称掉落检测](../../../src/steward/ego/real/console/README.md#第三人称掉落检测)。

`observe_robot` 和 `analyze_scene` 共用相机选择和回看参数。传 `lookback_s` 指定距当前的秒数，或传本轮的 `event_id` 与可选的 `offset_s`。两者都不传时读取最新画面。可选的 `third` 是本会话固定的外部机位，也可在 `monitor_wait` 和 `monitor_manage` 中指定。各路实际缓存范围由 `monitor_capabilities.lookback_ranges` 提供。历史画面只反映采样时的情况。

`observe_robot` 和 `monitor_wait` 共用 `ctx.ego.monitoring` 的姿态选项。传 `include_arm_state: true` 获取只读关节反馈与空间描述，传 `include_arm_render: true` 附上同一采样的四视图骨架。请求姿态时仅在显式指定 `cameras` 后附上实拍画面。DSH attachments 保存最多四张当前相机图和一张骨架图。`monitor_wait` 指定 WAM 操作 ID 和头部相机时可在前面附加最多三张头部历史图，总计最多八张。图片顺序与 `frames` 一致，历史图标有 `kind=history`。仅请求状态无需图像输入能力。字段、坐标及限制见[实时双臂姿态](../../../src/steward/ego/real/console/README.md#实时双臂姿态)。

主 Agent 在同一回合中消费事件。`left_arm_retracted`、`right_arm_retracted` 及各自的 `_down` 事件提醒主 Agent 立即检查头部和同侧腕相机画面，确认抓稳后请求结束 WAM。姿态事件不证明抓取成功，不直接控制设备。操作 ID 仅对当前回合的当前操作有效。`wam_start` 复用同步工具的参数、驱动校验和运动互斥锁。启动请求返回之后，异步操作由当前回合持有。停止策略和视觉后端配置见[真机控制台](../../../src/steward/ego/real/console/README.md#任务监控)。

## WAM 和双臂归零

`wam_operate` 和 `arms_zero` 分别调用 `ctx.ego.manipulation.operateWam` / `zeroArms`；provider 均转发到 Motion `/execute`，与底盘和升降串行化。参数在打开进程或设备前由 `drivers/manipulation.py` 验证并解析默认值。地址、Python 环境和依赖路径只来自机器人配置；工具中没有物料判断、固定 prompt 或 chunk 数。`factory-wam-operation` 负责这些任务参数和后续顺序。`arms_zero.speed_percent` 可按次调整双臂关节归零速度。`arms_zero.open_grippers` 可省略，运行时默认 true，归零时打开双夹爪；工具描述要求不再询问该可选参数，显式 false 保留夹爪目标。

`drivers/wam.py` 的 `ADAPTERS` 统一供配置校验、设备列表和 worker 选择驱动。默认驱动 `veomni-script` 通过本地脚本传入 `prompt` 与 `max_chunks`，由客户端获取 Piper 锁。Steward 从 `CLIENT_STATUS` 读取进度并跟踪子进程退出。部署与停止条件见[控制台指南](../../../src/steward/ego/real/console/README.md#veomni-wam-与双臂归零部署)。

WAM 成功仅表示完整执行或按请求提前结束，保留 `task_success=unknown`。双臂归零以连续 5 次关节反馈判定到位。打开夹爪时，开度偏差超过 10 毫米只报告提示，查看 `gripper_arrival_confirmed` 和 `warning`，不可据此自动重试。归零前检查硬件急停状态，已有急停时拒绝执行。执行中非人工取消、超时和错误会尝试双臂电子急停，可能导致双臂下落。任一连接/停止/清理失败均报告，不自动复位或重试。子进程 8 秒内未退出则强制终止，退出不代表设备停稳，Motion 保留故障。新增机械臂动作必须沿用此所有权与停止流程。

每个运动工具都应定义[人工停止任务](../../../src/steward/ego/real/console/README.md#人工停止任务)的行为。直接控制设备的驱动在等待及下发前检查取消信号，由持有连接的执行线程调用 `driver.stop()` 并报告反馈。独立机械臂 worker 接收 `operator_stop`，在每次发送前调用 `check()`，在 `arm_worker.interrupt_operation` 中实现该工具的停止动作，释放设备前完成处理。禁止把人工停止当作任务成功或自动重试。测试应覆盖启动前、下发中、阻塞等待和反馈缺失，并验证停止后没有新动作。

## 底盘定时移动

`move_for_duration` → `ctx.ego.motion.moveForDuration` → provider `/execute` → `Motion` → `drivers/timed_move.py`。驱动独立保存 NAVIS 虚拟摇杆协议，不导入或启动 `../NAVIS`。复用 `navigation.websocket_url`，不读取地图或物料位置，不发送导航任务、自动恢复或 HTTP 登录。与其他运动共用串行化、禁用运动检查和取消。

`direction` 与 `duration_s` 必填，`speed` 可选、默认 0.2、固定上限 0.5；校验由运行时在打开连接之前完成，不静默截断超限值。方向、单位和范围由工具参数描述送入模型，部署、使用限制及结果语义见控制台指南。修改默认速度或范围时同步运行时解析、工具描述、网页文案和行为测试；地图导航使用独立的可选参数 `linear_speed_m_s`（0.1–0.5 m/s）和 `angular_speed_rad_s`（0.1–0.8 rad/s），均默认 0.2，由 Motion 解析并验证上限后送入控制器。

操作员明确指令作为现场观察后的执行授权。模型在任务范围内自主调用工具，优先复用当前反馈和默认速度参数。独立查询和技能加载可一并发起，涉及并行运动时使用已声明的组合。工具描述区分执行失败与缺少独立物理效果验证，后者不单独增加审批步骤。参数校验、限速和取消仍由运行时执行。

交互策略的真实模型回归可用 `STEWARD_TEST_DIRECT_COMMANDS=1 STEWARD_PYTHON=python3 node --test steward/dsh/test/ego-direct-commands-live.test.mjs`，需预先设置 `DEEPSEEK_API_KEY`。它只连接隔离的模拟机器人接口，覆盖移动前双臂归零、单独归零、只读查询胶带预设、缺失时长及禁用运动；普通指令中不额外加入“已安全”或“无需确认”等提示。
