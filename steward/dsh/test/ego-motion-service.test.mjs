// Service substitution and cancellation are verified without hardware or a model API.
import assert from 'node:assert/strict'
import { test } from 'node:test'
import { once } from 'node:events'
import { createServer } from 'node:http'
import { Context } from '@deepseek-ai/cordis'
import EgoRuntimeClient from '@steward/dsh-ego-runtime-client'
import * as motionTools from '../packages/dsh-tool-ego-real/lib/motion.js'
import * as motionProvider from '../packages/dsh-tool-ego-real/lib/motion-provider.js'

test('motion tools use a substitute Ego service and release their registrations', async () => {
  const ctx = new Context(), definitions = new Map(), calls = []
  const controller = new AbortController()
  const record = name => async (...args) => { calls.push({ name, args }); return { state: 'succeeded' } }
  ctx.provide('llm', {})
  ctx.provide('attachments', {})
  ctx.provide('ego', {
    summary: record('summary'), stop: record('stop'),
    alarmLight: { set: record('light') },
    motion: { runCompositeSkill: record('composite'), moveForDuration: record('timed-move'), navigateToPose: record('navigate'), readLiftState: record('lift-state'), moveLift: record('lift'), clearFault: record('clear') },
    materials: { query: record('materials'), queryLocations: record('locations') },
    navigation: { readState: record('navigation-state') },
    manipulation: { controlGripper: record('gripper'), operateWam: record('wam'), zeroArms: record('zero'), recordArmsPosition: record('pose'), listArmsPositions: record('list'), loadArmsPosition: record('restore') },
  })
  ctx.provide('tools', { register(tool) {
    definitions.set(tool.name, tool)
    return () => definitions.delete(tool.name)
  } })
  try {
    await ctx.plugin(motionTools)
    assert.deepEqual([...definitions.keys()].sort(), ['arms_zero', 'body_stop', 'clear_motion_fault', 'control_gripper', 'ego_state', 'get_lift_state', 'get_navigation_state', 'lift_move', 'list_arms_positions', 'load_arms_position', 'move_for_duration', 'navigate_to_pose', 'query_locations', 'query_materials', 'record_arms_position', 'run_composite_skill', 'set_alarm_light', 'wam_operate'])
    const composite = { name: 'place_large_in_bin' }
    const nav = { x: 1, y: 2, heading_deg: 90, map_name: 'fixture', timeout_s: 20,
      position_tolerance_m: .05, heading_tolerance_deg: 2, linear_speed_m_s: .5, angular_speed_rad_s: .8 }
    const timed = { direction: 'backward', speed: .3, duration_s: 2 }
    const lift = { action: 'home', speed_rpm: 250, timeout_s: 10 }
    const wam = { prompt: 'fixture task', max_chunks: 2 }
    const pose = { name: '准备', comment: '右臂靠近工作台' }
    const load = { name: '准备', speed_percent: 8, follow_gripper: false }
    const grip = { side: 'both', action: 'close' }
    const zero = { timeout_s: 30, speed_percent: 65 }
    const light = {mode: 'attention', reason: '请移除障碍物'}
    const clear = { fault_id: 'fixture-fault', operator_confirmed_stopped: true, reason: 'operator inspected' }
    for (const [name, args] of [['ego_state', {}], ['set_alarm_light', light], ['get_lift_state', {}], ['query_locations', {count_only: true}], ['query_materials', { queries: ['001', '样品'] }], ['get_navigation_state', { timeout_s: 5 }], ['navigate_to_pose', nav], ['lift_move', lift], ['move_for_duration', timed], ['clear_motion_fault', clear], ['wam_operate', wam], ['arms_zero', zero], ['control_gripper', grip], ['record_arms_position', pose], ['list_arms_positions', {}], ['load_arms_position', load], ['run_composite_skill', composite], ['body_stop', {}]]) {
      assert.deepEqual(await definitions.get(name).execute(args, { signal: controller.signal }), { state: 'succeeded' })
    }
    assert.deepEqual(calls, [
      { name: 'summary', args: [controller.signal] },
      { name: 'light', args: [light, controller.signal] },
      { name: 'lift-state', args: [controller.signal] },
      { name: 'locations', args: [{count_only: true}, controller.signal] },
      { name: 'materials', args: [{ queries: ['001', '样品'] }, controller.signal] },
      { name: 'navigation-state', args: [{ timeout_s: 5 }, controller.signal] },
      { name: 'navigate', args: [nav, controller.signal] },
      { name: 'lift', args: [lift, controller.signal] },
      { name: 'timed-move', args: [timed, controller.signal] },
      { name: 'clear', args: [clear, controller.signal] },
      { name: 'wam', args: [wam, controller.signal] },
      { name: 'zero', args: [zero, controller.signal] },
      { name: 'gripper', args: [grip, controller.signal] },
      { name: 'pose', args: [pose, controller.signal] },
      { name: 'list', args: [controller.signal] },
      { name: 'restore', args: [load, controller.signal] },
      { name: 'composite', args: [composite, controller.signal] },
      { name: 'stop', args: [controller.signal] },
    ])
  } finally { await ctx.fiber.dispose() }
  assert.equal(definitions.size, 0)
})

test('an Ego provider without motion cannot register motion tools', async () => {
  const ctx = new Context()
  try {
    await ctx.plugin(EgoRuntimeClient, { endpoint: 'http://127.0.0.1:1' })
    assert.equal(ctx.ego.motion, undefined)
    assert.throws(() => motionTools.apply(ctx), /parameterized motion support/)
  } finally { await ctx.fiber.dispose() }
})

test('missing navigation telemetry fails before any tools are registered', () => {
  let registered = false
  assert.throws(() => motionTools.apply({ ego: { motion: {} },
    effect() { registered = true }, tools: {} }), /navigation telemetry support/)
  assert.equal(registered, false)
})

test('motion provider forwards credentials privately and closes an aborted request', { timeout: 10000 }, async t => {
  const ctx = new Context(), requests = []
  let received, closed
  const accepted = new Promise(resolve => { received = resolve })
  const disconnected = new Promise(resolve => { closed = resolve })
  const server = createServer(async (req, res) => {
    let raw = ''
    for await (const part of req) raw += part
    requests.push({ path: req.url, body: JSON.parse(raw) })
    if (req.url === '/execute') {
      res.on('close', closed)
      received()
    } else {
      res.writeHead(200, { 'Content-Type': 'application/json' })
      res.end(JSON.stringify({ mode: 'fake' }))
    }
  }).listen(0, '127.0.0.1')
  await once(server, 'listening')
  t.after(async () => {
    await ctx.fiber.dispose()
    server.closeAllConnections()
    await new Promise(resolve => server.close(resolve))
  })
  await ctx.plugin(motionProvider, { endpoint: `http://127.0.0.1:${server.address().port}`,
    token: 'fixture-secret', timeoutMs: 5000, alarmLight: true })
  assert.deepEqual(await ctx.ego.summary(), { mode: 'fake' })
  assert.deepEqual(await ctx.ego.manipulation.listArmsPositions(), { mode: 'fake' })
  assert.deepEqual(await ctx.ego.stop(), { mode: 'fake' })
  const clear = { fault_id: 'fixture-fault', operator_confirmed_stopped: true, reason: 'operator inspected' }
  assert.deepEqual(await ctx.ego.motion.clearFault(clear), { mode: 'fake' })
  assert.deepEqual(await ctx.ego.alarmLight.set({mode: 'red_flash_buzzer'}), { mode: 'fake' })
  assert.deepEqual(await ctx.ego.motion.readLiftState(), { mode: 'fake' })
  assert.deepEqual(await ctx.ego.materials.queryLocations({}), { mode: 'fake' })
  assert.deepEqual(await ctx.ego.materials.query({ queries: ['001'] }), { mode: 'fake' })
  assert.deepEqual(await ctx.ego.navigation.readState({ timeout_s: 5 }), { mode: 'fake' })
  const controller = new AbortController(), args = { action: 'height', height_mm: 200, speed_rpm: 700, timeout_s: 4 }
  const pending = ctx.ego.motion.moveLift(args, controller.signal)
  const rejected = assert.rejects(pending)
  await accepted
  controller.abort()
  await rejected
  await disconnected
  assert.deepEqual(requests, [
    { path: '/state', body: { token: 'fixture-secret' } },
    { path: '/list-arms-positions', body: { arguments: {}, token: 'fixture-secret' } },
    { path: '/stop', body: { token: 'fixture-secret' } },
    { path: '/clear-fault', body: { arguments: clear, token: 'fixture-secret' } },
    { path: '/alarm-light', body: { arguments: {mode: 'red_flash_buzzer'}, token: 'fixture-secret' } },
    { path: '/lift-state', body: { arguments: {}, token: 'fixture-secret' } },
    { path: '/query-locations', body: { arguments: {}, token: 'fixture-secret' } },
    { path: '/query-materials', body: { arguments: { queries: ['001'] }, token: 'fixture-secret' } },
    { path: '/navigation-state', body: { arguments: { timeout_s: 5 }, token: 'fixture-secret' } },
    { path: '/execute', body: { tool: 'lift_move', arguments: args, token: 'fixture-secret' } },
  ])
})

test('motion provider rejects invalid connection configuration before publishing ego', async () => {
  for (const config of [
    { endpoint: 'http://127.0.0.1:1', token: '', timeoutMs: 5000 },
    { endpoint: 'http://127.0.0.1:1', token: 'fixture', timeoutMs: 0 },
    { endpoint: 'invalid-address', token: 'fixture', timeoutMs: 5000 },
  ]) {
    const ctx = new Context()
    try {
      assert.throws(() => motionProvider.apply(ctx, config), /private token and timeoutMs|not an absolute URL/)
      assert.equal(ctx.ego, undefined)
    } finally { await ctx.fiber.dispose() }
  }
})

test('missing manipulation fails before any tools are registered', () => {
  let registered = false
  assert.throws(() => motionTools.apply({ ego: { motion: {}, navigation: {} },
    effect() { registered = true }, tools: {} }), /manipulation support/)
  assert.equal(registered, false)
})

test('a provider missing pose capture cannot register a partial console tool set', () => {
  assert.throws(() => motionTools.apply({ ego: { motion: {}, navigation: {}, manipulation: {} },
    effect() { assert.fail('registered a tool') } }), /arm position recording support/)
})

test('a provider without pose loading cannot register a partial console tool set', () => {
  assert.throws(() => motionTools.apply({ ego: { motion: {}, navigation: {}, manipulation: { recordArmsPosition() {} } },
    effect() { assert.fail('registered a tool') } }), /arm position loading support/)
})

test('a provider without pose listing cannot register a partial console tool set', () => {
  const manipulation = { recordArmsPosition() {}, loadArmsPosition() {} }
  assert.throws(() => motionTools.apply({ ego: { motion: {}, navigation: {}, manipulation },
    effect() { assert.fail('registered a tool') } }), /arm position listing support/)
})

test('a provider without gripper control cannot register a partial console tool set', () => {
  const manipulation = { recordArmsPosition() {}, loadArmsPosition() {}, listArmsPositions() {} }
  assert.throws(() => motionTools.apply({ ego: { motion: {}, navigation: {}, manipulation },
    effect() { assert.fail('registered a tool') } }), /gripper control support/)
})

test('missing lift telemetry fails before any tools are registered', () => {
  const manipulation = { recordArmsPosition() {}, loadArmsPosition() {}, listArmsPositions() {}, controlGripper() {} }
  assert.throws(() => motionTools.apply({ ego: { motion: {}, navigation: {}, manipulation },
    effect() { assert.fail('registered a tool') } }), /lift telemetry support/)
})

test('missing composite capability fails before registration', () => {
  const manipulation = { recordArmsPosition() {}, loadArmsPosition() {}, listArmsPositions() {}, controlGripper() {} }
  assert.throws(() => motionTools.apply({ ego: { motion: { readLiftState() {} }, navigation: {}, manipulation },
    effect() { assert.fail('registered a tool') } }), /composite motion support/)
})

test('missing warehouse query capability fails before registration', () => {
  const manipulation = { recordArmsPosition() {}, loadArmsPosition() {}, listArmsPositions() {}, controlGripper() {} }
  const motion = { readLiftState() {}, runCompositeSkill() {} }
  assert.throws(() => motionTools.apply({ ego: { motion, navigation: {}, manipulation },
    effect() { assert.fail('registered a tool') } }), /material query support/)
  assert.throws(() => motionTools.apply({ ego: { motion, navigation: {}, manipulation, materials: {query() {}} },
    effect() { assert.fail('registered a tool') } }), /location query support/)
})
