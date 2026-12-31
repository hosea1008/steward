// The production console overlay runs against isolated model and motion HTTP fixtures.
import assert from 'node:assert/strict'
import { test } from 'node:test'
import { execFile } from 'node:child_process'
import { once } from 'node:events'
import { mkdtemp, mkdir, readFile, rm, writeFile } from 'node:fs/promises'
import { createServer } from 'node:http'
import { tmpdir } from 'node:os'
import { join, resolve } from 'node:path'
import { promisify } from 'node:util'
import { launchProfile } from './profile-test.mjs'

const root = resolve(import.meta.dirname, '../..')
const toolNames = ['detect_drops', 'set_alarm_light', 'query_locations', 'query_materials', 'arms_zero', 'body_stop', 'control_gripper', 'ego_state', 'get_lift_state', 'get_navigation_state', 'lift_move', 'list_arms_positions', 'load_arms_position', 'move_for_duration', 'navigate_to_pose', 'record_arms_position', 'run_composite_skill', 'skill', 'wam_operate', 'monitor_capabilities', 'monitor_manage', 'monitor_status', 'monitor_wait', 'observe_robot', 'analyze_scene', 'wam_start', 'wam_status', 'wam_finish'].sort()
const jpeg = '/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAAgGBgcGBQgHBwcJCQgKDBQNDAsLDBkSEw8UHRofHh0aHBwgJC4nICIsIxwcKDcpLDAxNDQ0Hyc5PTgyPC4zNDL/2wBDAQkJCQwLDBgNDRgyIRwhMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjL/wAARCAAgACADASIAAhEBAxEB/8QAFQABAQAAAAAAAAAAAAAAAAAAAAj/xAAUEAEAAAAAAAAAAAAAAAAAAAAA/8QAFAEBAAAAAAAAAAAAAAAAAAAAAP/EABQRAQAAAAAAAAAAAAAAAAAAAAD/2gAMAwEAAhEDEQA/AJ/AAAAAAAB//9k='
// Two legal JPEG comment segments approximate the deployed camera size without storing photos.
function cameraFrame(batch) {
  const source = Buffer.from(jpeg, 'base64')
  const comment = Buffer.concat([Buffer.from([0xff, 0xfe, 0xea, 0x62]), Buffer.alloc(60000, batch)])
  return Buffer.concat([source.subarray(0, 2), comment, comment, source.subarray(2)]).toString('base64')
}
const gripperResult = {state: 'succeeded', side: 'right', action: 'open', gripper_targets_um: {right: 100000},
  commanded_sides: ['right'], arrival_checked: false, physical_result: 'unverified'}
const poseList = {state: 'succeeded', count: 1, skipped: 0, positions: [
  {name: '准备', comment: '右臂靠近工作台', captured_at: '2026-12-17T02:00:00+00:00',
    arms: {left: {joint_angles_deg: [0, 5, -7, 0, 0, 0], gripper_opening_mm: 20},
      right: {joint_angles_deg: [0, 4, -5, 0, 0, 0], gripper_opening_mm: 1.6}}},
]}
const liftFeedback = { state: 'succeeded', height_mm: 219.875, origin: 'homed_this_boot', homed_at_unix_s: 1749999900, speed_rpm: 0,
  current_a: 0.12, fault_bits: 0, down_limit: false, up_limit: false, received_at_unix_s: 1750000000 }
const navigationFeedback = { state: 'succeeded', pose_valid: true, location_lost: false,
  pose: { x: 1.2, y: -.4, heading_deg: 90 }, map_name: 'fixture-map',
  scheduler_status: 3, navigation_status: { status: 3, text: 'task finish', map_name: 'fixture-map' } }
const timedMoveFeedback = {state: 'succeeded', command_stream_complete: true, direction: 'backward',
  speed: .3, speed_unit: 'm/s', duration_s: 2, commands_sent: 20,
  stop: {requested: true, write_acknowledged: true, controller_acknowledged: false, physical_stop_confirmed: false}}
test('console native calls carry tool descriptions and the saved context on every turn', { timeout: 90000 }, async t => {
  const home = await mkdtemp(join(tmpdir(), 'ego-motion-'))
  t.after(() => rm(home, { recursive: true, force: true }))
  const cwd = join(home, 'workspace')
  await mkdir(cwd)
  const requests = [], modelRequests = [], modelRequestTimes = []
  let failure
  let waits = 0
  const runtime = createServer(async (req, res) => {
    try {
      let raw = ''
      for await (const data of req) raw += data
      const { token, ...body } = JSON.parse(raw)
      assert.equal(token, 'fixture-token')
      requests.push({ path: req.url, ...body })
      const frame = body.tool === 'monitor_wait' ? cameraFrame(++waits) : jpeg
      res.writeHead(200, { 'Content-Type': 'application/json' })
      res.end(JSON.stringify(req.url === '/state' ? { mode: 'fake', map_name: 'fixture-map', last_result: {state: 'failed', error: 'fixture failure'} }
        : body.tool === 'detect_drops' ? {event_id: 7, frames: ['third', 'head', 'right_wrist'].map(
          camera => ({camera, kind: 'current', jpeg}))}
        : body.tool === 'monitor_wait' ? {events: waits === 3
            ? [{kind: 'right_arm_retracted', level: 'DECISION_REQUIRED', forward_mm: 177, elevation_deg: 38}]
            : [], frames: [
            ...[3.5, 2, .5].map(age_s => ({camera: 'head', kind: 'history', age_s, jpeg: frame})),
            {camera: 'head', kind: 'current', frame_id: 'test-frame', jpeg: frame},
            {camera: 'left_wrist', kind: 'current', jpeg: frame}, {camera: 'right_wrist', kind: 'current', jpeg: frame},
            {camera: 'third', kind: 'current', jpeg: frame}, {camera: 'arm_skeleton', kind: 'estimated_geometry', jpeg: frame}], arm_state: {tcp_spacing_mm: 612}}
        : body.tool === 'observe_robot' && body.arguments.include_arm_render
          ? {frames: ['head', 'left_wrist', 'right_wrist', 'third', 'arm_skeleton'].map(camera => ({camera, jpeg}))}
        : body.tool === 'observe_robot' ? {arm_state: {frame: 'lift_mount_midpoint', arms: {left: {gripper_mm: 61}}}}
        : body.tool === 'wam_start' ? {operation_id: '0123456789abcdef0123', state: 'running'}
        : body.tool === 'run_composite_skill' && body.arguments.name === 'visit_and_pick'
          ? body.arguments.items ? {state: 'awaiting_review', review_id: 'fixture-id', choices: ['small']}
            : {state: 'succeeded', completed_items: 1, total_items: 1}
        : body.tool === 'run_composite_skill' && body.arguments.name === 'move_to_target' ? {state: 'succeeded', name: 'move_to_target'}
        : body.tool === 'run_composite_skill' && body.arguments.name === 'observe_collection_bin'
          ? {state: 'succeeded', name: body.arguments.name, frames: [{camera: 'left_wrist', frame_id: 'after-pose', jpeg: cameraFrame(4)}]}
        : body.tool === 'run_composite_skill' ? { state: 'succeeded', name: body.arguments.name, release_verified: false }
        : body.tool === 'control_gripper' ? gripperResult
        : req.url === '/query-locations' ? {state: 'succeeded', location_count: 1, not_found: [], ambiguous: [],
          locations: [{location_code: '库位11', map_name: 'fixture-map', x: 2, y: -1, heading_deg: 75, height_mm: 250}]}
        : req.url === '/query-materials' ? {state: 'succeeded', results: [{query: '001', status: 'matched',
          matches: [{material_code: '001', name: '样品', remark: '袋装', total_quantity: 2, inventory_consistent: true,
            location_count: 1, locations: [{location_code: 'A01', quantity: 2, map_name: 'fixture-map', x: 2, y: -1, heading_deg: 75, height_mm: 250}]}]}]}
        : req.url === '/list-arms-positions' ? poseList
        : req.url === '/lift-state' ? liftFeedback
        : req.url === '/navigation-state' ? navigationFeedback : body.tool === 'load_arms_position' ? {state: 'succeeded', arrival_confirmed: true} : body.tool === 'move_for_duration' ? timedMoveFeedback : { state: 'succeeded', mode: 'fake' }))
    } catch (error) { failure = error; res.writeHead(500); res.end('{}') }
  }).listen(0, '127.0.0.1')
  await once(runtime, 'listening')
  t.after(() => { runtime.closeAllConnections(); runtime.close() })
  const gateway = createServer(async (req, res) => {
    try {
      let raw = ''
      for await (const data of req) raw += data
      const request = JSON.parse(raw)
      assert.deepEqual(request.tools.map(t => t.function.name).sort(), toolNames)
      const step = modelRequests.length
      const providers = name => request.tools.find(t => t.function.name === name).function.parameters.properties.provider.enum
      const vision = step === 40 ? ['local', 'deepseek'] : ['deepseek']
      assert.deepEqual(providers('analyze_scene'), vision)
      assert.deepEqual(providers('monitor_manage'), ['events', ...vision])
      modelRequestTimes.push(Date.now())
      modelRequests.push(request)
      assert.ok(step <= 40)
      const effort = step < 15 ? 'low' : step < 17 ? undefined : step < 40 ? 'max' : 'high'
      assert.equal(request.thinking.type, effort ? 'enabled' : 'disabled')
      assert.equal(request.reasoning_effort, effort)
      const currentUser = request.messages.filter(m => m.role === 'user' && typeof m.content === 'string'
        && m.content.includes('当前任务上下文')).at(-1)?.content
      assert.ok(currentUser)
      assert.match(currentUser, step < 15 ? /模拟物料位置由操作员提供/ : step <= 16 ? /"task_context": ""/ : /新会话保留的任务资料/)
      if (step >= 15) assert.match(currentUser, /操作员已保存以下 skill 更新/)
      if (step === 17) {
        assert.doesNotMatch(JSON.stringify(request.messages), /在模拟设备依次调用|只读确认当前上下文已清空/)
        assert.ok(!request.messages.some(m => m.role === 'tool'))
      }
      const system = request.messages.filter(m => ['system', 'developer'].includes(m.role)).map(m => m.content).join('\n')
      assert.doesNotMatch(system, /run_code|编写可复用/)
      assert.match(system, /第三人称相机 third.*机位仅在本会话内固定/)
      assert.match(system, /object_dropped.*detect_drops\(live=true\).*不要翻记录/)
      assert.match(system, /上轮事件 ID.*不触发新一轮复核/)
      assert.match(system, /空爪导航.*快速移动组合.*双爪实时全开反馈.*WAM、持物移动、下放.*仍须检测就绪/)
      assert.match(system, /不例行追问现场安全/)
      assert.match(system, /执行中不询问/)
      assert.match(system, /操作员下达指令后不会再回复/)
      assert.match(system, /直接调用一次 set_alarm_light.*红灯闪烁.*red_flash.*蜂鸣器报警.*buzzer.*red_flash_buzzer/)
      assert.match(system, /避免重复查询/)
      assert.match(system, /自主选用、组合和重试/)
      assert.match(system, /优先当前工具反馈和实时状态/)
      assert.match(system, /仅当实时信息无法解释关键变化时回看历史/)
      assert.match(system, /查询和技能加载可并行/)
      assert.match(system, /速度参数优先省略/)
      assert.match(system, /没有给出距离、时长或目标时.*不移动也不归零/)
      assert.match(system, /移动底盘或操作升降柱前双臂必须归零/)
      assert.match(system, /仅两个持物例外.*入框组合.*远端仍搭在源箱边沿.*50 cm.*2\.5 秒/)
      assert.doesNotMatch(system + currentUser, /每次调用一个工具|未知结果不重试|失败立即停止依赖动作|不得自动重试/)
      assert.match(system, /库房取料.*factory-wam-operation/)
      assert.match(system, /未确认持物不下放/)
      assert.match(system, /抓稳就立即调用 wam_finish.*不等 WAM 自行放料/)
      assert.match(system, /设备故障.*不得强行动作或自动清故障/)
      assert.match(JSON.stringify(request.messages), /真机组合技能/)
      assert.doesNotMatch(system, /右臂下放[大小]物体姿态|入框后.*自动归零/)
      assert.match(system, /list_arms_positions/)
      assert.match(system, /control_gripper/)
      assert.match(JSON.stringify(request.messages), /manhattan-navigation/)
      if (step === 7) {
        const loaded = JSON.stringify(request.messages.filter(m => m.role === 'tool'))
        assert.match(loaded, /use the left arm to pick up the tape pack from the box in the bottom center/)
        assert.match(loaded, /无需用完所有 chunk/)
        assert.doesNotMatch(loaded, /误入邻框很少发生/)
        assert.match(loaded, /前伸不判错框，仅在下探、夹取阶段判断错框/)
        assert.match(loaded, /经过邻框上方.*不判错框.*gripper_closing.*预调开度.*只触发观察/)
        assert.match(loaded, /实际下探位置.*深入邻框.*下探或闭合.*wam_finish.*不等提起/)
        assert.match(loaded, /已提起的物体与目标物料明显不符.*wam_finish/)
        assert.match(loaded, /明确错框、错料或已抓稳.*只发 .*wam_finish.*不等收臂.*运行期间不调用 .*query_materials.*query_locations.*操作终态/)
        assert.match(loaded, /left_arm_retracted.*left_arm_retracted_down.*right_arm_retracted.*right_arm_retracted_down.*核对本次头部序列和同侧腕.*大件只在右臂同时收回且抬高/)
        assert.match(loaded, /抓稳一件.*wam_finish.*不等 WAM 自行开爪或入框/)
        assert.match(loaded, /结束取图.*大件用 .*monitor_wait.*head,right_wrist,third.*缺第三人称时用 .*observe_robot/)
        assert.match(loaded, /近乎竖直.*下缘仍抵在源箱沿.*未脱离/)
        assert.match(loaded, /下缘贴近箱沿.*observe_robot.*third.*收臂事件ID.*对照终态.*判为未脱离/)
        assert.match(loaded, /重力.*夹持点下方.*优先怀疑远端.*托住/)
        assert.match(loaded, /先侧立.*摊平.*不能单独决定后退/)
        assert.match(loaded, /远端越过前沿.*同一角度的静止画面不能消除遮挡/)
        assert.match(loaded, /收回到头部相机附近.*轻微晃动/)
        assert.match(loaded, /保持当前姿态，不自动归零或松爪/)
        assert.match(loaded, /允许 WAM 自主重试/)
        assert.match(loaded, /用完预算仍未取到.*自主重新发起/)
        assert.match(loaded, /掉进采集框计一件/)
        assert.match(loaded, /先查第三人称全画面.*画面边角.*不预设落点/)
        assert.match(loaded, /detect_drops\(live=true\).*是否真掉.*落在哪里.*不按事件时间前后取帧/)
        assert.doesNotMatch(loaded, /本次掉落事件ID|回看分离到停稳/)
        assert.match(loaded, /源箱仍有同类物料不能证明掉回源箱.*去向未明.*不据此重试/)
        assert.match(loaded, /有意外掉落迹象且第三人称无法确认落点或掉落件数时.*直接调用左腕看框组合/)
        assert.match(loaded, /paused.*终态.*跳过.*wam_status.*wam_finish.*joint_motion/)
        assert.match(loaded, /遮挡时换视角.*不让.*analyze_scene/)
        assert.match(loaded, /看框后仍无法判断是否落地.*run_composite_skill.*observe_nearby_floor.*取图失败.*observe_robot.*left_wrist/)
        assert.match(loaded, /伸出采集框边缘、挂在采集框沿都算入框，无需复查/)
        assert.match(loaded, /持物后退一次.*50 cm.*0\.2 m\/s.*2\.5 秒.*确认整件已脱离且仍夹稳再下放/)
        assert.match(loaded, /已滑脱或空爪时不执行持物后退/)
        assert.match(loaded, /双爪无持物.*run_composite_skill.*observe_collection_bin/)
        assert.match(loaded, /没有检测事件.*疑似多抓.*复用最新画面/)
      }
      if (step === 1) {
        const loaded = JSON.stringify(request.messages.filter(m => m.role === 'tool'))
        assert.match(loaded, /X 后 Y 的执行顺序/)
        assert.match(loaded, /cx != tx/)
      }
      const calls = [
        { name: 'skill', arguments: {name: 'manhattan-navigation'} },
        { name: 'ego_state', arguments: {} },
        { name: 'get_navigation_state', arguments: {timeout_s: 5} },
        { name: 'get_lift_state', arguments: {} },
        { name: 'navigate_to_pose', arguments: {x: 1.2, y: -0.4, heading_deg: 90, map_name: 'fixture-map', timeout_s: 20, position_tolerance_m: 0.05, heading_tolerance_deg: 2, linear_speed_m_s: .5, angular_speed_rad_s: .8} },
        { name: 'lift_move', arguments: {action: 'height', height_mm: 220, speed_rpm: 350, timeout_s: 15} },
        { name: 'skill', arguments: {name: 'factory-wam-operation'} },
        { name: 'wam_operate', arguments: {prompt: 'use the left arm to pick up the tape pack from the box in the bottom center', max_chunks: 128} },
        { name: 'arms_zero', arguments: {timeout_s: 30, speed_percent: 35} },
        { name: 'move_for_duration', arguments: {direction: 'backward', speed: .3, duration_s: 2} },
        { name: 'record_arms_position', arguments: {name: '准备', comment: '右臂靠近工作台'} },
        { name: 'list_arms_positions', arguments: {} },
        { name: 'load_arms_position', arguments: {name: '准备', speed_percent: 100, follow_gripper: false} },
        { name: 'control_gripper', arguments: {side: 'right', action: 'open'} },
      ]
      calls[17] = { name: 'monitor_capabilities', arguments: {} }
      calls[18] = { name: 'monitor_manage', arguments: {action: 'start', goal: '识别模拟物料'} }
      calls[19] = { name: 'wam_start', arguments: {prompt: 'fixture', max_chunks: 2} }
      calls[20] = { name: 'monitor_wait', arguments: {cameras: 'head,left_wrist,right_wrist,third', include_arm_state: true, include_arm_render: true, operation_id: '0123456789abcdef0123'} }
      calls[21] = calls[22] = calls[20]
      calls[23] = { name: 'wam_finish', arguments: {operation_id: '0123456789abcdef0123'} }
      calls[24] = { name: 'observe_robot', arguments: {include_arm_state: true} }
      calls[25] = { name: 'wam_status', arguments: {operation_id: '0123456789abcdef0123'} }
      calls[26] = { name: 'observe_robot', arguments: {cameras: 'head,left_wrist,right_wrist,third', lookback_s: 2, include_arm_render: true} }
      calls[27] = { name: 'get_lift_state', arguments: {} }
      calls[28] = calls[29] = calls[27]
      calls[30] = { name: 'skill', arguments: {name: 'composite-skills'} }
      calls[31] = { name: 'run_composite_skill', arguments: {name: 'fixture_open'} }
      calls[32] = { name: 'query_materials', arguments: {queries: ['001']} }
      calls[33] = { name: 'query_locations', arguments: {location_codes: ['库位11']} }
      calls[34] = { name: 'run_composite_skill', arguments: {name: 'move_to_target', x: 2, y: -1, heading_deg: 75, height_mm: 250} }
      if (step === 33) assert.match(JSON.stringify(request.messages.filter(m => m.role === 'tool').at(-1)), /A01.*heading_deg.*height_mm/)
      if (step === 34) assert.match(JSON.stringify(request.messages.filter(m => m.role === 'tool').at(-1)), /库位11.*heading_deg.*height_mm/)
      calls[35] = { name: 'detect_drops', arguments: {live: true} }
      calls[36] = { name: 'run_composite_skill', arguments: {name: 'observe_collection_bin'} }
      calls[37] = { name: 'run_composite_skill', arguments: { name: 'visit_and_pick', items: [
        { label: '001', x: 2, y: -1, heading_deg: 75, height_mm: 250, goal: 'watch grip', prompt: 'fixture pick', max_chunks: 4 },
      ] } }
      calls[38] = { name: 'run_composite_skill', arguments: { name: 'visit_and_pick', review_id: 'fixture-id', choice: 'small' } }
      if (step === 38 || step === 39) {
        assert.deepEqual(requests.at(-1).arguments, calls[step - 1].arguments)
        const result = JSON.stringify(request.messages.filter(m => m.role === 'tool').at(-1))
        assert.match(result, step === 38 ? /awaiting_review.*fixture-id/ : /completed_items/)
      }
      if (step === 37) {
        const image = JSON.stringify(request.messages.filter(m => m.role === 'tool').at(-1))
        assert.match(image, /observe_collection_bin.*left_wrist.*after-pose/)
        assert.doesNotMatch(image, /"jpeg":/)
        assert.ok(JSON.stringify(request.messages).includes('data:image/jpeg;base64,' + cameraFrame(4)))
      }
      if (step === 36) {
        const review = JSON.stringify(request.messages.filter(m => m.role === 'tool').at(-1))
        assert.equal(requests.at(-1).arguments.live, true)
        assert.match(review, /event_id.*7.*third.*current.*head.*current.*right_wrist.*current/)
        assert.ok((JSON.stringify(request.messages).match(/data:image\/jpeg;base64,/g) ?? []).length >= 3)
      }
      if (step === 35) assert.match(JSON.stringify(request.messages.filter(m => m.role === 'tool').at(-1)), /move_to_target/)
      if (step === 32) assert.match(JSON.stringify(request.messages.filter(m => m.role === 'tool').at(-1)), /release_verified/)
      if (step === 31) {
        const skill = JSON.stringify(request.messages.filter(m => m.role === 'tool').at(-1))
        assert.match(skill, /parallel:.*height_mm: 150.*load_arms_position.*follow_gripper: false.*control_gripper.*arms_zero:.*open_grippers: false/s)
        assert.match(skill, /run_composite_skill.*并行执行.*steward-composite.*name: place_small_in_bin/s)
        assert.match(skill, /name: fixture_open/)
        assert.match(skill, /移动到目标位置.*name: move_to_target.*if_within_location_m: 1.*move_for_duration.*speed: 0\.2, duration_s: 1\.5.*manhattan_navigation.*height_mm: \$height_mm/s)
        assert.match(skill, /起终朝向差不超过 5°.*自动横移.*0\.3 m\/s.*遇阻停止/)
        assert.match(skill, /observe_collection_bin.*左臂观察采集框.*observe_robot.*left_wrist.*observe_nearby_floor.*左臂观察采集框附近地面/s)
        assert.match(skill, /place_left_small_in_bin.*左臂下放小物体姿态.*side: left.*left_small: place_left_small_in_bin/s)
        assert.match(skill, /右臂下放小物体姿态/)
        assert.match(skill, /右臂下放大物体姿态/)
      }
      if (step === 30) {
        assert.match(JSON.stringify(request.messages), /repeating the exact same tool call/)
        const feedback = JSON.stringify(request.messages.filter(m => m.role === 'tool').at(-1))
        assert.match(feedback, /219\.875/)
        assert.match(feedback, /homed_this_boot/)
        assert.match(feedback, /homed_at_unix_s/)
        assert.match(system, /本次主机开机后已成功归零/)
      }
      if (step === 27) {
        const raw = JSON.stringify(request.messages)
        assert.match(raw, /right_wrist.*third.*arm_skeleton/)
        assert.ok((raw.match(/data:image\/jpeg;base64,/g) ?? []).length >= 4)
      }
      if (step === 23 || step === 25) {
        const raw = JSON.stringify(request.messages)
        if (!raw.includes('data:image/jpeg;base64,')) throw new Error('Missing observation: ' + raw.slice(-650))
        assert.match(raw, /test-frame/)
        assert.match(raw, /history.*age_s.*3\.5.*history.*age_s.*2.*history.*age_s.*0\.5.*current.*test-frame/)
        assert.doesNotMatch(raw, /repeating the exact same tool call/)
        assert.match(raw, /image omitted to fit request image limits/)
        assert.equal(raw.split(cameraFrame(1)).length - 1, 0)
        assert.equal(raw.split(cameraFrame(2)).length - 1, 8)
        assert.equal(raw.split(cameraFrame(3)).length - 1, 8)
        assert.equal((raw.match(/data:image\/jpeg;base64,/g) ?? []).length, 16)
        assert.match(raw, /third.*arm_skeleton/)
        assert.match(raw, /tcp_spacing_mm/)
        assert.match(raw, /right_arm_retracted.*DECISION_REQUIRED.*forward_mm.*177.*elevation_deg.*38/)
        if (step === 25) assert.match(raw, /lift_mount_midpoint/)
      }
      const call = step === 15 ? {name: 'skill', arguments: {name: 'factory-wam-operation'}} : calls[step]
      if (step === 16) assert.match(JSON.stringify(request.messages.filter(m => m.role === 'tool')), /编辑后的模拟规程标记/)
      if (step > 2 && step < 15) assert.match(JSON.stringify(request.messages), /succeeded/)
      if (step === 12) {
        const feedback = request.messages.filter(m => m.role === 'tool').at(-1)
        assert.match(JSON.stringify(feedback), /gripper_opening_mm/)
        assert.match(JSON.stringify(feedback), /右臂靠近工作台/)
      }
      if (step === 14) assert.match(JSON.stringify(request.messages.filter(m => m.role === 'tool').at(-1)), /arrival_checked/)
      if (step === 13) assert.match(JSON.stringify(request.messages.filter(m => m.role === 'tool').at(-1)), /arrival_confirmed/)
      if (step === 10) assert.match(JSON.stringify(request.messages.filter(m => m.role === 'tool').at(-1)), /physical_stop_confirmed/)
      if (step === 3) {
        const feedback = request.messages.filter(m => m.role === 'tool').at(-1)
        assert.match(JSON.stringify(feedback), /pose_valid/)
        assert.match(JSON.stringify(feedback), /heading_deg/)
      }
      res.writeHead(200, { 'Content-Type': 'text/event-stream' })
      const delta = call ? { role: 'assistant', tool_calls: [{ index: 0, id: 'motion-' + step, type: 'function',
        function: { name: call.name, arguments: JSON.stringify(call.arguments) } }] }
        : { role: 'assistant', content: step === 14 ? '模拟设备导航与升降完成，未操作真机。' : step === 16 ? '当前任务上下文已清空。' : '新会话保留任务资料，未携带旧对话。' }
      for (const [part, finish] of [[delta, null], [{}, call ? 'tool_calls' : 'stop']]) {
        res.write('data: ' + JSON.stringify({ id: 'reply', object: 'chat.completion.chunk', model: 'fixture',
          choices: [{ index: 0, delta: part, finish_reason: finish }] }) + '\n\n')
      }
      res.end('data: [DONE]\n\n')
    } catch (error) { failure = error; res.writeHead(400); res.end('{}') }
  }).listen(0, '127.0.0.1')
  await once(gateway, 'listening')
  t.after(() => { gateway.closeAllConnections(); gateway.close() })
  const env = { ...process.env, DSH_HOME: home, STEWARD_FIXTURE_KEY: 'fixture' }
  await launchProfile(['--profile', 'ego-real', '--from-default-profile', 'headless', '--dump-default-config'], cwd, env)
  await launchProfile(['plugin', '--profile', 'ego-real', 'add', join(root, 'dsh/packages/dsh-bundle-ego-real')], cwd, env)
  const { stdout } = await promisify(execFile)(process.env.STEWARD_PYTHON || 'python3', [
    join(import.meta.dirname, 'fixtures/real-motion-chat.py'), home,
    'http://127.0.0.1:' + runtime.address().port, 'http://127.0.0.1:' + gateway.address().port,
  ], { env: { ...env, PYTHONPATH: join(root, 'src') }, timeout: 75000 }).catch(error => { throw failure || error })
  if (failure) throw failure
  assert.equal(modelRequests.length, 41)
  assert.deepEqual(requests.map(r => r.tool || r.path), ['/state', '/navigation-state', '/lift-state', 'navigate_to_pose', 'lift_move', 'wam_operate', 'arms_zero', 'move_for_duration', '/record-arms-position', '/list-arms-positions', 'load_arms_position', 'control_gripper', 'monitor_capabilities', 'monitor_manage', 'wam_start', 'monitor_wait', 'monitor_wait', 'monitor_wait', 'wam_finish', 'observe_robot', 'wam_status', 'observe_robot', '/lift-state', '/lift-state', '/lift-state', 'run_composite_skill', '/query-materials', '/query-locations', 'run_composite_skill', 'detect_drops', 'run_composite_skill', 'run_composite_skill', 'run_composite_skill'])
  const transcript = JSON.parse(stdout)
  let received = 0
  for (const [turn, count] of [[transcript.first, 15], [transcript.second, 2]]) {
    assert.equal(turn.inferences.length, count)
    for (const [i, attempt] of turn.inferences.entries()) {
      assert.equal(attempt.attempt, i + 1)
      assert.equal(attempt.status, 'completed')
      const at = modelRequestTimes[received++]
      assert.ok(Math.round(attempt.started_at * 1000) <= at && at <= Math.round(attempt.ended_at * 1000))
      assert.ok(attempt.ended_at >= attempt.started_at && attempt.end_ms >= attempt.start_ms)
      assert.ok(i === 0 || attempt.start_ms >= turn.inferences[i - 1].end_ms)
    }
  }
  assert.equal(transcript.first.agents.robot.sessionId, transcript.second.agents.robot.sessionId)
  assert.notEqual(transcript.second.agents.robot.sessionId, transcript.third.agents.robot.sessionId)
  const snapshot = { thinkingByTurn: [0, 15, 17, 40].map(i => modelRequests[i].reasoning_effort || 'off'),
    automaticLights: modelRequests[0].messages.filter(m => ['system', 'developer'].includes(m.role))
      .map(m => m.content).join('\n').match(/控制台自动管理空闲绿灯常亮[^。]+。/)?.[0],
    recordedInferences: [transcript.first.inferences.length, transcript.second.inferences.length],
    visualHistory: [21, 22, 23].map(i => {
      const history = JSON.stringify(modelRequests[i].messages)
      return { retained: (history.match(/data:image\/jpeg;base64,/g) ?? []).length,
        omitted: (history.match(/image omitted to fit request image limits/g) ?? []).length }
    }),
    sourceBinClearance: transcript.first.messages.find(e => e.tool === 'skill' && e.input.name === 'factory-wam-operation')
      .text.split('\n').filter(line => /收臂检查|结束取图|先看第三人称的源箱前沿|警惕下缘仍受托|看远端是否一起移动|持物后退一次/.test(line)),
    toolDefinitions: modelRequests[0].tools.map(t => t.function), requests,
    toolCalls: transcript.first.messages.filter(e => e.role === 'tool').map(e => ({ tool: e.tool, input: e.input, status: e.status })),
    gripperResult: JSON.parse(transcript.first.messages.find(e => e.tool === 'control_gripper').text),
    poseListResult: JSON.parse(transcript.first.messages.find(e => e.tool === 'list_arms_positions').text),
    timedMoveResult: JSON.parse(transcript.first.messages.find(e => e.tool === 'move_for_duration').text),
    iterations: transcript.third.messages.filter(e => e.tool === 'run_composite_skill' && e.input.name === 'visit_and_pick')
      .map(e => ({ input: e.input, result: JSON.parse(e.text) })),
    observationResult: JSON.parse(transcript.third.messages.find(e => e.tool === 'run_composite_skill'
      && e.input.name === 'observe_collection_bin').text),
    compositeSkill: transcript.third.messages.find(e => e.role === 'tool' && e.tool === 'skill').input,
    locationsResult: JSON.parse(transcript.third.messages.find(e => e.tool === 'query_locations').text),
    materialsResult: JSON.parse(transcript.third.messages.find(e => e.tool === 'query_materials').text),
    liftResult: JSON.parse(transcript.third.messages.find(e => e.tool === 'get_lift_state').text),
    navigationResult: JSON.parse(transcript.first.messages.find(e => e.tool === 'get_navigation_state').text),
    answers: transcript.second.messages.filter(e => e.role === 'assistant').map(e => e.text),
    newSessionMessages: transcript.third.messages.filter(e => e.role !== 'tool').map(e => ({role: e.role, text: e.text})),
    contextCleared: modelRequests[15].messages.filter(m => m.role === 'user' && typeof m.content === 'string'
      && m.content.includes('当前任务上下文')).at(-1).content }
  const path = join(import.meta.dirname, 'snapshots/ego-motion.json')
  if (process.env.STEWARD_RECORD_MOTION === '1') await writeFile(path, JSON.stringify(snapshot, null, 2) + '\n')
  else assert.deepEqual(snapshot, JSON.parse(await readFile(path, 'utf8')))
})
