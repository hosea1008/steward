# 真机 profile 与 skills

本 bundle 的默认配置服务于独立工位运行时；真机控制台通过 [RealChat.patch](../../../src/steward/ego/real/console/chat.py) 选择 motion provider 和原生工具，同时开启 Harness 的 `tool-skill` 和一个只读取本包技能快照的 `skill-filesystem` provider。普通工位 profile 的技能加载开关保持独立。

`skills/<name>/SKILL.md` 是真机技能的唯一维护入口。控制台连接机器人时，[SkillCatalog](../../../src/steward/ego/real/console/skills.py) 校验并建立这些文件的快照；模型 provider 和网页编辑器使用同一份快照，网页保存可在空闲时替换快照。首次模型请求由原生 Harness 发布技能名称和描述，模型通过 `skill({name})` 按需加载全文；目录和工具结果进入会话日志。技能规程不增加设备权限，执行仍通过已有 tools → `ctx.ego` → provider → 驱动，不启用 shell、文件操作工具或代码执行。

[manhattan-navigation](skills/manhattan-navigation/SKILL.md) 分解 X 后 Y 的途经点导航，规则对应参考导航客户端 `navigate_to_manhattan` 的 hard 模式：拐点为目标 X、起点 Y，拐点朝向为下一段 Y 的方向，任一轴重合时直接发送最终位姿。没有工厂封装的固定中心点、安全区后退或目标收缩重试，也不依赖参考代码安装路径。现有工具只保证目标位姿验收，实际绕障轨迹仍由 NAVIS 规划。具体步骤、默认超时和容差只在 skill 正文维护。

## 添加组合技能

[composite-skills](skills/composite-skills/SKILL.md) 是多个流程共用的普通 Harness 技能。每个流程使用独立的二级标题。需要 Agent 中途观察或判断时，用有序列表写明调用和交回 Agent 的位置。也可以在一个任务中穿插普通工具和自动执行段。

在 [composite-skills/SKILL.md](skills/composite-skills/SKILL.md) 中用独立的 `steward-composite` 代码块声明自动流程。标题和正文说明何时选它。网页保存会校验并写入硬盘，下一轮任务即可按名称调用 `run_composite_skill`，无需修改代码或重启。保存不会运行任何动作。直接编辑磁盘文件后需重新连接配置。

````markdown
## 小物体下放示例

```steward-composite
name: example_place_small
steps:
  - parallel:
      - lift_move: {action: height, height_mm: 150, timeout_s: 60}
      - load_arms_position: {name: 右臂下放小物体姿态, follow_gripper: false}
  - control_gripper: {side: right, action: open}
  - arms_zero: {timeout_s: 30, open_grippers: false}
```
````

- 每个代码块只写一个 YAML 对象，标记顶格独占一行。`name` 以小写英文字母开头，最长 64 位，可含小写字母、数字、下划线和连字符，全文件唯一。避免 YAML 保留字，必要时给名称加引号。
- `steps` 是非空列表，每项是一条工具调用或一组 `parallel`。各项按顺序执行。固定姿态流程的并行组必须恰好包含一次 `lift_move` 和一次 `load_arms_position`，两项全部成功后才继续。
- 左腕观察组合以单独的 `load_arms_position`（`follow_gripper: false`）接 `observe_robot: {cameras: left_wrist}` 结束。取图只能是最后一步，不支持并行、历史时刻或本次任务之外的事件。参见[左腕观察](skills/composite-skills/SKILL.md#左腕观察采集框和附近地面)。看框、看地面分成两个组合，Agent 按需选择。
- 固定姿态流程的运动步骤支持示例中的四个工具，参数与[单独调用](../../../src/steward/ego/real/console/README.md)一致。升降只允许设高 150–750 mm。双臂归零默认打开双爪，需要保持夹爪目标时写明 `open_grippers: false`。动作参数必须是固定值，不支持变量、嵌套组合或脚本。
- 运行前检查全部姿态记录，失败或停止后不执行剩余步骤。开爪成功仅表示命令已下发。校验不判断路径净空。需要 Agent 介入时，把流程拆成多个独立代码块，在普通技能文字中说明何时观察及如何选择下一段。

### 快速移动到指定位置

[移动到目标位置](skills/composite-skills/SKILL.md#移动到目标位置) 是带目标参数的组合。第一步用 `if_within_location_m` 指定正数距离阈值（米），仅当出发点到同地图最近库位的平面距离不超过阈值时调用一次 `move_for_duration` 后退。第二步必须用 `parallel` 同时声明 `manhattan_navigation` 和 `lift_move`。四个参数分别使用 `$x`、`$y`、`$heading_deg`、`$height_mm` 占位。运行时只接受这四个目标字段，地图取当前配置，`speed: max` 取坐标导航的平移与旋转上限。每段超时和两项容差由声明指定。升降仅发起一次。

`manhattan_navigation` 是组合内的路径声明，由运行时按 [manhattan-navigation](skills/manhattan-navigation/SKILL.md) 的规则调用底盘驱动。修改途经点规则时同步更新 `composite.py`、这两份技能和 `tests/test_real_composite_navigation.py`。

### 循环和决策

以 [连续执行与决策](skills/composite-skills/SKILL.md#连续执行与决策) 为例。添加 `for_each: items` 后，`steps` 按传入顺序逐行执行。用 `skill` 引用同一文件中的普通固定动作或移动组合。引用可先于定义，不能引用迭代组合或带图像的组合。固定动作只填名称。移动的四个目标参数各用一个 `$字段名` 绑定。调用者只能提供这些字段和可选的 `label`、`repeat`，展开最多 50 项。运行前校验全部行，执行每个子组合前加载它引用的姿态和现场数据。

可把 `monitor_manage` 与一个子组合放在同一个 `parallel` 里。需要 WAM 时先声明监控目标，再以 `wam_start` 和 `agent_review` 结尾。监控的 `goal`、WAM 的 `prompt` 和 `max_chunks` 也用字段引用。用 `choices` 把每个决策名映射到固定动作组合。每次启动 WAM 后交回主 Agent 观察，收到当前编号和选择后才执行分支。仅打开单侧夹爪的组合只对匹配的抓取侧开放，运行时在返回和接受选择时检查同一份可用分支列表。无需 WAM 的流程可以只按顺序调用子组合。

`overlap: return_and_retreat` 仅适用于首个子组合为移动的流程。移动声明的库位半径最多 1 m，直退速度最多 0.2 m/s，持续时间最多 1.5 秒。仅当选中分支末尾依次单独开爪、双臂归零并保持夹爪目标时，归零才能与下一项直退重叠。具体触发和停止条件见[控制台说明](../../../src/steward/ego/real/console/README.md#连续取料)。

## 添加真机 skill

1. 在 `skills/` 下新增一个目录及 `SKILL.md`，目录名与 YAML frontmatter 的 `name` 一致，使用最多 64 字符的小写字母、数字和连字符；`description` 写清适用任务，正文不能为空。这里的规程供模型调用，不设置 `disable-model-invocation: true`。
2. 正文声明已有工具、输入来源、单位、执行顺序、成功判据和失败出口。仅用当前真机 profile 的工具；缺少能力时先按[工具注册流程](../dsh-tool-ego-real/README.md#添加真机工具的流程)接入工具。地点、物料坐标等现场数据放 task context，设备地址放机器人配置。
3. 不另加 Python 名称列表、前端卡片或系统提示词全文。目录扫描自动产生网页目录和模型目录，网页根据同一个名称按需显示完整文本。当前只支持一级目录内的自包含 `SKILL.md`；脚本及其他资源不自动复制，不能把它们当作已安装能力。
4. 新增文件或外部修改完成静态和行为验证后，断开并重新连接机器人配置，或重启控制台，加载新快照。新建聊天会话保留当前机器人连接及其技能快照，不负责热更新。执行过程中修改源文件不会替换正在使用的规程。
5. 验证模型请求含技能摘要、`skill` 加载正文、工具调用遵循规则，以及失败后不执行依赖动作；同时检查网页目录和全文一致、新增第二个技能也能自动发现。技能不是确定性的路径执行器；必须由运行时强制的限速、互斥、参数校验和停止机制不能只写在技能文本里。

## 验证

从仓库根目录使用安装了 `real` 依赖的 Python 3.11+：

```sh
PYTHONPATH=steward/src python3 -m pytest -q steward/tests/test_real_skills.py steward/tests/test_real_console.py steward/tests/test_real_motion.py
STEWARD_PYTHON=python3 node --test steward/dsh/test/ego-motion.test.mjs
```

录制测试使用假模型和假设备，验证原生发现、正文加载、工具可见性及会话记录。仅在有意进行真实模型评估且已配置 `DEEPSEEK_API_KEY` 时运行以下检查；它调用真实模型，但设备 HTTP 服务全部是隔离的模拟接口，不连接真实底盘：

```sh
STEWARD_TEST_REAL_SKILL=1 STEWARD_PYTHON=python3 node --test steward/dsh/test/ego-manhattan-live.test.mjs
```

评估覆盖正负 Y 方向、同 X、同位置但需朝向调整、首段失败、定位无效和仅规划任务。通过这些检查不等于已经完成真机路径验收。

[factory-wam-operation](skills/factory-wam-operation/SKILL.md) 由操作员逐行维护任务名、英文 prompt 和 max_chunks。Agent 按同一行传递指令与上限，其他推理参数由 Piper 客户端配置。主 Agent 根据当前反馈决定等待 WAM 自主重试、提前结束或在终态后重新发起，按组合技能放料并按 Task Context 处理特殊情况。

控制台支持直接编辑并保存已有 skill 的完整文件。`SkillCatalog.save` 校验正文和 frontmatter、比较编辑基线与磁盘内容，并原子替换源文件；`RealChat.save_skill` 在任务锁内拒绝忙碌时修改。成功后下一轮重建原生技能目录快照，并在正常会话日志中写入技能版本更新提示，要求模型重新加载。文件名和 frontmatter 的 `name` 不允许通过网页重命名。新增文件或外部修改仍需重新连接配置；网页冲突和保存错误保留草稿供核对。
