// Tests of the pure part of the Versions page: which step a switch is at, what a poll answer
// means, when the page polls, reloads or redraws, why a button is off, and that every sentence the
// page can ask for exists in both languages.
//
//   node tests/admin_versions_test.mjs
//
// versions-model.js has no DOM, no network and no strings, so plain Node runs it.

import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';

import { STRINGS } from '../automotive/static/admin/js/strings.js';
import {
  BUSY_WINDOW_MS,
  CHANNELS,
  CODES,
  DONE_SHOWN_MS,
  HIDDEN_RUNNING_MS,
  IDLE_MS,
  PENDING_MS,
  PROBLEM_SHOWN_MS,
  RUNNING_BACKOFF_MAX_MS,
  RUNNING_MS,
  STEPS,
  ciOf,
  classify,
  codeKey,
  effectiveStatus,
  isRunning,
  nextDelay,
  pageBlock,
  rowActions,
  settle,
  shortSha,
  shouldReload,
  statusShown,
  stepper,
  switchProblem,
  viewSignature,
  warningsFor,
  whoOf,
} from '../automotive/static/admin/js/versions-model.js';

const tests = [];
const test = (name, body) => tests.push([name, body]);

const NOW = Date.UTC(2026, 11, 2, 12, 0, 0);
const iso = (ms) => new Date(ms).toISOString();
const ago = (ms) => iso(NOW - ms);
const A = 'a'.repeat(40);
const B = 'b'.repeat(40);
const status = (state, extra = {}) => ({
  id: 'f'.repeat(32), state, channel: 'testers', from: A, to: B, requested_by: 'boss',
  requested_at: ago(60000), updated_at: ago(1000), finished_at: null, code: null, detail: '', ...extra,
});
const states = (result) => result.steps.map((step) => step.state);

test('a running switch has one current step and the steps before it done', () => {
  assert.deepEqual(STEPS, ['checking', 'building', 'preflight', 'switching', 'verifying']);
  assert.deepEqual(states(stepper(status('queued'))), ['current', 'todo', 'todo', 'todo', 'todo']);
  assert.deepEqual(states(stepper(status('checking'))), ['current', 'todo', 'todo', 'todo', 'todo']);
  assert.deepEqual(states(stepper(status('preflight'))), ['done', 'done', 'current', 'todo', 'todo']);
  assert.deepEqual(states(stepper(status('verifying'))), ['done', 'done', 'done', 'done', 'current']);
  assert.equal(stepper(status('building')).end, null);
});

test('done marks every step done', () => {
  const result = stepper(status('done'));
  assert.deepEqual(states(result), Array(5).fill('done'));
  assert.equal(result.end, 'done');
});

test('a failure marks the step its code belongs to', () => {
  const build = stepper(status('failed', { code: 'BUILD_FAILED' }));
  assert.deepEqual(states(build), ['done', 'failed', 'todo', 'todo', 'todo']);
  assert.equal(build.end, 'failed');
  assert.deepEqual(states(stepper(status('failed', { code: 'PREFLIGHT_FAILED' }))),
    ['done', 'done', 'failed', 'todo', 'todo']);
  assert.deepEqual(states(stepper(status('failed', { code: 'CI_FAILED' }))),
    ['failed', 'todo', 'todo', 'todo', 'todo']);
  assert.deepEqual(states(stepper(status('failed', { code: 'BUSY' }))),
    ['failed', 'todo', 'todo', 'todo', 'todo']);
});

test('a failure without a known step marks none, a rollback marks the last one', () => {
  assert.deepEqual(states(stepper(status('failed', { code: 'INTERRUPTED' }))), Array(5).fill('todo'));
  assert.deepEqual(states(stepper(status('failed', { code: null }))), Array(5).fill('todo'));
  const back = stepper(status('rolled_back', { code: 'HEALTH_FAILED' }));
  assert.deepEqual(states(back), ['done', 'done', 'done', 'done', 'failed']);
  assert.equal(back.end, 'rolled_back');
  assert.deepEqual(states(stepper(status('failed_rollback', { code: null }))),
    ['done', 'done', 'done', 'done', 'failed']);
  assert.equal(stepper(status('failed_rollback')).end, 'failed_rollback');
});

test('a running state is only running while the helper keeps writing', () => {
  assert.equal(isRunning(status('building'), NOW), true);
  assert.equal(isRunning(status('building', { updated_at: ago(BUSY_WINDOW_MS) }), NOW), true);
  assert.equal(isRunning(status('building', { updated_at: ago(BUSY_WINDOW_MS + 1000) }), NOW), false);
  assert.equal(isRunning(status('building', { updated_at: null }), NOW), false);
  assert.equal(isRunning(status('done'), NOW), false);
  assert.equal(isRunning(null, NOW), false);
});

test('the request this page sent stands in until the helper reports it', () => {
  const pending = { id: 'c'.repeat(32), channel: 'everyone', sha: B, from: A, requested_by: 'boss',
    requested_at: iso(NOW), at: NOW };
  // The status still holds the previous run, a finished one or nothing at all.
  for (const old of [status('done'), null]) {
    const shown = effectiveStatus(old, pending, NOW + 3000);
    assert.equal(shown.state, 'queued');
    assert.equal(shown.id, pending.id);
    assert.equal(shown.channel, 'everyone');
    assert.equal(shown.to, B);
    assert.equal(isRunning(shown, NOW + 3000), true);
    assert.equal(settle(pending, old, NOW + 3000), pending);
  }
  // The helper named the request: its own status takes over and the stand-in goes.
  const real = status('checking', { id: pending.id });
  assert.equal(settle(pending, real, NOW + 3000), null);
  assert.equal(effectiveStatus(real, pending, NOW + 3000), real);
  // Nobody picked it up: the page stops pretending after a while.
  assert.equal(settle(pending, status('done'), NOW + PENDING_MS), null);
  assert.equal(effectiveStatus(status('done'), pending, NOW + PENDING_MS).state, 'done');
  assert.equal(effectiveStatus(status('done'), null, NOW).state, 'done');
});

test('an old result is not shown for ever', () => {
  assert.equal(statusShown(status('building'), NOW), true);
  assert.equal(statusShown(status('building', { updated_at: ago(BUSY_WINDOW_MS + 1000) }), NOW), false);
  assert.equal(statusShown(status('done', { finished_at: ago(60000) }), NOW), true);
  assert.equal(statusShown(status('done', { finished_at: ago(DONE_SHOWN_MS + 1000) }), NOW), false);
  assert.equal(statusShown(status('rolled_back', { finished_at: ago(DONE_SHOWN_MS + 1000) }), NOW), true);
  assert.equal(statusShown(status('failed', { finished_at: ago(PROBLEM_SHOWN_MS + 1000) }), NOW), false);
  assert.equal(statusShown(null, NOW), false);
});

test('the page reloads for a new release or a switch it watched, never for the steady state', () => {
  const site = { release: 'new', channel: 'everyone' };
  assert.equal(shouldReload({ loadedRelease: 'old', site, status: null, watchedId: '' }), true);
  assert.equal(shouldReload({ loadedRelease: 'new', site, status: null, watchedId: '' }), false);
  // A done status that was already there when the page opened: the steady state.
  const done = status('done', { channel: 'everyone' });
  assert.equal(shouldReload({ loadedRelease: 'new', site, status: done, watchedId: '' }), false);
  // One this page saw run, on the channel that serves the site.
  assert.equal(shouldReload({ loadedRelease: 'new', site, status: done, watchedId: done.id }), true);
  // On the other channel the site does not restart.
  const testers = status('done', { channel: 'testers' });
  assert.equal(shouldReload({ loadedRelease: 'new', site, status: testers, watchedId: testers.id }), false);
  // Still running, or another switch than the one watched.
  const going = status('building', { channel: 'everyone' });
  assert.equal(shouldReload({ loadedRelease: 'new', site, status: going, watchedId: going.id }), false);
  assert.equal(shouldReload({ loadedRelease: 'new', site, status: done, watchedId: 'other' }), false);
  assert.equal(shouldReload({ loadedRelease: null, site, status: null, watchedId: '' }), false);
});

test('a page opened after the restart does not reload again at done', () => {
  // The site restarts before the helper finishes verifying: the old page reloaded for the new
  // release, and the new page watches the rest. It already runs the target release.
  const site = { release: B, channel: 'everyone' };
  const done = status('done', { channel: 'everyone', to: B });
  assert.equal(shouldReload({ loadedRelease: B, site, status: done, watchedId: done.id }), false);
  // Where the site cannot name its release (a laptop), done is the only sign.
  const unnamed = { release: '', channel: 'everyone' };
  assert.equal(shouldReload({ loadedRelease: '', site: unnamed, status: done, watchedId: done.id }), true);
});

test('polling is slow when idle and quick while a switch runs, with a short backoff', () => {
  assert.equal(nextDelay(), IDLE_MS);
  assert.equal(nextDelay({ failures: 3 }), IDLE_MS);
  assert.equal(nextDelay({ running: true }), RUNNING_MS);
  assert.equal(nextDelay({ running: true, visible: false }), HIDDEN_RUNNING_MS);
  const delays = [1, 2, 3, 4, 5, 9].map((failures) => nextDelay({ running: true, failures }));
  assert.deepEqual(delays, [2000, 4000, 8000, RUNNING_BACKOFF_MAX_MS, RUNNING_BACKOFF_MAX_MS,
    RUNNING_BACKOFF_MAX_MS]);
});

test('a failed poll is a restart only while a switch runs and only for a down server', () => {
  const error = (status, code = '') => ({ status, code });
  assert.equal(classify(error(401, 'SESSION_ENDED'), false), 'signed_out');
  assert.equal(classify(error(403, 'ADMIN_ONLY'), true), 'admin_only');
  assert.equal(classify(error(503, 'VERSIONS_NOT_CONFIGURED'), true), 'not_configured');
  // 503s that are answers are not "restarting", even during a switch.
  assert.equal(classify(error(503, 'VERSIONS_STALE'), true), 'failed');
  assert.equal(classify(error(0, 'NETWORK'), true), 'restarting');
  assert.equal(classify(error(502), true), 'restarting');
  assert.equal(classify(error(500), true), 'restarting');
  assert.equal(classify(error(503), true), 'restarting');
  assert.equal(classify(error(0, 'NETWORK'), false), 'failed');
  assert.equal(classify(error(502), false), 'failed');
  assert.equal(classify(error(429, 'RATE_LIMITED'), true), 'failed');
});

test('the page redraws for changes it shows, not for the clock', () => {
  const data = {
    site: { release: 'x', channel: 'everyone' }, generated_at: ago(1000), stale: false,
    mirror: { ok: true, fetched_at: ago(2000) }, channels: {}, commits: [{ sha: A }],
    status: status('done'), history: [],
  };
  const same = viewSignature(data);
  assert.equal(viewSignature({ ...data, generated_at: ago(500), mirror: { ok: true, fetched_at: ago(900) },
    status: { ...data.status, updated_at: ago(10) } }), same);
  assert.notEqual(viewSignature({ ...data, commits: [{ sha: B }] }), same);
  assert.notEqual(viewSignature({ ...data, stale: true }), same);
  assert.notEqual(viewSignature({ ...data, status: status('failed') }), same);
  // A broken mirror shows when it last worked, so that time counts.
  const down = { ...data, mirror: { ok: false, fetched_at: ago(2000) } };
  assert.notEqual(viewSignature(down), viewSignature({ ...down, mirror: { ok: false, fetched_at: ago(9) } }));
  assert.equal(viewSignature(null), '');
});

const channels = (testersInstalled = true) => ({
  everyone: { installed: true, sha: A, since: null, workers: { running: true } },
  testers: { installed: testersInstalled, sha: A, since: null, workers: { running: false } },
});
const commit = (can = {}, extra = {}) => ({
  sha: B, short: shortSha(B), can: { everyone: null, testers: null, ...can }, ran_on: [], ...extra,
});

test('a row has a button per installed channel, and a reason per refusal', () => {
  assert.deepEqual(rowActions(commit(), channels()), {
    buttons: [{ channel: 'everyone', reason: null }, { channel: 'testers', reason: null }], why: [],
  });
  const refused = rowActions(commit({ everyone: 'CI_FAILED' }), channels());
  assert.deepEqual(refused.buttons.map((b) => b.reason), ['CI_FAILED', null]);
  assert.deepEqual(refused.why, [{ code: 'CI_FAILED', channels: ['everyone'] }]);
});

test('channels with the same reason share one line', () => {
  const both = rowActions(commit({ everyone: 'NEEDS_MIGRATION', testers: 'NEEDS_MIGRATION' }), channels());
  assert.deepEqual(both.why, [{ code: 'NEEDS_MIGRATION', channels: ['everyone', 'testers'] }]);
  const two = rowActions(commit({ everyone: 'CI_FAILED', testers: 'COOLDOWN' }), channels());
  assert.equal(two.why.length, 2);
});

test('a channel that is not installed has no button and no reason', () => {
  const result = rowActions(commit({ testers: 'NOT_INSTALLED' }), channels(false));
  assert.deepEqual(result.buttons, [{ channel: 'everyone', reason: null }]);
  assert.deepEqual(result.why, []);
});

test('the commit a channel runs cannot be switched to again, even if the catalog forgot', () => {
  const running = { sha: A, short: shortSha(A), can: { everyone: null, testers: null }, ran_on: [] };
  const result = rowActions(running, channels());
  assert.deepEqual(result.buttons.map((b) => b.reason), ['ALREADY_RUNNING', 'ALREADY_RUNNING']);
  assert.deepEqual(result.why, [{ code: 'ALREADY_RUNNING', channels: ['everyone', 'testers'] }]);
});

test('a page-wide block turns every button off and is not repeated under each row', () => {
  assert.equal(pageBlock({ running: true, stale: true }), 'SWITCH_BUSY');
  assert.equal(pageBlock({ running: false, stale: true }), 'VERSIONS_STALE');
  assert.equal(pageBlock({ running: false, stale: false }), null);
  const result = rowActions(commit({ everyone: 'CI_FAILED' }), channels(), 'SWITCH_BUSY');
  assert.deepEqual(result.buttons.map((b) => b.reason), ['SWITCH_BUSY', 'SWITCH_BUSY']);
  assert.deepEqual(result.why, []);
});

test('the confirmation warns about a commit that never ran for the testers', () => {
  assert.equal(warningsFor(commit(), 'everyone').caution, 'never_testers');
  assert.equal(warningsFor(commit({}, { ran_on: ['testers'] }), 'everyone').caution, null);
  assert.equal(warningsFor(commit(), 'testers').caution, null);
  assert.deepEqual(warningsFor(commit(), 'everyone').notes, ['site', 'bot', 'back', 'db']);
  assert.deepEqual(warningsFor(commit(), 'testers').notes, ['testers_bot', 'back', 'db']);
});

test('CI results map to a glyph and a tone, an odd value reads as unknown', () => {
  assert.equal(ciOf('success').glyph, 'good');
  assert.equal(ciOf('failure').glyph, 'critical');
  assert.equal(ciOf('pending').glyph, 'pending');
  assert.equal(ciOf('none').key, 'none');
  assert.equal(ciOf('something else').key, 'unknown');
  assert.equal(ciOf(undefined).key, 'unknown');
});

test('a refused switch says where and what', () => {
  const problem = (status, code, fields) => switchProblem({ status, code, fields });
  assert.deepEqual(problem(401, 'INVALID_CREDENTIALS'),
    { where: 'password', key: 'versions.wrong_password', refresh: false });
  assert.equal(problem(429, 'TOO_MANY_ATTEMPTS').key, 'account.throttled');
  assert.deepEqual(problem(422, 'NOT_ELIGIBLE', { reason: 'CI_FAILED' }),
    { where: 'form', key: 'versions.code.CI_FAILED', refresh: true });
  assert.equal(problem(422, 'NOT_ELIGIBLE', { reason: 'NOT_A_CODE' }).key, 'versions.code.UNKNOWN');
  assert.equal(problem(409, 'SWITCH_BUSY').key, 'versions.code.SWITCH_BUSY');
  assert.equal(problem(503, 'VERSIONS_STALE').key, 'versions.code.VERSIONS_STALE');
  assert.equal(problem(404, 'NOT_FOUND').key, 'versions.gone');
  assert.equal(problem(503, 'VERSIONS_NOT_CONFIGURED').refresh, false);
  assert.equal(problem(500, ''), null);
  assert.equal(switchProblem(null), null);
});

test('who switched: a person at the panel or an SSH deploy', () => {
  assert.deepEqual(whoOf('panel:boss'), { panel: true, name: 'boss' });
  assert.deepEqual(whoOf('ssh'), { panel: false, name: '' });
  assert.deepEqual(whoOf(''), { panel: false, name: '' });
  assert.equal(shortSha(A), 'aaaaaaa');
  assert.equal(shortSha(''), '');
});

// -- the sentences -------------------------------------------------------------------------

const KA = STRINGS.ka;
const EN = STRINGS.en;
const mine = (key) => key.startsWith('versions.') || key === 'nav.versions'
  || key.startsWith('audit.action.release.') || ['audit.detail.channel', 'audit.detail.from',
    'audit.detail.to'].includes(key);

test('every code the helper and the site share has a sentence in both languages', () => {
  assert.ok(CODES.includes('BUSY'));
  for (const code of CODES) {
    assert.ok(KA[codeKey(code)] && EN[codeKey(code)], code);
    assert.notEqual(codeKey(code), 'versions.code.UNKNOWN');
  }
  for (const code of ['SWITCH_BUSY', 'VERSIONS_STALE', 'UNKNOWN']) {
    assert.ok(KA[`versions.code.${code}`] && EN[`versions.code.${code}`], code);
  }
  assert.equal(codeKey('SOMETHING_NEW'), 'versions.code.UNKNOWN');
  assert.equal(codeKey(null), 'versions.code.UNKNOWN');
});

test('the Versions strings are the same keys, in the same order, with the same placeholders', () => {
  const ka = Object.keys(KA).filter(mine);
  const en = Object.keys(EN).filter(mine);
  assert.ok(ka.length > 60);
  assert.deepEqual(ka, en);
  const slots = (text) => (text.match(/\{\w+\}/g) || []).sort().join();
  for (const key of ka) {
    assert.equal(slots(KA[key]), slots(EN[key]), key);
    assert.ok(KA[key].trim() && EN[key].trim(), key);
    // No long dashes in visible text.
    assert.ok(!/[\u2013\u2014]/.test(KA[key] + EN[key]), key);
  }
});

test('every sentence the page asks for exists', () => {
  const read = (name) => readFileSync(new URL(`../automotive/static/admin/js/${name}`, import.meta.url), 'utf8');
  const literal = /'((?:versions|nav\.versions)[\w.]*)'/g;
  const used = new Set();
  for (const name of ['views/versions.js', 'versions-model.js', 'api.js', 'views/more.js']) {
    for (const match of read(name).matchAll(literal)) {
      used.add(match[1]);
    }
  }
  // Keys the page builds from a state or a channel.
  for (const channel of CHANNELS) {
    for (const prefix of ['channel', 'to', 'now', 'ran']) used.add(`versions.${prefix}.${channel}`);
    used.add(`versions.dialog.title_${channel}`);
  }
  for (const step of STEPS) used.add(`versions.step.${step}`);
  for (const state of ['done', 'current', 'todo', 'failed']) used.add(`versions.step.${state}`);
  for (const end of ['done', 'failed', 'rolled_back', 'failed_rollback']) {
    used.add(`versions.end.${end}`);
    if (end !== 'done') used.add(`versions.state.${end}`);
  }
  used.add('versions.state.done');
  for (const ci of ['success', 'failure', 'pending', 'none', 'unknown']) used.add(`versions.ci.${ci}`);
  for (const key of [...warningsFor(commit(), 'everyone').notes, ...warningsFor(commit(), 'testers').notes]) {
    used.add(`versions.will.${key}`);
  }
  used.add('versions.warn.never_testers');
  assert.ok(used.size > 40);
  for (const key of used) {
    assert.ok(KA[key], `ka: ${key}`);
    assert.ok(EN[key], `en: ${key}`);
  }
});

test('the audit log can name the switch request', () => {
  assert.ok(KA['audit.action.release.switch_requested'] && EN['audit.action.release.switch_requested']);
  for (const key of ['channel', 'from', 'to']) {
    assert.ok(KA[`audit.detail.${key}`] && EN[`audit.detail.${key}`], key);
  }
});

let failed = 0;
for (const [name, body] of tests) {
  try {
    body();
    console.log(`ok   ${name}`);
  } catch (error) {
    failed += 1;
    console.log(`FAIL ${name}\n${error.stack}`);
  }
}
console.log(`${tests.length - failed} of ${tests.length} passed`);
process.exit(failed ? 1 : 0);
