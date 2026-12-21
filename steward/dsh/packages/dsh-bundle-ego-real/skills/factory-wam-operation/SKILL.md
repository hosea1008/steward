---
name: factory-wam-operation
description: VeOmni 工厂取料规程。右臂取线缆、提大塑料袋边缘、提小塑料袋边缘或取胶带，含精确 prompt、chunk 预算和监控停止条件。
---

# 工厂 WAM 操作

适用于已加载真机配置的 Cobot Magic。只调用已注册工具。根据操作员指令和 task context 确定目标、工位与是否需要导航。仅使用明确对应当前物料的位置、朝向和升降高度，禁止套用其他物料的坐标。明确要求在当前位置操作时不索要工位坐标。先通过 `ego_state` 检查故障，已有故障时停止依赖动作，不自动清除故障或重试。需要导航时先使用 `manhattan-navigation` 并检查结果。升降仅在明确要求且参数已知时调用。

## 已支持任务

将匹配行的英文 prompt 原样传给 `wam_start`。默认 `timeout_s=600`，其余参数使用运行时默认值。一次 chunk 对应一次服务端推理响应。32 是执行上限，达到目标时立即请求提前结束。操作员明确指定的预算或通用参数须在工具允许范围内。

| 右臂任务 | prompt | max_chunks |
| --- | --- | --- |
| 提大塑料袋边缘 | use the right arm to pick up the edge of the large plastic bag from the box | 32 |
| 提小塑料袋边缘 | use the right arm to pick up the edge of the small plastic bag from the box | 32 |
| 取胶带 | use the right arm to pick up the tape from the box | 32 |

仅支持表内四项取料任务。未指明塑料袋大小且上下文无法区分时，只询问大小。没有归还预设，遇到未支持的任务应说明限制，不沿用旧会话的 prompt 或自行拼接动作。

## 监控流程

1. 按当前物料、任务上下文和阶段确定观察目标。调用 `monitor_capabilities` 确认相机和视觉能力。通过 `observe_robot` 查看当前工作区，检查目标、姿态和可见性。缺少必要画面时停止依赖动作，报告缺失证据。
2. 通过 `monitor_manage` 启动或更新本任务的监控。根据任务自主填入 goal、相机、夹爪阈值、检查间隔和无进展超时。优先用 events，关注夹爪开闭和物料离开容器的过程。主要看 `head,right_wrist`，按需通过 `include_arm_state` 或 `include_arm_render` 辅助判断姿态。可按需让已配置的 local 或 deepseek 做独立场景观察。
3. 调用 `wam_start` 后立即用返回的 operation_id 调用 `monitor_wait`。需要直接看图时给 monitor_wait 传 cameras，例如 head,right_wrist，将当前画面随事件一起返回，减少一次模型往返。每次只发一个工具调用。监控事件会唤醒主 Agent，等待和推理期间 WAM 持续执行。查看事件、实际开度和最新画面，必要时用 `observe_robot` 回看 event_id 附近的画面。指令目标、实测开度、辅助模型判断都不能单独证明任务完成。
4. 取线缆或胶带时检查右臂是否以夹爪稳定提起一件目标物。提塑料袋时核对大小、是否夹住并提起目标袋的边缘，检查有无连带提起其他物料。仍在正常执行时继续等待。已完成、明显抓空、抓错、抓多、掉落、失去必要画面或无法判断能否继续时，若还在运行则调用 `wam_finish`，再用 `monitor_wait` 等待终态。紧急危险才调用 `body_stop`。
5. 检查 operation.state。running 和 finishing 均可能继续动作，禁止下发其他运动、归零或结束对话。到达预算可能先于判断，已结束的操作无需再发停止。执行成功后重新看最新画面核实最终效果。不能确认时报告未知，停止依赖动作。失败或异常不得擅自重试。
6. 搬运时可更新监控目标为持物稳定，导航返回后检查 `monitor_status` 与最新画面。当前同步导航期间只能收集事件。监控不再需要时用 `monitor_manage` 停止。

## 结果与归零

`state=succeeded` 和 `execution_complete=true` 仅表示 WAM 正常结束。`task_success=unknown` 表示驱动没有验证物料结果。主 Agent 依据本任务的实际观测报告结果和不确定性。

采集完成后保持当前双臂/夹爪目标，不自动调用 `arms_zero`，不张开夹爪。指令已包含后续搬运且目的地明确时，按该授权继续导航；缺少目的地时只询问目的地，不再次要求现场安全确认。

执行失败、取消、超时、必需控制反馈缺失或执行结果不确定时停止依赖动作，报告故障和日志目录，不自动再次推理、归零、释放持物或清除故障。电子急停后的设备恢复需要现场处理；`clear_motion_fault` 只清除软件锁，不解除设备急停。
