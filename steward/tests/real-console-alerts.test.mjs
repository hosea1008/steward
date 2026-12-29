/** Replay operator cancellation and stale motion state without a robot or model. */
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import vm from 'node:vm';

const app = readFileSync(new URL('../src/steward/ego/real/console/static/app.js', import.meta.url), 'utf8');
const section = (start, end) => app.slice(app.indexOf(start), app.indexOf(end, app.indexOf(start)));

test('a stop belongs to the interrupted turn even if the system message arrives first', () => {
  const messages = [
    {id: 1, role: 'user'},
    {id: 2, role: 'tool', tool: 'run_composite_skill', status: 'running'},
    {id: 3, role: 'system'},
  ];
  const report = {id: 'stop-3', role: 'system', interruptedTool: 'run_composite_skill'};
  const stopReports = new Map([[3, report]]);
  const render = vm.runInNewContext(section('function withStopReports(', '/** Reconcile') + 'withStopReports', {stopReports});
  const rows = render([...messages, {id: 4, role: 'user'}]);
  assert.deepEqual(Array.from(rows, m => m.id), [1, 2, 3, 'stop-3', 4]);
  assert.equal(rows[1].status, 'interrupted');
  assert.equal(messages[1].status, 'running');
  assert.equal(render([{id: 5, role: 'system'}]).length, 1);
  assert.equal(stopReports.size, 0);
});

test('a historical failure never pins an alert above the composer, but live restrictions still appear', () => {
  const node = {dataset: {}, childNodes: [], replaceChildren() { this.childNodes = []; }, append(text) { this.childNodes.push(text); }};
  const render = vm.runInNewContext(section('function renderChatHint(', 'function unconfirmed(') + 'renderChatHint', {
    $: () => node, stopping: false, el: (_tag, _class, text) => text, t: key => key,
  });
  const motion = {motion_enabled: true, last_result: {state: 'failed', physical_result: 'unknown'}};
  render({motion});
  assert.equal(node.hidden, true);
  render({motion: {...motion, motion_enabled: false}});
  assert.deepEqual(node.childNodes, ['actuationDisabled']);
});

test('the operator sees the active item during WAM and the total after the final branch', () => {
  const summary = vm.runInNewContext(section('function resultSummary(', '\n}') + '\n}\nresultSummary', {t: key => key});
  const base = {name: 'pick', total_items: 3};
  assert.equal(summary({...base, state: 'awaiting_review', item: 2, label: 'B'}), 'pick · 2/3 · B · compositeReview');
  assert.equal(summary({...base, state: 'succeeded', completed_items: 3}), 'pick · 3/3 · succeeded');
});
