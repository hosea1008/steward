---
name: factory-wam-operation
description: VeOmni 工厂采集与本体采集框放料。右臂提大塑料袋边缘、提小塑料袋边缘或取胶带，含抓取预设、监控和原地下放规程。
---

# 工厂 WAM 操作

到达取料库位并完成升降调整后，用本技能执行单件抓取与入框。先通过 `ego_state` 检查故障、运动权限和活动动作。按操作员指令和最新任务上下文确定要执行的阶段。完整采集包括右臂抓取和原地放入本体下方的采集框。本件从抓取到入框复核期间底盘保持静止，抓取阶段不调整升降柱，入框阶段按 `composite-skills` 设置高度。明确只抓取保持时不放料，只放置已持物料时跳过 WAM 抓取。

## 已支持任务

操作员维护下表的任务名、英文 prompt 和 max_chunks。选择匹配的任务，将同一行的 prompt 和 max_chunks 原样传给 `wam_start`，不自行改写或调整上限。其余参数沿用 Cobot Magic 网页已保存的配置。max_chunks 是单次尝试的上限，无需用完所有 chunk。若操作员另设任务总预算或次数限制，重试也计入其中。

| 右臂任务 | prompt | max_chunks |
| --- | --- | --- |
| 抓取大件物料 | use the right arm to pick up the edge of the large plastic bag from the box in the top center | 128 |
| 抓取小件物料 | use the right arm to pick up the edge of the small plastic bag from the box in the bottom center | 128 |
| 抓取特殊物料（胶带） | use the right arm to pick up the tape pack from the box in the bottom center | 128 |

仅使用表中维护的抓取预设。未指明袋子大小时结合当前任务上下文和最新画面识别，仍无法唯一确定则报告阻塞，不猜测、不追问。没有归还预设。入框使用已录姿态和夹爪工具，不编造 WAM 放料 prompt。

## 监控流程

1. 通过 `monitor_capabilities` 确认相机和视觉能力。启动前用 `observe_robot(cameras="head,right_wrist", include_arm_state=true)` 核实目标、双臂初始姿态和可见性。已有本阶段的新鲜观测时直接复用。缺少必要证据时停止依赖动作。
2. 用 `monitor_manage` 启动或更新监控，目标包括夹爪开闭、物料离开源箱、手臂抬高收回及趋稳。优先用 `events`，开启夹爪事件和定期检查唤醒，根据动作节奏选择检查间隔和无进展超时。即使夹爪没有变化，也要及时检查双臂。
3. 每次 `wam_start` 后立即用新返回的 `operation_id` 调用 `monitor_wait`，同时传 `cameras="head,right_wrist"` 和 `include_arm_state=true`。每次唤醒都检查操作状态、画面和双臂反馈。若动作仍有进展，继续等待事件。仅在证据不足时补看其他相机或用 `observe_robot` 对比不同时刻。等待和推理期间 WAM 仍在执行。
4. **提前结束信号**：本次尝试中任一参与动作的手臂抬高、收回到头部相机附近，随后不再大幅移动，即使仍有轻微晃动，也视为本次 WAM 尝试已完成。结合前后画面、`arm_state.arms` 的位置与 `trend`、`tcp_delta_mm` 判断。`raised`、`retracted`、`near_head_camera` 可辅助判断。排除起始时就停在镜头旁的闲置手臂、运动中短暂经过镜头或单帧静止。无需等到完全静止、夹爪再次变化或预算耗尽。
5. 观察到上述信号、已明确完成抓取、明显抓空、抓错、抓多、掉落、持续无进展或失去必要观测时，若 `operation.state=running`，立即调用 `wam_finish` 请求网页停止执行，可能在 chunk 中途停止。处于 `finishing` 时只用同一操作 ID 的 `monitor_wait` 等待终态。已结束则直接复核。紧急危险才用 `body_stop`。终态前禁止发起下一次 WAM、其他运动或结束对话。

## 抓取复核与原地入框

手臂收回仅表示尝试结束。`state=succeeded` 和 `execution_complete=true` 仅表示 WAM 正常结束，`task_success=unknown` 表示驱动没有验证物料结果。主 Agent 立即检查终态后的头部和右腕画面及夹爪反馈。优先使用终态返回的新鲜观测，缺少时调用 `observe_robot` 补看。根据实际持物情况自主决定下一步。

- **抓稳**。右爪稳定提起一件正确物料并脱离源箱，无其他物料被带起。提袋时核对袋子大小和夹持边缘。按下方流程继续，不再启动抓取。
- **明确抓空**。仅在 WAM 正常结束、确认空爪、目标仍在源箱内可取、当前姿态允许再次抓取且 `ego_state` 显示无故障、运动可用、无活动动作时，自主决定是否值得重试。决定重试时保持当前姿态，不自动归零或松爪。复用或更新当前监控，按原预设重新调用 `wam_start`，使用新的操作 ID 监控。对比同一件物料历次尝试的接近、接触、夹持和提起情况。连续没有进展、重复同一种抓空或已无可行改善时停止并报告，不因剩余 chunk 继续空跑。
- **异常或证据不足**。抓错、抓多、掉落、可能仍持物、无法确认结果或操作员已停止时，不重试、不下放、不释放。说明结果和具体阻塞原因。不要把夹爪开度或手臂位置单独作为抓空或成功的依据。

确认抓稳后，按任务上下文判断是否继续入框。持物期间不自动调用 `arms_zero`。需要放料时加载或复用 `composite-skills` 中的「将右爪持有的物体放入本体采集框」。复用终态观测选姿态，连续执行组合直至双臂归零，不在动作之间插入看图。组合结束后按任务上下文复核入框，不重复归零，不为收尾移动升降柱。下一件按任务上下文重新判断库位与高度。

进入下放阶段时可将监控目标更新为持物稳定、释放与入框。监控不再需要时用 `monitor_manage` 停止。执行失败、取消、操作超时、必需控制反馈缺失或执行结果不确定时停止依赖动作，报告故障和日志目录，不自动重试、归零、释放持物或清除故障。电子急停后的设备恢复需要现场处理。`clear_motion_fault` 只清除软件锁，不解除设备急停。
