# 真机控制台

控制台监听 `0.0.0.0:8400/console`，提供真机配置选择、三路实时相机、DEBUG 日志和 DeepSeek Flash 操作员对话。对话沿用仿真控制台的 Harness 会话和调用记录：模型按工具描述直接调用注册的真机工具；使用原生 function calling，不提供现场编程入口。连接诊断只显示在日志区；对话区显示操作员消息、工具名称与参数、工具返回和助手答复。主 Agent 可以按需查看相机画面，或根据监控事件在同一回合内调整 WAM 操作。

导航、升降、缓存状态和停止工具通过 `ctx.ego` 调用真机 provider，再访问控制台拥有的 Motion 运行时；工具层不直接连接设备或 HTTP 服务。配置只加载真机工具，共用 `ctx.ego` 不会自动加载仿真工具。后续开发遵循[添加真机工具的流程](../../../../../dsh/packages/dsh-tool-ego-real/README.md#添加真机工具的流程)，其中说明服务定义、provider、运行时、模型描述和测试各自的职责。

设备与接口下方的“已支持的工具”面板从当前真机运行时读取动作工具列表，可折叠查看。右侧默认显示“操作员对话”；切换到 `System prompt` 可查看实际配置的系统提示词和单独列出的首轮操作说明（Harness 在请求时追加的工具声明等内容不包含在此配置预览中）；`Task context` 可编辑和保存任务位置、物料等上下文。切换页签保留对话、任务草稿和折叠状态，不会触发模型或设备调用，停止任务按钮在三个页签中始终可见。

操作员对话收到新消息、工具返回或新增 Thinking 时会强制滚到底部，即使刚才在翻阅历史。消息重新排版或 WAM 监控栏改变高度后，已滚到底部的会话仍显示最新内容。手动翻阅历史时，单独更新监控进度或 Token 用量会保留阅读位置。WAM 监控默认用两行显示进度和最近事件，优先展示告警。点击监控栏可展开或收起目标、错误和最近三条事件。

操作员对话页签右上角的“新会话”会清空页面对话和输入草稿，下一条消息创建新的 DSH 会话，不携带旧对话历史。已保存的 Task context、设备连接、运动故障状态和磁盘中的旧会话日志均保留。任务执行期间按钮禁用，服务端也拒绝重置。

输入框上方的“会话 Token”按主 Agent、监控 Agent 和合计分别显示输入、输出和总量。每次模型返回用量后随页面轮询刷新，同一会话跨任务累计，新会话清零。主 Agent 按 DSH 会话日志中的模型请求计数，输入含缓存命中，输出已含推理。监控 Agent 统计后台视觉模型和 `analyze_scene` 的独立请求。事件监控本身不调用模型，随工具返回给主 Agent 的画面计入主 Agent 后续请求。未收到用量时显示“—”或以“≥”标出已知用量，不估算缺失部分。统计数据仅供控制台展示，不写入模型上下文。

**录制操作员会话**

发送按钮下的“录制”开关默认关闭，发送时按当前页面的选择决定是否录制本轮。开启后每次发送都会从操作员指令记录到本轮结束或停止。关闭后不再导出后续指令。刷新页面或重新加载配置会关闭开关。录制只使用控制台已有的消息和画面，不改变模型请求、工具权限或任务的停止方式。

每条开启录制的指令独占一个目录，默认位于 `steward/var/dsh/ego-real-console/recordings/YYYYMMDD-HHMMSS-微秒_<本轮指令首行>/`。时间取控制台主机收到指令时的本地时间，按目录名即可按时间排序。即使同一会话重复发送相同指令，也会分开保存。路径分隔符等字符会替换，长名称会截断，命名冲突时在指令末尾追加序号。自定义 `--dsh-home` 时使用该目录下的 `recordings/`。页面显示录制状态，悬停可查看完整路径。录制只保存在控制台主机上，不自动清理。

每轮目录内有一个 JSON 和一个同名 Markdown 文件，以及每路相机的全程视频。默认配置共四路，包含三路机载画面和一路第三人称画面。每次 WAM 操作在各路全程视频中按帧定位。文件按会话实际轮次编号，未开启录制的轮次会跳过。

- `turn-0001.md` 按时间展示操作员指令、Thinking、工具调用、Agent 回复和系统消息。可展开长 Thinking、调用参数和返回详情。每次 WAM 的链接指向全程录像的对应时间段。播放器不支持 `#t=` 时，可按标注的秒数定位。复制整个目录即可保留关联。“本轮视觉调用”按 `monitor_wait`、`observe_robot` 及各服务的 `analyze_scene` 列出调用次数、失败或未返回次数、返回的图片条目数和 Token 归属。每次 WAM 下方另列该操作的统计，优先按操作 ID 关联，没有 ID 时按调用发起时间归入对应操作。操作前后的独立观察只计入本轮。录像帧、历史图片重传和后台定时推理不计入工具调用表。文末列出本轮及截至本轮的会话累计 Token 用量。
- `turn-0001.json` 包含本轮起止时间、停止标记、消息原文、工具名、入参、完整返回、调用和返回时间、能与界面匹配的 Thinking 及其时间。绝对时间用 Unix 秒，后缀为 `_ms` 的偏移量相对 `timeline_start`，单位为毫秒。每轮结束写入 `token_usage`（本轮）和 `session_token_usage`（截至本轮的会话累计，含未开启录制的轮次）。两者均含主 Agent、监控 Agent 及合计的输入、输出、总量。缺失时查看 `partial` 和 `missing`。
- `timeline_start` 是视频、WAM、双臂反馈和推理共用的本轮录制起点。`arm_pose.geometry` 保存本轮几何配置，`arm_pose.samples` 复用约 20 Hz 的双臂反馈。每帧包含 `at_ms` 和左右臂各六个关节角（度）、夹爪开度（毫米）。未配置姿态反馈时省略 `arm_pose`。录制不增加 CAN 读取，也不创建命名姿态。
- `main_inferences` 按主 Agent 请求逐次记录 `attempt`（本轮从 1 开始）、`started_at`、`ended_at`、`start_ms`、`end_ms` 和 `status`。区间从客户端发起模型流请求到流结束，包含传输和回复生成。关闭 Thinking 也记录，重试另计，不包含工具执行或独立视觉分析。状态为 `completed`、`error`、`aborted` 或 `incomplete`。进程中断且未收到结束事件时，两个结束字段为 `null`。
- 从发送指令到本轮结束或停止，分别保存 `turn-0001_head.mp4`、`turn-0001_left_wrist.mp4` 和 `turn-0001_right_wrist.mp4`。已配置 `third_camera` 时同时保存 `turn-0001_third.mp4`。没有调用 WAM 的轮次也录制全程视频。JSON 顶层的 `cameras` 按相机记录文件名、帧数、丢帧数和相对本轮开始的首末帧时间（毫秒）。
- JSON 的 `wam` 按次记录同步 `wam_operate` 和异步 `wam_start` 的操作 ID、任务名、提示词、执行结果和起止时间。同一提示词的重试各有一条记录。任务名优先从 `factory-wam-operation` 的预设表匹配，未匹配时使用提示词。`start_ms` 和 `end_ms` 使用全程录像的单调时钟，单位为毫秒。
- 按 `wam[i].cameras[cam].source_file` 打开本轮全程视频，按显示顺序从第 `start_frame` 帧（从 0 开始）连续读取 `frames` 帧。`first_ms`、`last_ms` 是这段画面在全程视频中的首末帧时间戳。若启动前 250 毫秒内有空闲时的有效画面，片段包含最近一帧。没有可用画面时记录错误。缺失的帧无法恢复。
- 三路机载录像复用在线 JPEG 快照，每路约 10 帧/秒。第三人称 C920 当前输出 1280×720、约 30 帧/秒。配置 `rtsp_url` 后，本轮从首个关键帧开始将低延迟、无 B 帧的 H.264 视频包直接转封装为 MP4，按包接收时刻写入时间戳。重连后从新关键帧继续，保留中断时间。编码参数变化时停止写入并报告。JSON 的 `cameras.third.remux` 标记直接转封装。未配置 RTSP 时沿用 MJPEG 录像。各路共用本轮时钟，无法保证曝光同步。第三人称断流时独立重连，JSON 的 `stream_interruptions` 和 `stream_error` 记录中断次数与最近一次错误，其他相机继续录制。视频编码在独立线程运行，队列满时丢帧并计数。无法启动录制时不发送该轮指令。运行中缺失相机或编码失败时保留其余记录，界面和 `recording_errors` 报告异常。强制杀进程可能丢失尚未写完的本轮记录。

操作员对话顶部的“思考”下拉框控制主 Agent 的 DeepSeek Flash 推理档位，可选关闭、低、高、最高。加载真机配置时默认选低（`low`）。空闲时切换，下一轮生效，刷新页面或新建会话保留当前连接的选择。主 Agent 自己看图时也使用该档位。独立 DeepSeek 视觉分析请求始终关闭思考。

“Agent 回复”按时间展示助手原话。网页服务只读当前真机会话中 DeepSeek 已输出的 `reasoning`，用 11px 的 Thinking 区块展示在对应工具调用或回复前。超过三行时默认预览前三行，可展开全文。并行工具只显示一次。会话没有记录的内容或无法匹配的内容不展示。

“工具用途”由网页根据工具名和调用参数生成。工具卡片保留调用时间、工具名、状态和结果摘要，按需预览观察目标、监控目标、清障原因或 WAM 指令。`monitor_wait` 等简短调用用 10px 字体紧凑显示，长结果和错误可换行。展开“调用参数”和“返回详情”可查看完整内容。工具调用正常返回但动作结果为 `failed` 时仍显示失败。输入框上方的故障提示显示原因和未确认的物理结果，原始数据收在“故障详情”中。轮询更新保留展开状态。

## 启动

**真机控制台启动时优先复用 8003 上的 VeOmni WAM 服务端，找不到服务时再启动。** 这发生在网页选择机器人之前，使用 `--no-actuation` 也会执行。请为 WAM 留出专用端口。退出控制台会保留服务端。详见[服务端部署](#veomni-wam-与双臂归零部署)。

从仓库根目录运行，需要 Python 3.11+、Node 和 pnpm。Python 环境需安装项目的 `real` 可选依赖（`websocket-client`、`PyYAML` 和录制所用的 `av`）；升降驱动使用 Linux 标准库串口接口，不依赖 ROS、`../agent` 或 NAVIS 源码。

```sh
# 首次安装独立的控制台 Harness profile
STEWARD_REAL_HOME="$PWD/steward/var/dsh/ego-real-console" steward/scripts/setup-real-ego-profile.sh
# 使用已经安装 Steward 及 real 依赖的 Python 环境
PYTHONPATH=steward/src steward/.venv/bin/python -m steward.ego.real.console --key-file key.txt
```

`--key-file` 读取 API key，也可使用环境变量 `DEEPSEEK_API_KEY`。导航密码从配置中 `navigation.password_env` 指定的环境变量读取；默认名称为 `STEWARD_NAV_PASSWORD`，值应为导航系统登录接口接受的密码字段。可放在忽略版本管理的 `steward/var/real-console.env` 中，格式 `KEY=VALUE`，建议文件权限 `600`。`--env-file`、`--dsh-home` 可以覆盖默认路径。密钥不会返回网页或传入工具参数。

打开网页，选择 **Agilex Cobot Magic** 并点击“加载并连接”。加载配置只建立观测和工具入口，不移动、不自动归零、不切换地图。相机服务和已定位的导航地图需预先运行；升降串口不能被其他控制节点占用。默认地图为 `B308-V3`，相机服务在本机 `5000` 端口。Agent 缺少密钥或 profile 时网页会显示具体原因，画面仍可查看。

`--no-actuation` 启用服务端禁止运动模式：对话和 `ego_state` 可以运行，但所有运动工具在打开设备前被拒绝。适合验证模型连接与页面。正常模式下，操作员可发送任务或直接点击“双臂使能”。页面没有登录认证，只应向可信操作员网络开放；`--host 127.0.0.1` 可限制为本机访问。

默认配置的 `lift.port` 通过 `/dev/serial/by-path/` 绑定升降柱的物理 USB 插口，避免无唯一序列号的同型号串口设备共用 `by-id` 路径。更换插口或 USB 集线器后，请重新核对路径，更新配置并重启控制台。先用 `get_lift_state` 只读验证通信。

## 虹明 USB 串口报警灯

`alarm_light.port` 指向报警灯的物理 USB 插口。Agilex Cobot Magic 的报警灯使用 USB 5，升降柱使用 USB 4。两个适配器的 `by-id` 名称相同，不能用它区分设备。更换接线后先检查 `/dev/serial/by-path/`。配置校验和串口写入都会检查两者是否指向同一设备。省略 `alarm_light` 或使用 `--no-actuation` 时，不打开报警灯串口，也不注册工具。

“设备与接口”中的“蜂鸣器”开关每次加载真机配置时默认关闭。同一连接下刷新网页或新建会话保留开关状态。关闭时，驱动把所有含蜂鸣的指令统一替换成红灯闪烁，包括单独蜂鸣、组合灯声、人工介入和自动告警。正在鸣响时关闭会切换到红闪，原计时不变。开启只允许后续指令发声。开关只由控制台管理，Agent 的工具参数和结果沿用请求的模式，设备卡片显示实际发送的指令。

| 时机 | 指示 |
|---|---|
| 已加载真机、空闲或本轮结束 | 绿灯常亮 |
| 任务中，正在推理、查询、观察或等待，未执行动作 | 绿灯闪烁 |
| 执行机械臂、夹爪、WAM、升降柱或底盘动作 | 黄灯闪烁，覆盖后台 WAM 和整段组合动作 |
| 主 Agent 总结本轮结果，明确判断需要人工介入并调用 `set_alarm_light` | 红闪 6 秒，开启蜂鸣器时同步间歇鸣响，随后恢复当前任务指示 |
| 本轮运动需要的第三人称掉落检测不可用 | 自动红闪 6 秒，开启蜂鸣器时同步间歇鸣响，每轮最多一次 |
| 断开配置或正常退出控制台 | 全部关闭 |

控制台根据会话和动作执行状态自动切换三种指示，无需 Agent 调用工具。动作结束后，任务仍在进行时恢复绿闪，本轮结束后恢复绿灯常亮。黄闪表示运动指令执行中，包含驱动准备和停止处理时间。绿灯不能证明已停稳或故障已清除。

运动故障、超时、人工停止、任务失败和抓空都不会自动鸣响。仅自主申请人工介入的 `attention` 需要给出原因，每轮最多一次。自动任务指示不会提前覆盖或延长报警。报警灯计时不阻塞任务结束或运动停止。

操作员可直接下达灯光和蜂鸣指令。Agent 调用 `set_alarm_light` 时只需选一个 `mode`，无需先查故障。每次先清除旧指示，再发送选定组合。

| 指示 | 常亮 | 闪烁 | 常亮并连续蜂鸣 | 闪烁并间歇蜂鸣 |
|---|---|---|---|---|
| 红灯 | `red` | `red_flash` | `red_buzzer` | `red_flash_buzzer` |
| 黄灯 | `yellow` | `yellow_flash` | `yellow_buzzer` | `yellow_flash_buzzer` |
| 绿灯 | `green` | `green_flash` | `green_buzzer` | `green_flash_buzzer` |

单独间歇蜂鸣用 `buzzer`，连续蜂鸣用 `buzzer_on`，全部关闭用 `off`。手动指示可以相互替换。绿灯常亮立即恢复自动管理，手动闪烁或蜂鸣持续 6 秒，单独红灯常亮、黄灯常亮和全关持续 10 秒，到时恢复当前任务指示。人工介入报警期间仅接受 `off` 提前消警。保留 `idle` 和 `running` 作为 `green` 和 `yellow_flash` 的别名。

驱动使用 9600 波特、8N1，切换前先全关，按至少 100 毫秒间隔写入四字节二进制帧。设备协议没有回执，设备卡片与工具结果仅表示指令发送状态。计时由控制台负责，串口拔出或控制台被强制终止时无法保证关断，请现场检查。报警灯异常不修改运动故障锁。

## 双臂使能

真机连接完成后，右上角的“双臂使能”在空闲时可用。解除电子急停可能瞬间失电下落。点击前请确认两臂停稳且有可靠支撑、夹持物已固定或移除、人员已离开下落和夹持范围。单击即执行，无二次确认。只读模式、任务执行中或正在恢复时不可用。

按钮请求 `POST /api/arms/enable`，携带当前连接代次、一次性请求值和当前故障编号。手动恢复不经过模型，未注册为工具。独立 worker 在激活和使能期间同时持有 Piper 和遥操作互斥锁。

默认的 Agilex Cobot Magic 配置通过已上线的 `can_left` 和 `can_right` 直接使能左右从臂，不要求连接遥操作主臂，不调用网站的“一键激活系统”，也不启动相机、ROS 节点或主从跟随。加载配置和定期刷新 CAN 状态均不会触发使能。

需要整机激活的部署可显式配置 `system_activate_url`。这会先调用 Cobot Magic 网站的 `POST /api/system/activate`，检查相机、ROS、主臂和从臂。整机激活可能恢复主从跟随。激活失败或超时会阻止后续复位和使能。超时后原服务可能仍在处理，请先检查其状态。

Steward 仅对处于电子急停的从臂发送复位，复位后等待 2.5 秒再按需使能。驱动连续 6 秒核验左右臂状态和 12 个关节的独立反馈，成功后仅清除对应的双臂软件故障。Steward 不会发送运动、归零、夹爪指令或重试历史任务。底盘和升降故障保留。

其他硬件故障、反馈缺失或使能未保持均报告失败，保留运动锁。两侧可能已部分恢复，请保持支撑并检查运行日志。关闭页面不会中断已开始的恢复。页面没有登录认证，请仅向可信操作员开放。双臂复位及使能使用 [Piper SDK](https://github.com/agilexrobotics/piper_sdk/blob/master/assets/double_piper.MD)。

## 工具参数与结果

| 工具 | 参数 | 行为 |
| --- | --- | --- |
| `query_locations` | 可选 `location_codes`（1–50 个库位编号字符串）、`count_only`（默认 false） | 只读查询库位，包含空库位。省略编号查全部，传 `count_only=true` 只统计数量 |
| `query_materials` | `queries`（1–50 个名称或编码字符串） | 只读批量查询物料、备注、总库存、各库位库存和目标位姿。编码保留前导零 |
| `get_navigation_state` | `timeout_s`（必填，0.1–30 秒） | 只读获取底盘地图位置、朝向、定位有效性、两层导航状态、当前任务及进度 |
| `navigate_to_pose` | `x`、`y`（地图米制坐标），`heading_deg`（相对地图 +X 的角度，−180 至 180），`map_name`，`timeout_s`，`position_tolerance_m`，`heading_tolerance_deg` | 单个地图目标位姿，开启避障；可选 `linear_speed_m_s`（0.1–0.5 m/s）和 `angular_speed_rad_s`（0.1–0.8 rad/s），均默认 0.2；不含物料坐标或固定路线 |
| `move_for_duration` | `direction`、`duration_s`；可选 `speed` | 底盘按自身坐标系定时移动；默认速度 0.2，上限 0.5，到时发送零速度 |
| `get_lift_state` | 无参数 | 只读查询升降柱编码器高度（mm）、转速、电流、上下限位和故障位 |
| `lift_move` | `action: "height"`、`height_mm`（整数 0–750）、`timeout_s`；或者 `action: "home"`、`timeout_s`。两种动作均可选 `speed_rpm`（整数 1–1000，默认 900） | height 是绝对高度；home 真实向下运行至限位并归零，不能带 height_mm；不会自动 home |
| `wam_operate` | `prompt`、`max_chunks` | 按脚本指定的客户端配置执行双臂操作，等待结果，不自动归零 |
| `control_gripper` | `side` 为 `left`、`right` 或 `both`，`action` 为 `open` 或 `close`，均必填 | 单独开闭选中的夹爪，不移动关节，不等待开合到位 |
| `record_arms_position` | `name`、`comment`（均必填） | 仅采集并保存一组双臂姿态，同名报错，不覆盖 |
| `list_arms_positions` | 无 | 查询当前真机已保存的姿态及录制参数，不连接设备 |
| `run_composite_skill` | `name` 为当前 [组合技能声明](../../../../../dsh/packages/dsh-bundle-ego-real/README.md#添加组合技能) 中的名称，移动组合另需 `x`、`y`、`heading_deg`、`height_mm` | 自动执行整段动作，返回各步执行结果 |
| `load_arms_position` | `name` 必填，`speed_percent` 和 `follow_gripper` 可选 | 双臂从实测位置同步插值到已录姿态，默认保持夹爪目标不变，速度默认 80，接受 1–100 的整数 |
| `arms_zero` | `timeout_s`、`open_grippers`、`speed_percent` | 双臂关节归零，速度可选整数 1–100，默认 50%；`open_grippers` 可省略，默认 true 张开夹爪，不重复询问；false 保留夹爪目标 |
| `clear_motion_fault` | `fault_id`、`operator_confirmed_stopped: true`、`reason` | 现场检查后清除当前软件故障锁定；不发送设备指令，不归零、不重试 |
| `ego_state` | 无 | 读取配置、限速、当前动作、最近结果及本次开机的升降归零记录，不测量实时位姿 |
| `body_stop` | 无 | 取消本轮动作、等待停止反馈，本轮不再接受运动 |

坐标导航、升降和双臂归零的 `timeout_s` 必填，范围 0.1–600 秒；导航该期限从目标发送后计时，连接与配置另有短期限。导航位置容差为 0.001–1 米，朝向容差为 0.1–30 度。地图必须已加载且定位有效，不会自动切换地图或接管其他客户端正在执行的任务。应保证同一底盘只有一个运动控制端。升降柱只在操作员明确要求时执行下行归零。主机和升降柱通常同时上电，单独断电后不能沿用旧的零点记录。

Agent 必须检查返回的 `state === "succeeded"` 后再执行后续动作。导航完成依据新任务的执行／终态和实测目标误差；失败、定位丢失、暂停、超时都不能作为成功。停止反馈分别报告控制器取消确认、寄存器写入确认和可获得的停止测量；导航取消确认不等于物理停稳。任何执行失败会保留故障并拒绝继续运动，需操作员确认停稳并检查现场后明确清除软件故障。未知结果不得自动重发。

NAVIS 驱动同时检查 `/agx_smach_state` 的任务调度状态和 `/run_management/global_status` 的底层导航状态，持续订阅以接收状态变化。列表任务反馈中的 `taskName: list_task` 是类型标记，具体任务身份使用 `btName`；两层都完成后仍须核对实测位姿。停止使用 NAVIS Board“结束任务”同款 `/agx_smach_operate` 服务（`operate=4`），等待服务成功和调度器终止状态；仅发布底层 `navi_task/cancel` 会留下仍占用调度器的列表任务。控制器确认不等于物理停稳确认。导航错误的 `feedback` 保留任务名、两类状态及 HTTP 拒绝的状态码和消息，不保留认证数据；`clear_motion_fault` 仍只清除 Steward 软件锁，不代替设备结束任务。

恢复时可发送：“我已确认设备停稳并检查现场，请清除软件故障，不要移动。”Agent 先读取 `ego_state.fault_id`，再调用 `clear_motion_fault`；`reason` 为 1–1000 字符的现场检查说明，确认必须来自操作员，不能由模型推断。运行时拒绝仍在执行、已关闭或编号已变化的故障清除请求。清除后保留 `last_result`，并在 `last_fault_clear` 记录原故障、原因和时间；没有故障时返回 `cleared: false`。这不会清除电机硬件告警、重新建立升降零点、打开运动权限或补发原任务。若本轮已调用 `body_stop`，清除故障后本轮仍不能运动，应等待下一条操作员指令；`--no-actuation` 也不会因此解除。

`get_lift_state` 通过 `ctx.ego.motion.readLiftState` 单次读取升降柱串口，查询结束只释放连接。它与 `lift_move`、`run_composite_skill` 互斥，禁用运动或存在软件故障时仍可查询。`state=succeeded` 表示读取成功，电机故障看 `fault_bits`。`height_mm` 是编码器高度，查询不会触发归零。

`get_lift_state.origin` 和 `ego_state.lift_origin.origin` 共用本次主机开机的归零记录。`homed_this_boot` 表示升降柱在本次开机后已成功归零，`homed_at_unix_s` 给出完成时间。控制台在 `--dsh-home` 下的 `lift-origin/<配置 ID>.json` 保存 Linux boot ID、机器人配置、串口、电机地址和成功时间。重新连接时仅恢复同一启动周期和设备的记录。记录缺失、失效或不可读取时返回 `unverified`，它不代表电机故障。主机无法据此识别单独给电机重新上电的情况。

显式归零开始前撤销旧记录，驱动成功完成且关闭后才保存新记录。归零失败或中断后不沿用旧记录。设高、读取高度、双臂归零和清除软件故障均不建立升降柱零点。保存失败会保留当前连接的成功状态并报告警告，重新连接后需核实。

`lift_move` 的 `speed_rpm` 取正整数，设高度时限制位置模式转速，下行归零时设置下行转速的大小。每次调用单独指定，省略时使用默认值。1000 RPM 是按 NAVIS 恒速接口范围选定的 Steward 软件上限，现场原控制器配置为 400 RPM，当前负载下的机械额定上限尚未核实。成功结果中的 `requested_speed_rpm` 是设定值，`feedback.speed_rpm` 是停稳时的实测转速。

升降到达目标附近后先发送停止，在本次动作期限内等待连续两次零转速反馈，再核验实测高度误差小于 2 mm；等待期间不再发送目标位置。显式停止默认最多等待 2 秒停稳反馈，通信读取另受串口超时约束。停稳超时或高度不符仍报告失败，并在 `feedback` 中保留可取得的最后实测状态；停止确认与到位成功分别报告。

“停止任务”、断开连接和进程正常退出会取消本控制台发起的动作，等待驱动结束后释放连接。模型请求断连或工具 HTTP 请求超时也会触发取消。停止反馈超时会保留故障，不能显示已安全停止。网页按钮是软件取消，不是硬件急停；宿主断电、网络完全失联时无法保证远程底盘收到取消，现场硬件安全设施仍须有效。

物料系统地址由真机配置的 `materials_url` 指定。连接后，独立线程每隔 `health_interval_s`（默认 2 秒）读取一次 `/materials` 和 `/locations`，两个接口均可解析才显示在线。设备探测结果仅供显示，工具调用时重新读取。服务异常不会中断相机或触发运动故障锁。

`query_locations` 只请求 `/locations`，不依赖物料接口。按完整库位编号精确查询，纯数字字符串无精确匹配时尝试加“库位”前缀。返回去重后匹配的 `location_count`、未找到的编号 `not_found` 和跨地图同名编号 `ambiguous`。非计数模式的 `locations` 包含 `location_code`、`map_name`、`x`、`y`、`heading_deg` 和 `height_mm`。只查询时不移动。明确要求移动到库位时，在当前地图唯一匹配后按组合技能移动，不要求库位有货。

`query_materials` 按编码优先、完整名称次之匹配。返回的 `results` 按去重后的输入排列，每项有 `query`、`status` 和 `matches`。同名返回 `ambiguous` 和所有候选，查无此项返回 `not_found`。唯一匹配返回 `matched`，可能库存为零。各候选保留 `material_code`、`name`、`remark`、`total_quantity`、`location_count` 和 `locations`。库位记录有 `location_code`、`quantity`、`map_name`、`x`、`y`（米）、`heading_deg`（来源为 yaw，度）及 `height_mm`（来源为 height，毫米）。两个接口不保证同一时刻，库位数或库存汇总不一致时 `inventory_consistent=false`，禁止据此取料。接口读取失败不推断缺货。工具不预留、不扣减库存。

`get_navigation_state` 经 `ctx.ego.navigation.readState` 调用独立只读连接，参考 NAVIS 的 `get_position` / `get_nav_status` 订阅 `/agx_smach_state`，同时读取 `/run_management/global_status`。`pose.x/y` 单位为米，`pose.heading_deg` 相对地图 +X、单位为度；`pose_valid=false` 时不能把坐标作为可靠定位。`scheduler_status` 和 `navigation_status.status` 分别保留两个状态层，`task.name` 使用列表任务的 `btName`，`progress_percent` 为设备报告的进度。`received_at_unix_s` 为各话题在本机的接收时间，不是传感器采集时间，两路数据不保证同一时刻。连接和认证另有短超时，`timeout_s` 限制等待反馈的时间；数据缺失或异常明确报失败，不返回伪造的零坐标。软件故障、禁用运动及运动进行中均可读取；读取失败不改变运动故障和最近动作结果，取消读取只释放读取连接。可在操作员对话中输入“读取底盘当前位置、朝向和导航状态，不要移动”。

## 单独开闭夹爪

可以说“打开左夹爪”“闭合右夹爪”或“两个夹爪都打开”。打开时以各侧设备报告的最大行程为目标，闭合时以 0 为目标。夹爪力矩参数沿用归零时的设置。指令可能释放持物或夹住物体。工具不发送关节运动、模式切换或双臂使能指令。

`state=succeeded` 仅表示选中的夹爪指令已下发。`commanded_sides` 列出下发侧，`gripper_targets_um` 是目标开度（微米）。工具不校验实际开度，`arrival_checked=false`，不能据此确认已夹住或释放。双侧指令依次发送，中途失败或取消可能只执行了其中一侧。此时请检查现场和返回详情，不要自动重发。

## 录制双臂单帧姿态

在操作员对话中说“录制双臂姿态”，Agent 会询问缺少的名称和注释。也可以直接说“录制双臂姿态，名称为取料准备，注释为右臂位于料箱上方”。工具在两项齐全后采样一次，不录制轨迹。名称为 1–128 个字符，注释为 1–2000 个字符。名称去除首尾空白并进行 Unicode NFC 规范化后，在同一机器人配置下必须唯一。重名时请换名，原文件保留。

记录位于 `steward/var/arm-positions/<配置 ID>/<名称的 SHA-256>.json`。工具返回详情包含文件路径与完整记录。文件内保存名称、注释、配置 ID、型号、UTC 采样时间以及左右臂设备名。每侧 `joint_angles_mdeg` 按 J1–J6 排列，单位为千分之一度，`gripper_opening_um` 为夹爪实测开合度，单位为微米。加载姿态使用这两项。另存同序的 `motors` 原始位置、速度、电流及夹爪的力矩和状态反馈，供排查用。

驱动只接收 Piper V2 的 SocketCAN 广播，不使能、不下发控制命令。两侧共 20 条报文组成一帧姿态，`sample_span_ns` 是最早与最晚报文的内核接收时间差，最多 50 毫秒。3 秒内未收到完整且新鲜的一组反馈时不保存。禁用运动或已有软件故障时仍可录制。录制期间控制台拒绝并发运动，失败不会修改运动故障或上次动作结果。

## 查询双臂姿态

可以问“列出已录制的双臂姿态”或“测试姿态的右夹爪开度是多少”。Agent 调用 `list_arms_positions` 读取当前配置的姿态文件，按名称排序。结果中的 `positions` 每条包含名称 `name`、注释 `comment`、录制时间 `captured_at` 和左右臂 `arms.left`、`arms.right`。各侧的 `joint_angles_deg` 按 J1–J6 排列，单位为度，`gripper_opening_mm` 为夹爪开度，单位为毫米。数值来自录制时的单帧反馈。只读查询不会触发加载，即使运动禁用或有软件故障也能查询。

`count` 表示可读记录数。没有记录时返回空列表。文件损坏、不可读或与当前配置不匹配时，工具保留其余有效记录并返回 `skipped` 和 `warning`。查询失败或结果不完整时，不能断言某个姿态不存在。加载前按完整名称核对，不能用相似名称自动替代。

## 加载双臂姿态

在操作员对话中输入“加载双臂姿态取料准备”，或“以 8% 速度加载双臂姿态取料准备”。工具按当前配置和完整名称读取一条记录，检查机器人型号、左右设备和每臂六个关节角，找不到或记录无效时不开始运动。加载会实际移动两臂。默认 `follow_gripper=false`，只加载 12 个关节，不查询夹爪行程、不发送夹爪指令，夹爪不参与插值计时和到位判断。说“加载取料准备，夹爪也跟随”时使用 `follow_gripper=true`，校验并同步恢复录制的夹爪开度，可能释放持物。请确保两臂到目标之间的路径可通行，关节空间插值不包含避障规划。

跟随夹爪时工具查询每侧夹爪行程。工具获取当前反馈，直接从实测位置插值，无需先归零。12 个关节和两个夹爪按同一条五次曲线进退，起止速度及加速度为零。每 20 毫秒下发一组目标，调度延迟时延长执行时间，不跳点追赶。`speed_percent` 默认 80，接受 1–100 的整数。该数值分别限制关节插值速度（度/秒）和夹爪插值速度（毫米/秒）。[Piper MOVE J 控制器](https://github.com/agilexrobotics/piper_sdk/blob/master/piper_sdk/interface/piper_interface_v2.py)使用相同的数值作为速度百分比，实际发送的百分比见成功结果的 `controller_speed_percent`。轨迹最短 1 秒，短行程可能耗时不变，实际运动速度取决于设备。只恢复位置，夹爪控制力矩沿用归零设置，录制时的速度、电流和力矩不会作为命令下发。

关节和夹爪实测值可能略超指令边界。偏差在 1° 或 1 毫米内时使用最近合法值，目标修正列在 `limit_adjustments`，不改写原记录。更大偏差会被拒绝。最后 5 秒内连续 5 次测得双臂关节与原记录误差不超过 1°，返回 `arrival_confirmed=true`。跟随夹爪时返回两侧目标开度、实际开度和误差（微米）。任一侧误差超过 1 毫米时返回 `gripper_arrival_confirmed=false` 和未到位提示。夹爪开度偏差不触发急停、故障锁或重试。

插值和到位检查期间，任一关节实测角度与当前指令的偏差严格超过 15° 时，停止下发后续姿态，按新反馈请求保持双臂关节角，夹爪目标不变。跟踪超差和最终到位检查超时分别返回 `finish_reason=tracking_error` 和 `arrival_timeout`。两种情况都中止本次加载、保留软件故障锁，不发送电子急停。结果中的 `tracking` 包含插值步号、臂侧、关节编号、目标角、实测角和偏差，角度单位为千分之一度。保持未确认时请立即检查现场，不能据此判定已停稳。

整次执行最长 600 秒。运动中反馈丢失、设备故障、整次执行超时或非人工取消仍可能触发电子急停。人工点击“停止任务”时按实测关节角请求保持。

## 配置和代码位置

[默认配置](configs/agilex-cobot-magic.json) 保存相机 topic、流与快照地址、机械臂 CAN 名、导航 HTTP/WebSocket 地址及地图、升降串口地址和电机 ID。`--config-dir` 指定自定义 JSON 目录，服务启动时校验所有配置；切换配置需先断开。增加型号需实现并注册启动适配器和对应运动驱动，不能只更换配置中的型号名称。

[chat.py](chat.py) 复用 `world.chat.HarnessChat`，只注册真机 robot 会话，使用独立 home 中的 `ego-real` profile 并叠加原生 motion 工具插件。原有工位 WAM profile 保持独立。工具由 [motion.ts](../../../../../dsh/packages/dsh-tool-ego-real/src/motion.ts) 注册；[motion.py](../motion.py) 在本机私有 HTTP 服务中校验参数、控制运动互斥并处理取消；[drivers](../drivers) 保存已抽取的协议实现。UI 不直接发送设备协议。

可选的 `third_camera` 配置第三人称相机。填写 `name`、`status_url`、`stream_url`、`snapshot_url` 和名义帧率 `fps`。加载后，“设备与接口”根据独立状态接口的 `running`、`topics.third` 和 `age_ms` 显示在线情况。可选的 `preview_url` 指定“实时画面”打开的 HTTP(S) 预览页，省略时使用 `stream_url`。快照仍指向 `snapshot_url`。仅 `rtsp_url` 接受 RTSP 地址。加载带 Agent 的配置时建立单路 RTSP/TCP 连接，断开配置时释放。接收线程持续解码，空闲时不缓存图像，仅在开启录制的轮次写入硬盘。第三人称相机以 `third` 供 Agent 按需观察，不改变 WAM 客户端的输入。

机载相机从 `snapshot_url` 按 `refresh_fps` 采样 JPEG，结合 `camera_status_url` 中 `topics[status_key]` 判断画面是否有效。上游离线或超时显示遮罩，不显示假实时图。`stream_url` 保留原始合并 MJPEG 入口。日志和网页展示缓存有界；DSH 会话记录保存在所选 home，后续消息延续同一会话，断开配置后建立新会话。

## 真机 Skills

“已支持的工具”下方的“已支持的 Skills”展示当前机器人连接的技能目录，点击名称可展开完整 `SKILL.md` 文本并编辑。当前提供 `manhattan-navigation`、`factory-wam-operation` 和 `composite-skills`。可输入“按曼哈顿路径导航到地图中的 x=…、y=…、朝向=…”。目标值来自操作员或 task context。原生 Harness 在模型请求开始时提供技能摘要，再由模型调用 `skill` 加载正文；无需开放现场编程。网页和模型共用技能快照；网页保存会直接原子更新技能目录中的 `SKILL.md`，空闲时更新快照供下一轮使用，任务执行期间不能保存。保存校验 YAML、名称、描述和正文，拒绝旧页面覆盖新版本；失败保留编辑草稿。保存后的模型请求会记录版本更新提示，要求使用前重新加载正文，不清空原会话。新增技能或从外部编辑文件后，需要重新连接配置。后续开发步骤、自动发现范围和验证方法见[真机 skills 接入说明](../../../../../dsh/packages/dsh-bundle-ego-real/README.md#添加真机-skill)。

## Task context 的保存和发送

在右侧 `Task context` 中编辑资料，点击“保存上下文”。只有保存后的内容进入模型请求，未保存草稿不会覆盖已保存内容。执行任务期间不能修改；其他页面修改后，陈旧编辑会被拒绝，可用“恢复已保存内容”加载最新版本。清空编辑框并保存即可清除当前上下文。

上下文按真机配置 ID 保存到 `<DSH_HOME>/task-context/<配置ID>.txt`，与设备地址、工具定义分离；默认目录是 `steward/var/dsh/ego-real-console/task-context/`。断开、重连和重启会保留已保存内容。网页 `/api/context` 保存接口同时校验配置 generation 和客户端读取的旧内容，避免把旧页面内容写入另一台真机或覆盖其他页面的修改。

[RealChat._run](chat.py) 在每一轮操作员消息中附加完整 `task_context` JSON 快照；空字符串同样发送，明确取代之前轮次的上下文。这个消息经过正常 Harness 启动器进入模型请求并写入会话日志。上下文属于用户任务数据，不是系统指令，不注册新工具、不扩大工具权限。System prompt 页签展示配置预览，原生工具的描述及参数则通过请求的 `tools` 字段传递，不需要重复粘贴进系统提示词。

新增工具的开发步骤、描述要求和验证方法见[工具包接入说明](../../../../../dsh/packages/dsh-tool-ego-real/README.md#添加真机工具的流程)。注册到当前 profile 的工具会由 Harness 自动加入后续模型请求；只增加驱动代码或网页名称不会注册模型工具。

## 任务监控

一条操作员指令对应一个回合。主 Agent 按技能和任务上下文决定监控目标、频率、相机和检查方式。对话区显示当前目标、WAM 完成的 chunk 数、最新事件和观察异常。每个回合最多有一组监控策略，可跨同一任务中的多个步骤更新。主 Agent 是唯一的任务决策者，辅助模型只报告观察结果。

保持发起任务的浏览器页签开启。页面每秒发送心跳，关闭、刷新或离线时尝试立即通知服务端，服务端在 5 秒未收到有效心跳后请求取消。浏览器冻结或后台节流也可能触发取消。其他页面不能代为续期。停止任务、断开配置和回合退出都会清理监控和未完成动作。回合当前限时 900 秒。控制台重启不会恢复动作或监控，日志和已保存的任务上下文仍保留。

### 第三人称掉落检测

AgileX 配置开启 `third_camera.drop_detection`。在控制台 Python 环境安装 `steward[real]`。本机 [V11](../drop_detection/engine.py) 复用第三人称 RTSP 解码帧，输入 1280×720，全画面缩至 640×360，约 10 Hz 判定。检测包含小幅相机位移补偿和突发到包时的原帧复核。RTSP 中断时尝试带帧号的 JPEG 快照。无需远端检测服务或额外模型。

每轮开始预热，发起新动作前须有一组新鲜的 5 帧画面。自首次运动请求起连续监测至本轮结束，覆盖持物移动、组合内部步骤和动作之间的间隔。短时断流或切换画面来源后自动重建窗口。每个有效新帧都会更新收帧时间，重复帧、损坏帧和过期帧不计入。两个超时并行计时，重建中再次切换来源不会重新计时。

连续 3 秒无可用新帧、连续 4 秒无法形成完整检测窗口或检测器本身异常时，发布 `drop_detector_unavailable`，请求中断动作并禁止本轮继续运动。网页、日志和报警灯提示故障。只读查询、灯控和停止仍可用。检查相机后另发任务。关闭 `monitor_manage` 不会关闭检测。

疑似掉落触发 `object_dropped`。运行时直接请求结束 WAM，其他运动走相应的停止或关节保持流程，跳过组合后续步骤。等待中的 `monitor_wait` 被唤醒，进行中的模型推理不会被打断。停止处理正常时返回 `paused`，这不能证明已物理停稳。停止失败、反馈异常或状态不明时保留故障锁。操作员停止仍结束整轮。

调用 `detect_drops()` 查看最近一次事件，或给出本轮的整数 `event_id`。最多保留 8 次事件及各自的 5 帧画面。读取最新事件后解除该事件的待复核标记，动作不会自动恢复。主 Agent 应核实停止反馈、已执行步骤和现场，再决定下一步。正常放料也可能触发。相邻 2 秒内合并提示，遮挡、采样时机和视角会影响检出，不能用事件次数计件。

### 人工停止任务

操作员点击“停止任务”时，控制台立即拒绝本轮新动作，通知当前执行器停止，结束本轮监控和会话执行。按钮无需模型决策。停止后不续跑，不自动重发任务。中断的动作保留故障锁，网页区分停止请求、执行端反馈及尚未确认的物理状态。

| 当前工具 | 人工停止处理 |
| --- | --- |
| `wam_start`、`wam_operate` | 向本次启动的 Piper 客户端发送 SIGTERM 并检查退出状态。停止后续指令下发，不发电子急停，无法据此确认物理停稳。 |
| `run_composite_skill` | 中断进行中的各设备动作并取消剩余步骤。已经发出的开爪指令无法撤回。停止后检查 `steps` 中各设备反馈。 |
| `load_arms_position`、`arms_zero` | 中断插值或归零。对已经下发过关节目标的手臂，读取新的双臂 CAN 反馈，用实测关节角覆盖原目标，连续检查 5 次反馈，容差 1°。不改变夹爪目标。反馈缺失、保持失败或无法确认时，机械臂可能继续运动。 |
| `control_gripper` | 阻止尚未下发的开合动作。已经发出的单次指令无法撤回。 |
| `navigate_to_pose` | 若已下发任务，调用 NAVIS 的 `/agx_smach_operate` 结束本次导航，等待调度器确认。 |
| `move_for_duration` | 停止速度指令流并写入零速度。 |
| `lift_move` | 请求停止，检查连续两次零转速反馈。 |
| 只读工具和监控 | 取消本轮读取和等待，同时停止当前仍在后台运行的 WAM。 |

人工停止会中止本轮并保留故障。Agent 的 `wam_finish` 用于正常提前结束并复核结果。WAM 取消或超时时会终止本次脚本进程，退出状态不明时必须检查现场和客户端日志。停止依赖浏览器、网络和驱动响应，不能替代硬件急停。双臂使能按钮独立于 Agent 回合。

### 工具和观测

- `monitor_capabilities` 返回相机、已配置的视觉后端、缓存上限 `camera_history_s` 和各路实际缓存范围 `lookback_ranges`。`newest_s` 和 `oldest_s` 分别表示最新帧与最早帧距今的秒数，空缓存为 `null`。范围内仍可能缺帧。`monitor_manage` 的 `start`、`update`、`stop` 分别启动、更新和关闭观察。停止观察不会停止执行中的 WAM。
- `monitor_status` 返回近期事件、策略、观察错误、夹爪和操作进度。`monitor_wait` 等待事件、结束或超时，等待期间无需轮询模型。传入 `cameras` 可在返回事件时一并查看画面。相机不可用时仍返回事件和 `observation_error`。等待结果用 `monitor_active` 标记策略是否开启，省略完整策略、空的近期记录、空的夹爪和观察错误字段及重复标识。用事件 `id` 回看，用 `operation.operation_id` 继续等待。完整策略和事件见 `monitor_status`，完整姿态标定和阈值见 `observe_robot`。
- `monitor_wait` 同时指定 WAM 操作 ID 和 `head` 时，从首次夹爪变化起和操作结束时，自动附带最多 3 张头部历史帧。夹爪监控关闭或不可用时从首次等待起采样。范围从本次 WAM 开始或上一回成功取头图起，最多最近 8 秒。取靠近起点、中央和末尾的帧，跳过缺失、冻结和重复图像。先按时间返回历史帧，再返回当前所选相机和可选骨架。按 `frames` 的顺序、`kind`、`received_at` 和 `age_s` 区分各帧。历史帧不参与当前姿态的时间差计算。抽帧无法保证捕获所有瞬间。
- `observe_robot` 和 `analyze_scene` 默认读取最新画面。相机 ID 用逗号分隔，例如 `head,right_wrist`。传 `lookback_s=29` 回看 29 秒前的画面，或传本轮的 `event_id` 和 `offset_s=-10` 回看事件前 10 秒。两种方式互斥。`lookback_s` 允许 0–120 秒，`offset_s` 允许 −120 至 +5 秒，默认 0。目标时刻须已到达并在最近 120 秒内。
- 外部机位 `third` 仅在同一会话内固定。Agent 在任务期间按 `refresh_fps`（默认 10 Hz）从与录像共用的 RTSP 连接采样最新解码帧，缓存最多 120 秒。连续 0.5 秒没有新鲜样本时用 JPEG 快照补充观测。快照不填补 MP4 中的断流间隔。未配置 RTSP 时，录制期间复用 MJPEG，其他任务读取快照。新建会话会清空第三人称缓存。只有选中该视角时才向模型发送画面。疑似滑脱、落点不明或大件被箱沿托住时，可用 `observe_robot(cameras="third", lookback_s=1)` 回看，或在一次 `monitor_wait` 中选 `head,right_wrist,third`。两个工具混合取图时，若外部画面不可用而机载画面可用，会保留机载画面并附 `observation_error`。辅助分析要求所选画面全部可用。
- `third` 的 `received_at` 是接收时间，`age_s` 包含预估延迟 `estimated_delay_s`。快照以请求发出为参考，RTSP 使用 H.264 SEI 中的 `steward-frame-id`，MJPEG 使用 `X-Frame-Id`，结合最近状态中的帧号、帧率、帧龄估算，缺少时以接收时间为准。估算超过 0.5 秒的画面仅供回看，无法保证捕捉到全部掉落瞬间。录像仍按接收时间编码。
- 每路机载相机从连接后开始在内存中缓存最近 120 秒的 JPEG，独立于录制开关。断开或重启后重新积累。按主机接收时刻选择离目标时间 0.5 秒以内的帧，各路用于对齐的时间差最多 0.35 秒。超出缓存或缺帧会返回该路的缓存范围。相机离线、画面过期、重复帧持续超过配置时限或时间差过大会拒绝观测。快照接口没有曝光时间，无法证明传感器同步。
- `analyze_scene` 向指定的视觉后端请求一次独立观察。只有同时设置 `STEWARD_LOCAL_VLM_BASE_URL` 和 `STEWARD_LOCAL_VLM_MODEL`，`monitor_manage` 和 `analyze_scene` 才向 Agent 提供 `local` 选项。配置齐全不保证服务在线。密钥可放入 `STEWARD_LOCAL_VLM_KEY`。本地服务需兼容 OpenAI Chat Completions，支持 JPEG 数据 URL，并返回含 `status`（normal、attention 或 unknown）和 `evidence` 的 JSON 对象。未配置时不会自动转发到其他服务。

默认 `events` 模式仅检测事件。WAM 只通过双臂 CAN 实测开度变化触发夹爪事件，标注 measured。默认阈值为 3 毫米，同一方向连续变化合并。默认 WAM 执行时每 4 秒触发检查，其他阶段每 15 秒检查，连续 20 秒无新 chunk 或夹爪变化触发提醒。选用 local 或 deepseek 时按间隔进行后台视觉判断，前次请求未结束时跳过新采样。DEBUG 和 PROGRESS 不唤醒模型。ATTENTION 默认唤醒，可用 `wake_attention=false` 关闭。DECISION_REQUIRED 和 CRITICAL 始终唤醒等待。同步导航等工具仍需等调用返回才能处理已收集的事件。

已配置双臂反馈且开启任务监控时，运行中的 WAM 会复用只读姿态缓存。右臂离开收回区后，连续至少 0.25 秒满足以下条件会触发一次 DECISION_REQUIRED。夹持中心已收回（当前前伸不超过 240 mm），且手臂抬高、夹爪近水平（俯仰角在 ±10° 内）、朝上或朝下（仰角或俯角至少 30°）之一成立。右臂六个关节均在零位 ±1° 内时不触发并重置计时，夹爪开度不影响判断。夹爪朝下时沿用 `right_arm_retracted_down`，其余符合条件的姿态报告 `right_arm_retracted`。同一操作内要重新前伸至 `extended`（当前至少 400 mm）才能再次触发。姿态缺失中断计时并报告观察错误，恢复反馈后自动继续。事件只唤醒等待或在下一次等待时返回，不能中断模型推理，也不会自行发出停止或运动指令。主 Agent 根据相机证据判断持物并调用 `wam_finish`。

真机控制台允许连续调用 `monitor_wait`、`monitor_status`、`wam_status` 和 `observe_robot`，其他工具仍受 DSH 重复调用提醒约束。系统提示负责通用执行规则和真机运动限制，Task Context 维护库房流程和现场例外，`factory-wam-operation` 维护预设、视觉判据及纠偏方式。

主 Agent 直接看图时，DSH 保存原始附件。控制台为每次 DeepSeek 请求设置 2.5 MiB 的图片预算（按 Base64 字节计）。超额时 DSH 按出现顺序从最早的图开始替换为占位文字，记录 `image/offload`，后续请求沿用。保留张数随图片大小变化，可能只保留一组中的部分画面。需要补看时按事件或时间从相机缓存重新取图。此预算不改变相机缓存时长、视频录制或独立视觉分析。

辅助分析将画面和观察目标发送到选定后端，请求与结果保存在 `wam.log_dir/observations/<任务 ID>/<证据 ID>/`，应按现场数据要求保护和清理。日志留存独立于监控任务的生命周期。

### 实时双臂姿态

加载带有 `arm_pose` 的真机配置后，控制台以约 20 Hz 被动接收两路 CAN 的六个关节角和夹爪开度。两侧反馈的接收跨度最多 50 ms，最近 200 帧保存在内存中，断开配置时清空。显示和采样不申请运动控制权，不调用模型，也不会唤醒主 Agent。网页以约 10 Hz 读取当前连接的 `GET /api/arms/pose?generation=…`。默认斜视和复位视角均从机器人左后方观察，可拖动旋转、滚轮缩放或切换预设视角。蓝色为左臂，橙色为右臂，白色箭头表示夹爪朝向，绿色为头部相机及估算视野。

`monitor_capabilities.arm_pose` 表示已配置采集。主 Agent 调用 `observe_robot` 或 `monitor_wait` 时可独立选择以下两项，默认均关闭。

- `include_arm_state=true` 返回 `arm_state`，包括关节角（度）、开度（毫米）、估算夹持中心（TCP）、指向、相对肩部高度、距镜头距离、两夹持点间距和近期变化。仅请求状态即可用文本判断姿态。
- `include_arm_render=true` 从同一帧生成一张四视图骨架图，含斜视、俯视和左右臂侧视。需要同时观察现场时显式传入 `cameras`，例如 `{"include_arm_state":true,"include_arm_render":true,"cameras":"head,right_wrist"}`。不带姿态选项时，`observe_robot` 默认看头部，`monitor_wait` 默认不取图。

`monitor_wait` 返回时取最新反馈。姿态只保留最近 200 帧，约 10 秒。联合回看时可能只有历史画面可用。当前姿态最长允许 300 ms 延迟，历史采样须在目标前后 150 ms 内。缺少匹配样本时不会用当前值代替。联合观测中的 `camera_skew_ms` 为姿态接收时刻减去各相机接收时刻。出现部分失败时检查 `arm_pose_error` 和 `observation_error`，等待结果仍保留事件及 WAM 终态。

[设备配置](configs/agilex-cobot-magic.json)使用随升降平台移动的坐标系，原点在两底座轴心连线的中点，安装面高度为零，XYZ 依次向前、向左、向上。底座间距 612 mm，左右夹持中心沿法兰局部 Z 轴前移 145 mm。头部位置取 [17.94, 0, 615] mm，水平位置沿用[原厂安装点](https://raw.githubusercontent.com/agilexrobotics/mobile_aloha_sim/split_aloha/split_aloha_mid_360/urdf/split_aloha_mid_360.xacro)相对[双臂底座](https://raw.githubusercontent.com/agilexrobotics/mobile_aloha_sim/split_aloha/split_aloha_mid_360/urdf/split_aloha_mid_360_with_piper.xacro)的标称偏移。改装后的光轴从竖直向下往前偏约 40°，`head_angles_deg` 按左偏角和相对水平的下俯角填写 [0, 50]。视野采用现场 640×480 RGB 内参，假定无横滚，忽略畸变和遮挡。图中视锥画到 700 mm 深处，`tcp_in_head_frustum` 只判断夹持中心是否投影在画幅内，不限制远端深度。

`thresholds_mm` 控制空间描述。默认以高于或低于肩部 120 mm 区分抬高和低位，低位且向下至少 30° 标为下探。前向坐标 ≥400 mm 标为前伸，≤240 mm 标为收回。估算骨架距镜头 ≤200 mm 标为靠近镜头，两夹持点间距 ≤150 mm 标为接近。趋势比较约 0.30–0.45 秒前的反馈，变化达到 12 mm 才标注方向。无可比较样本时趋势为 null。这些几何估算只辅助理解姿态，无法证明实际可见、净空、离地高度或持物成功。

### WAM 执行和停止

`wam_start` 复用 `wam_operate` 的参数和串行运动限制，立即返回操作 ID。随后调用 `monitor_wait` 并传入该 ID。`wam_status` 可查询 Piper 客户端报告的已完成 chunk 数。监控和等待期间 WAM 持续运行。调用 `wam_finish` 后等待终态，客户端可能在 chunk 中途停止。`finishing` 仅表示已请求结束。脚本正常响应提前结束时返回 `finish_reason=script_finish`，执行完整预算时返回 `budget`。两种结果均须由 Agent 复核抓取效果。

工厂采集时，Agent 优先复用监控返回的实时画面与双臂反馈，缺少决策依据时再补查。手臂抬高收回到头部相机附近并趋稳，通常表示一次抓取尝试已结束。WAM 可能继续尝试，主 Agent 根据持物和物料去向决定是否提前结束，避免重复取料。若物料去向或件数不明且头部视野受阻，按工厂技能在 WAM 结束、双爪无持物后加载「左臂观察采集框」并读取左腕画面。该姿态会移动双臂。提前正常结束不会主动归零、张爪或发送电子急停。阻塞接口 `wam_operate` 保留给明确不需要中途监控的调用。

抓空或掉回正确源箱时，Agent 可让 WAM 继续尝试。正常结束或达到 chunk 上限后仍未取到，Agent 可按当前现场重新发起，使用新的操作 ID。持续无进展时按任务上下文调整起始位置。掉入采集框的目标计入已取数量。故障锁、人工停止和实际运动互斥仍由运行时执行。

## 不移动真机的验证

```sh
PYTHONPATH=steward/src python3 -m pytest --noconftest -q steward/tests/test_real_arm_pose.py steward/tests/test_real_monitoring.py steward/tests/test_real_motion.py steward/tests/test_real_console.py steward/tests/test_real_skills.py
pnpm --dir steward/dsh run build
STEWARD_PYTHON=python3 node --test steward/dsh/test/ego-motion.test.mjs
node --check steward/src/steward/ego/real/console/static/app.js
```

Python 测试使用模拟驱动，DSH 录制测试使用独立 HTTP 模型与设备接口，验证模型经 ctx.ego 调用清除故障、导航和升降工具、每轮上下文快照及清空后的续聊。真实模型只读验证可用 `--no-actuation` 启动后要求“只调用 ego_state，禁止任何运动”。这些检查不替代首次真机导航、升降和停止距离验收。

## VeOmni WAM 与双臂归零部署

`wam_start` 和 `wam_operate` 只接受 `prompt`（非空，最多 8000 字符）与 `max_chunks`（1–10000 的整数）。操作员在 `factory-wam-operation` 的同一行维护任务名、英文指令和执行上限。任务名用于选取预设和命名录像。工具不再接收 `timeout_s`、速度、平滑或其他客户端参数。Steward 仍保留 600 秒的进程执行期限。

归零前若检测到硬件急停，工具拒绝执行。归零要求连续 5 次新反馈中全部 12 个关节距零位不超过 1°。打开夹爪时仍需有效开度反馈，左右夹爪各允许 10 毫米误差。超过时返回 `gripper_arrival_confirmed=false` 和提示，不因开度偏差等待、重试或急停。关节到位不能证明持物已释放。执行中超时或非人工取消会请求双臂电子急停，机械臂可能下落。人工点击“停止任务”时请求保持实测关节角。清除软件故障不会解除硬件急停。归零过程中如已采到反馈，失败结果中的 `last_feedback` 保存最近一次关节角度、夹爪开度和误差。

[机器人 JSON](configs/agilex-cobot-magic.json) 默认使用 `wam.adapter=veomni-script`。真机控制台启动时读取 `wam.server`，使用 Linux 的 `lsof` 和 `/proc` 检查指定端口和上一次尚在加载的服务进程。复用已识别的 WAM 监听进程，也能复用本控制台先前启动、仍在加载的模型。若端口已占用且无法识别 WAM，保留原进程并报告冲突。启动命令为 `PYTHON_BIN=<server.python> bash <server.script> --port <server.port>`。退出控制台、断开机器人、停止任务都保留服务端。

默认服务端和客户端都位于 `/home/agilex/models/agent_wam/Causal-WAM-Veomni/scripts/causal_cosmos3/`。每次调用执行 `bash <client_script> --prompt "<prompt>" --max-chunks <max_chunks> --port 8003`。端口来自 `wam.server.port`，Agent 只能传入任务指令与 chunk 上限。其他参数由客户端配置提供。

服务端日志为 `wam.log_dir` 下的 `server-8003.log`，启动新模型时覆盖，复用服务时保留。服务端在 CUDA 预热完成前就会绑定端口。对于有启动记录的进程，控制台等到服务端输出 `Causal inference listening on ws://` 和配置端口后才允许发起任务，避免通过 WebSocket 探测占用推理会话。没有本地启动记录的外部 VeOmni 服务按监听状态接入，无法从本地日志确认预热进度。启动失败、服务进程退出或客户端脚本缺失时查看“设备与接口”和日志。

加载配置后，操作员可在“设备与接口”的 VeOmni WAM 卡片上点击“停止”或“重启”。停止会向当前服务端发送 SIGTERM，5 秒后仍未退出则发送 SIGKILL。服务停止后保持关闭，重启会在确认旧进程退出后启动新模型。任务执行期间两个按钮禁用。控制台通过 `POST /api/wam/server` 提交 `action`（`stop` 或 `restart`）、当前 `generation` 和一次性 `nonce`。此操作不提供给 Agent。

自管模型服务时移除 `wam.server`。此时控制台不启停模型服务，也不传 `--port`，可选的 `wam.api_url` 仅用于加载时读取网站 `GET /status`。旧驱动仅在显式配置 `veomni-web` 时使用，脚本出错不会切换驱动或重试。

脚本通过 `exec` 启动 Piper 客户端，保留原 PID。停止仅针对该 PID，不影响模型服务或其他客户端。收到 SIGTERM 后 4 秒内未退出则发送 SIGKILL，强制退出按故障处理。正常提前结束要求客户端报告 `stopped` 并返回 130，跑满预算要求报告 `complete`、完成指定数量的 chunk 并返回 0。

Steward 在 `wam.log_dir` 下按次保存请求、进度、worker 日志、客户端输出 `client.log` 和结果。操作员会话录像由控制台独立保存。

## 按方向、速度、时间移动底盘

`move_for_duration` 支持 `forward`（前进）、`backward`（后退）、`turn_left`（左转）、`turn_right`（右转）、`shift_left` / `shift_right`（左右横移，需底盘硬件支持）。方向相对底盘自身，不是地图坐标轴。`speed` 为正数，省略时使用 **0.2**，硬上限 **0.5**；平移单位 m/s，转向单位 rad/s，超过上限直接拒绝。`duration_s` 范围 0.1–60 秒，从心跳握手成功后开始计时。例：`{"direction":"backward","speed":0.2,"duration_s":2}`；省略 speed 仍使用 0.2。坐标导航 `navigate_to_pose` 使用独立的速度参数：默认平移 0.2 m/s、旋转 0.2 rad/s，硬上限分别为 0.5 m/s、0.8 rad/s。

操作员明确发出的移动指令视为已观察通道和机械臂姿态并授权执行，不例行二次确认；已知存在外部导航任务或控制器冲突时仍应停止并报告。工具通过 `/run_management/virtual_joy` 以 10 Hz 发送速度，保持心跳；它不规划路径、不校验地图目标，也不能承诺导航避障或精确位移。时间到或取消后发送零速度；取消、连接断开、心跳丢失和停止发送失败均保留故障，不自动重试。连接失败且尚未发送运动时不额外发送移动或停止指令。

接口没有运动确认回执。`state=succeeded` / `command_stream_complete=true` 表示定时指令及零速度写入完成，`stop.write_acknowledged` 仅表示本地 socket 写入成功，`physical_stop_confirmed` 仍为 false；不能据此声称已移动准确距离、旋转准确角度或已停稳。网页结果摘要会直接显示“物理停稳尚未确认”，按已授权步骤继续，不能仅因该字段为 false 而例行要求操作员再次确认；若有具体异常或相互矛盾的反馈则停止并说明。驱动测试见 `steward/tests/test_real_timed_move.py`，全部使用模拟 socket，不移动真机。

## 操作员指令与确认

Agent 按操作员下达任务后不再回复的方式工作。它根据本轮指令、Task Context、技能和工具默认值自主执行，复用仍有效的观测，过程中不询问。需要现场信息时主动调用只读工具。仍缺少必要参数、目标不明确或设备异常时，停止依赖动作并报告原因。

在「已支持的 Skills」里编辑 `composite-skills` 可新增、修改或删除自动执行的组合。保存时校验所有声明，下一轮 Agent 和运行时使用同一版本。只有带 `steward-composite` 标记的 YAML 代码块会成为可执行流程。保存和加载配置都不会触发运动。

快速移动到指定位置使用 `run_composite_skill(name="move_to_target", x=…, y=…, heading_deg=…, height_mm=…)`。地图坐标单位为米，最终朝向为 −180 至 180 度，升降高度为 150–750 整数毫米。执行前校验全部参数、地图、定位与导航空闲状态。底盘以 0.2 m/s 后退 2.5 秒并发送零速，名义位移 0.5 米。后退不检测后方障碍，零速写入不证明物理停稳。重新定位后先 X 后 Y 导航。NAVIS 坐标导航段平移上限 0.5 m/s，旋转上限 0.8 rad/s。升降与第一段导航同时发起，两者均成功才结束。失败或停止时取消进行中的导航或停止升降，不再发送下一段。

仅 `agilex-cobot-magic` 的 `move_to_target` 组合会自动选择横移。后退前后与目标朝向的最短角差均须在 5° 内，后退后的朝向和目标朝向也须在同一地图轴方向的 5° 内。面向 ±Y 时可沿 X 横移，面向 ±X 时可沿 Y 横移。其余路段仍由 NAVIS 规划，可能转向。普通单点导航和独立曼哈顿技能不变。

内部步骤 `lateral_shift` 只发送车身横向速度，指令最高 0.3 m/s，接近目标时减速。横移途中速度反馈超过指令上限不会单独触发停车。横移不设固定距离上限，受声明的每段超时限制。当前 Ranger Mini 配置要求里程计与地图定位一致，按车体前伸 0.56 米、后伸和左右各 0.4 米加 0.13 米余量检查局部地图中沿途最近一米。横移检查底盘状态 `base_state` 和故障码 `fault_code`，不要求 `control_mode` 为 0。横移没有原生绕障，未知或非空栅格、反馈过期、偏离路径或持续无进展会中止组合。已发出横移时请求零速，连续读取静止轮速并复核地图位姿后才报告成功。网络中断时可能无法确认停车。

横移时，里程计与地图定位允许相差 100 mm 和 5°。下发横移至确认停车期间，位置容差再按两路反馈时间差每秒增加 300 mm。超限日志记录两路位姿、时间差、实际偏差和阈值，工具结果保留 `feedback.pose_check`。此项只检查两路定位的一致性。

仅当横移后还有 NAVIS 坐标导航时，横移途中垂直于行进方向的偏移上限和停稳后的拐点位置容差为 100 mm。横移作为最后一段时，途中偏移上限为 50 mm。最终目标沿用组合声明的 50 mm 和 5°。相对起步朝向的漂移上限为 2.5°，反向移动上限为 30 mm，越过目标上限为 35 mm。途中超限时，`feedback.path_check` 记录触发项、实测值、阈值和起步及触发时的里程计位姿。

`move_to_target` 后退并重新定位后，两段移动共用一次 NAVIS 登录和一条控制连接。先横移后坐标导航时，横移期间用独立 HTTP 请求预存下一段的点任务（`/set_task`）。横移控制线程持续处理定位、地图、轮速和停止请求。拐角仍须发送零速、确认轮速静止并读取停稳后的新位姿。只有到位、预存成功、导航空闲、地图一致且反馈有效时才设置导航速度和避障，复核后调用 `/run_list_task`。停止或中断时先停止对应动作，随后清理未启动的预存任务。若启动请求已发出但结果不明，按导航取消流程处理，不删除可能在运行的任务。

DEBUG 导航日志以毫秒记录横移准备、零速到停稳（`zero_to_stopped`）、停稳到新定位（`stopped_to_pose`）、预存耗时（`save_task`）及交接时剩余等待（`remaining_save_wait`）、参数设置（`configure`）、零速到启动请求（`zero_to_dispatch`）和请求应答耗时（`run_list_task`）。收到启动后的正向轮速反馈时记录 `zero_to_forward_feedback`，表示从发出零速到首次检测到前进速度超过 0.01 m/s 的时间。预存与横移重叠，不能把各项直接相加。

取料时每次只取一个库存单位。Agent 在移动底盘或操作升降柱前先让双臂归零，归零后手臂未动时可复用结果。两个持物例外都在 WAM 结束后执行。一是大件夹持稳定但远端仍搭在源箱边沿或留在箱内时保持夹紧，以 0.2 m/s 后退 2.5 秒，名义距离 50 cm。后退后确认整件已脱离且仍夹稳再下放。二是按物体大小调用 [composite-skills](../../../../../dsh/packages/dsh-bundle-ego-real/skills/composite-skills/SKILL.md) 的入框组合。运行时并行调至 150 mm 和加载下放姿态，保持夹爪目标。两者到位后打开右爪，再将双臂归零。归零前提与例外由提示和技能引导，驱动不做碰撞规划。

主 Agent 在整段执行期间等待工具返回，结束后按 Task Context 复核。返回的 `steps` 包含各步参数和结果，`release_verified=false` 表示未验证实际释放。任一动作失败或缺少到位反馈时中止其余步骤，通知并行中的升降柱停止或双臂保持。运行时在驱动清理结束后释放运动权限，失败保留组合故障锁。已经下发的动作不会回滚。

驱动返回 `task_success=unknown` 时，Agent 根据现有证据判断结果。优先使用当前状态和现场画面，仅需追溯关键变化时回看历史。动作效果不明时先查清再决定下一步。故障恢复所需的操作员停稳确认和检查事实不由一般运动指令替代。
