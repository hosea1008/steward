---
name: composite-skills
description: 真机组合技能目录，含多目标连续执行和 Agent 决策。需要固定流程时按名称选择，例如快速移动到指定位置（坐标、朝向和升降高度），将左爪小件或右爪持物放入本体采集框，或切换左腕视角看采集框及附近地面。可同时包含普通技能和自动执行的组合。
---

# 组合技能目录

普通流程按需组合使用。`steward-composite` 声明的流程用一次 `run_composite_skill` 执行。运行时按顺序推进，`parallel` 组内并行执行，全部成功后进入下一步。禁止重复下发内部动作。中断时查看 `steps` 和当前状态，先分清已完成的部分，设备仍有故障、停稳未确认或人工停止时不继续运动。

## 将左爪小件放入本体采集框

仅左爪夹稳一件小物料、右爪为空、物料已脱离源箱且 WAM 已结束时，调用 `run_composite_skill(name="place_left_small_in_bin")`。这是持物升降特例，不提前归零。组合保持夹爪开度，升降到 150 mm 与左臂下放并行，两者成功后只开左爪，再双臂归零。物料已掉入框或左爪已空时跳过。大件不用左臂。

```steward-composite
name: place_left_small_in_bin
steps:
  - parallel:
      - lift_move: {action: height, height_mm: 150, timeout_s: 60}
      - load_arms_position: {name: 左臂下放小物体姿态, follow_gripper: false}
  - control_gripper: {side: left, action: open}
  - arms_zero: {timeout_s: 30, open_grippers: false}
```

## 将右爪持有的物体放入本体采集框

仅在右爪仍持有目标物且左爪为空时执行。物料已掉进采集框或右爪已空时跳过整个组合。这是持物升降特例，WAM 结束后无需先归零。按实际持物大小与悬垂范围选择一项。小物体调用 `run_composite_skill(name="place_small_in_bin")`，大物体调用 `run_composite_skill(name="place_large_in_bin")`。升降柱保持 150 mm 目标高度，禁止追加升降或执行 `home`。按任务上下文计数。组合成功时，`release_verified=false` 表示工具未检测松爪结果，无需因此复查。

### 小物体

```steward-composite
name: place_small_in_bin
steps:
  - parallel:
      - lift_move: {action: height, height_mm: 150, timeout_s: 60}
      - load_arms_position: {name: 右臂下放小物体姿态, follow_gripper: false}
  - control_gripper: {side: right, action: open}
  - arms_zero: {timeout_s: 30, open_grippers: false}
```

### 大物体

```steward-composite
name: place_large_in_bin
steps:
  - parallel:
      - lift_move: {action: height, height_mm: 150, timeout_s: 60}
      - load_arms_position: {name: 右臂下放大物体姿态, follow_gripper: false}
  - control_gripper: {side: right, action: open}
  - arms_zero: {timeout_s: 30, open_grippers: false}
```

## 左腕观察采集框和附近地面

两项都会移动双臂，需 WAM 已结束、双臂停稳且双爪无持物。调用一次即返回到位后的左腕画面。若姿态已到位但取图失败，只用 `observe_robot(cameras="left_wrist")` 补看。

### 看采集框

掉落去向或件数被遮挡时调用 `run_composite_skill(name="observe_collection_bin")`。

```steward-composite
name: observe_collection_bin
steps:
  - load_arms_position: {name: 左臂观察采集框, follow_gripper: false}
  - observe_robot: {cameras: left_wrist}
```

### 看附近地面

看框后仍不确定是否落地时调用 `run_composite_skill(name="observe_nearby_floor")`。

```steward-composite
name: observe_nearby_floor
steps:
  - load_arms_position: {name: 左臂观察采集框附近地面, follow_gripper: false}
  - observe_robot: {cameras: left_wrist}
```

## 移动到目标位置

需要快速移动并调节升降柱时使用。调用前双臂须已归零，归零后未动臂就不重复归零。调用一次 `run_composite_skill(name="move_to_target", x=目标X, y=目标Y, heading_deg=朝向角度, height_mm=升降高度)`。从库位查询、操作员或任务上下文取得当前地图的 X、Y（米）、相对地图 +X 的朝向（−180 至 180 度）和已建立零点的升降柱目标高度（150–750 整数毫米）。缺项、地图不匹配或需要后退但已知后方受阻时不执行。只要求底盘导航、原地采集或入框时不使用此组合。

组合自动查询全部库位（含空库位），用出发时实时定位计算与同一地图最近库位的平面直线距离。仅距离 ≤ 1 米时后退一次，名义 30 厘米（0.2 m/s × 1.5 秒），随后重新定位。更远时直接导航。查询失败不移动。禁止额外后退、重复导航或另发升降指令。按先 X 后 Y 执行。起终朝向差不超过 5° 且车身横向与对应地图轴对齐时，运行时自动横移该段，指令最高 0.3 m/s，遇阻停止，不会绕障。其他路段走 NAVIS 坐标导航，平移、旋转上限分别为 0.5 m/s、0.8 rad/s。升降与整段导航并行并等待双方成功。按返回反馈汇报最终位姿和实测高度，后退距离和严格直角轨迹均无实测保证。

```steward-composite
name: move_to_target
steps:
  - if_within_location_m: 1
    move_for_duration: {direction: backward, speed: 0.2, duration_s: 1.5}
  - parallel:
      - manhattan_navigation: {x: $x, y: $y, heading_deg: $heading_deg, speed: max, timeout_s: 120, position_tolerance_m: 0.05, heading_tolerance_deg: 5}
      - lift_move: {action: height, height_mm: $height_mm, timeout_s: 60}
```

## 连续执行与决策

整单取料优先用 `run_composite_skill(name="visit_and_pick", items=[...])`。按要求的顺序每种物料一行，先核实库存、库位和地图，按可取数量设 repeat。首次提交前双臂归零、双爪全开，未动过的归零状态复用。只抓住不放、无目标坐标、未解决的掉落或持物问题走单独工具。

- 每行必填 x、y、heading_deg、height_mm、goal、prompt、max_chunks。label 写物料编码，repeat 为正整数，默认 1，展开最多 50 件。goal 按 factory-wam-operation 写监控目标，prompt 和 max_chunks 原样复制预设。禁止传步骤、工具名或表达式。
- 运行时并行准备监控和移动。实时位置及朝向已达标则不离站，仅在高度超差时调柱。到位后自动启动 WAM。每次返回 awaiting_review 时本件已启动，立即用 `monitor_wait(operation_id=review_id, cameras=对应视角)`。按 `operation.arm` 选视角，left 用 `head,left_wrist`，right 用 `head,right_wrist`，不要重复启动。
- 确认恰好夹稳所需的一件、整件脱离且可直接入框，按实际持物侧从返回的 choices 选择。左爪小件选 `left_small`，右爪按大小选 `small` 或 `large`。调用 `run_composite_skill(name="visit_and_pick", review_id=本次编号, choice=所选分支)`，无需另发 wam_finish。该调用结束当前 WAM，等停止和关节反馈，执行所选组合，随即进入下一项。每次只用最新编号。succeeded 才表示整单流程执行结束，按实际入框情况计数。
- 实际持物侧与分支不符、需补看、可能多抓、掉落或大件未脱离时，先单独结束 WAM 并按现场规程处理。未改变机器人状态、无掉落时可在 WAM 正常结束后选择分支。发生异常、另发运动或手动停止后旧决策失效。根据步骤核对已完成部分，只为剩余需求重新计划，禁止重放整单。
- 只有声明 return_and_retreat 的连续流程，在上一项开爪、实测双爪全开且已开始双臂归零后，才可按原离站条件同步直退。调柱、横移、旋转和坐标导航仍等归零成功。不要单独并发运动。

```steward-composite
name: visit_and_pick
for_each: items
overlap: return_and_retreat
steps:
  - parallel:
      - skill: {name: move_to_target, x: $x, y: $y, heading_deg: $heading_deg, height_mm: $height_mm}
      - monitor_manage: {goal: $goal}
  - wam_start: {prompt: $prompt, max_chunks: $max_chunks}
  - agent_review:
      choices: {small: place_small_in_bin, large: place_large_in_bin, left_small: place_left_small_in_bin}
```
