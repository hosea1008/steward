---
name: composite-skills
description: 真机组合技能目录。需要固定流程时按名称选择，例如快速移动到指定位置（坐标、朝向和升降高度），或将右爪持物放入本体采集框。可同时包含普通技能和自动执行的组合。
---

# 组合技能目录

普通流程按文字步骤执行。每个 `steward-composite` 代码块声明一个自动流程，选中后按名称和声明的入参只调用一次 `run_composite_skill`。运行时依次执行 steps，parallel 组内并行执行，全部成功后才继续。中间无需 Agent 介入，禁止重复下发内部动作。失败、结果不明或收到停止指令时中止，不补做后续步骤。

## 将右爪持有的物体放入本体采集框

按实际持物大小与悬垂范围选择一项。小物体调用 `run_composite_skill(name="place_small_in_bin")`，大物体调用 `run_composite_skill(name="place_large_in_bin")`。升降柱保持 150 mm 目标高度，禁止追加升降或执行 `home`。成功后按任务上下文复核，开爪指令下发不代表物料已经入框。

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

## 移动到目标位置

需要快速移动到指定位置并同时调节升降柱时使用。调用一次 `run_composite_skill(name="move_to_target", x=目标X, y=目标Y, heading_deg=朝向角度, height_mm=升降高度)`。从操作员或任务上下文取得当前地图的 X、Y（米）、相对地图 +X 的朝向（−180 至 180 度）和已建立零点的升降柱目标高度（150–750 整数毫米）。缺项、地图不匹配或已知后退受阻时不执行。只要求底盘导航、原地采集或入框时不使用此组合。

组合已包含离开工位的安全后退，禁止额外后退、重复导航或另发升降指令。后退一次，名义 0.5 米，随后重新定位。按先 X 后 Y 执行。起终朝向差不超过 5° 且车身横向与对应地图轴对齐时，运行时自动横移该段，指令最高 0.2 m/s，遇阻停止，不会绕障。其他路段走 NAVIS 坐标导航，平移、旋转上限分别为 0.5 m/s、0.8 rad/s。升降与整段导航并行并等待双方成功。按返回反馈汇报最终位姿和实测高度，后退距离和严格直角轨迹均无实测保证。

```steward-composite
name: move_to_target
steps:
  - move_for_duration: {direction: backward, speed: 0.2, duration_s: 2.5}
  - parallel:
      - manhattan_navigation: {x: $x, y: $y, heading_deg: $heading_deg, speed: max, timeout_s: 120, position_tolerance_m: 0.05, heading_tolerance_deg: 5}
      - lift_move: {action: height, height_mm: $height_mm, timeout_s: 60}
```
