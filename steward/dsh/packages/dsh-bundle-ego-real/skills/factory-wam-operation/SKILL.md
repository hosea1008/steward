---
name: factory-wam-operation
description: 真机工厂物料 WAM 操作规程。袋装纸盒、黑色盒子、袋装蓝线采集，以及袋装纸盒和袋装蓝线归还；包含精确 prompt、chunk 预算和独立双臂归零顺序。黑色盒子归还未支持。
---

# 工厂 WAM 操作

适用于已加载真机配置的 Cobot Magic。只调用已注册工具，不编程、不运行脚本。位置、朝向、地图、升降高度从操作员任务上下文取得；本 skill 不提供物料坐标。

## 调用前

根据指令和 task context 确定物料、采集或归还意图，以及任务是否需要导航。操作员明确要求在当前位置操作时直接执行，不额外索要地图坐标或例行询问现场安全、持物是否稳妥。操作员发出明确指令即视为已观察现场并授权执行；仅在必要任务信息缺失或工具反馈有具体冲突时询问。需要导航时先使用 `manhattan-navigation`，检查导航返回成功；升降仅在明确要求且参数已知时调用 `lift_move`。先通过 `ego_state` 检查故障，已有故障时停止依赖动作，不自动清除故障或重试。

## 已支持任务

将下列英文 prompt 原样传入 `wam_start`，并使用对应 `max_chunks`。默认 `timeout_s=600`，其余参数使用运行时默认值；操作员明确给出其他预算或通用调参时可覆盖，但必须在工具允许范围内。一次 chunk 是一次服务端推理响应，不是视频帧数或成功次数。

| 物料 | 操作 | prompt | max_chunks |
| --- | --- | --- | --- |
| 袋装纸盒 | 采集 | Pick up one box from the material box and hold it steady with the right arm. | 8 |
| 袋装纸盒 | 归还 | Place the held box into the green target box with the right arm. | 5 |
| 黑色盒子 | 采集 | Pick up the big black box and hold it steady with both arms. | 13 |
| 袋装蓝线 | 采集 | Sweep across the packaged blue wires with the left arm, then pick up one with the right arm. | 18 |
| 袋装蓝线 | 归还 | Place the held blue wire into the green target box with the right arm. | 4 |

**黑色盒子归还未接入。** 不为它猜 prompt，不借用其他物料的归还步骤，不拼接升降、张爪等动作模拟归还；说明尚未支持并停止该部分任务。

## 监控流程

1. 按当前物料、任务上下文和阶段确定观察目标。调用 `monitor_capabilities` 确认相机和视觉能力。通过 `observe_robot` 查看当前工作区，检查目标、姿态和可见性。缺少必要画面时停止依赖动作，报告缺失证据。
2. 通过 `monitor_manage` 启动或更新本任务的监控。根据任务自主填入 goal、相机、夹爪阈值、检查间隔和无进展超时。优先用 events，关注夹爪开闭和物料离开容器的过程。右臂操作主要看 head,right_wrist，双臂配合或左臂扫料时可加入 left_wrist。可按需让已配置的 local 或 deepseek 做独立场景观察。
3. 调用 `wam_start` 后立即用返回的 operation_id 调用 `monitor_wait`。需要直接看图时给 monitor_wait 传 cameras，例如 head,right_wrist，将当前画面随事件一起返回，减少一次模型往返。每次只发一个工具调用。监控事件会唤醒主 Agent，等待和推理期间 WAM 持续执行。查看事件、实际开度和最新画面，必要时用 `observe_robot` 回看 event_id 附近的画面。指令目标、实测开度、辅助模型判断都不能单独证明任务完成。
4. 采集时检查正确物料恰好一件、离开料箱并稳定持有。袋装蓝线的左臂扫料是中间步骤。黑色盒子需要双臂协同。归还时确认物料已进入绿色目标箱且夹爪已释放。仍在正常执行时继续等待。已完成、明显抓空、抓错、抓多、掉落、失去必要画面或无法判断能否继续时，若还在运行则调用 `wam_finish`，再用 `monitor_wait` 等待终态。紧急危险才调用 `body_stop`。
5. 检查 operation.state。running 和 finishing 均可能继续动作，禁止下发其他运动、归零或结束对话。到达预算可能先于判断，已结束的操作无需再发停止。执行成功后重新看最新画面核实最终效果。不能确认时报告未知，停止依赖动作。失败或异常不得擅自重试。
6. 搬运时可更新监控目标为持物稳定，导航返回后检查 `monitor_status` 与最新画面。当前同步导航期间只能收集事件。监控不再需要时用 `monitor_manage` 停止。

## 结果与归零

`state=succeeded` 和 `execution_complete=true` 仅表示 WAM 正常结束。`task_success=unknown` 表示驱动没有验证物料结果。主 Agent 依据本任务的实际观测报告结果和不确定性。

采集完成后保持当前双臂/夹爪目标，不自动调用 `arms_zero`，不张开夹爪。指令已包含后续搬运且目的地明确时，按该授权继续导航；缺少目的地时只询问目的地，不再次要求现场安全确认。

袋装纸盒或袋装蓝线归还操作返回 `state=succeeded` 且确认放置成功后，按归还规程调用 `arms_zero`，参数为 `{"timeout_s":30,"open_grippers":true}`。它将双臂关节归零并把双夹爪张开到各自设备报告的最大行程；固定 10% 速度，到位必须有新鲜反馈。独立归零默认打开夹爪，`open_grippers` 可省略，不询问是否张开；若操作员要求保留夹爪目标，使用 `open_grippers=false`，不重复询问是否允许归零。

执行失败、取消、超时、必需控制反馈缺失或执行结果不确定时停止依赖动作，报告故障和日志目录，不自动再次推理、归零、释放持物或清除故障。电子急停后的设备恢复需要现场处理；`clear_motion_fault` 只清除软件锁，不解除设备急停。
