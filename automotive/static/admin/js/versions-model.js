// Versions page: the pure part. No DOM, no network, no strings, so plain Node can test it
// (tests/admin_versions_test.mjs). The page (views/versions.js) builds on these: which step a
// switch is at, what a poll answer means, how long to wait before the next poll, when this
// page has to load itself again, and why a button is off.

export const CHANNELS = ['everyone', 'testers'];
export const RUNNING = ['queued', 'checking', 'building', 'preflight', 'switching', 'verifying'];
export const PROBLEMS = ['failed', 'rolled_back', 'failed_rollback'];
// Five steps on screen; "queued" is the first one, not yet started.
export const STEPS = ['checking', 'building', 'preflight', 'switching', 'verifying'];
// The refusal and failure codes the helper and the site share.
export const CODES = ['NOT_ON_MAIN', 'CI_FAILED', 'CI_PENDING', 'CI_UNKNOWN', 'NO_VERSIONS_FEATURE',
  'NO_TESTERS_FEATURE', 'NEEDS_MIGRATION', 'PROTOCOL_MISMATCH', 'ALREADY_RUNNING', 'NOT_INSTALLED',
  'COOLDOWN', 'BAD_REQUEST', 'MIRROR_UNAVAILABLE', 'BUILD_FAILED', 'PREFLIGHT_FAILED',
  'HEALTH_FAILED', 'INTERRUPTED', 'BUSY'];
// Reasons only this page knows: they come from the answer's own state, not from the catalog.
export const PAGE_CODES = ['SWITCH_BUSY', 'VERSIONS_STALE'];

export const IDLE_MS = 30000;
export const RUNNING_MS = 2000; // while a switch runs
export const HIDDEN_RUNNING_MS = 10000; // ... in a tab nobody looks at
export const RUNNING_BACKOFF_MAX_MS = 10000; // the site restarting: retry soon, not after 30 s
export const POLL_TIMEOUT_MS = 10000; // a poll that hangs this long counts as a failure
export const BUSY_WINDOW_MS = 30 * 60 * 1000; // the server's own bound for "a switch is running"
export const PENDING_MS = 120000; // how long to wait for the helper to pick up a request
export const DONE_SHOWN_MS = 15 * 60 * 1000;
export const PROBLEM_SHOWN_MS = 24 * 60 * 60 * 1000;
export const PAGE = 15; // commits shown before "show more"

const stamp = (value) => Date.parse(value || '') || 0;

export const shortSha = (value) => String(value || '').slice(0, 7);

// -- a switch ----------------------------------------------------------------------------

/** A running state whose last write is older than the server's bound is a dead helper, not a
 * switch in progress: the page must not poll fast or stay quiet about the connection for it. */
export function isRunning(status, now = Date.now()) {
  return Boolean(status && RUNNING.includes(status.state)
    && now - stamp(status.updated_at) <= BUSY_WINDOW_MS);
}

/**
 * The request this page sent ({id, channel, sha, from, requested_by, requested_at, at}) is
 * kept until the helper's status names its id: the answer has no "request queued" field, so
 * until then it still holds the previous run. Null once the status shows it, or after
 * PENDING_MS without the helper picking it up.
 */
export function settle(pending, status, now = Date.now()) {
  if (!pending || (status && status.id === pending.id) || now - pending.at >= PENDING_MS) {
    return null;
  }
  return pending;
}

/** The status the page shows: the helper's, or a queued one made from the pending request. */
export function effectiveStatus(status, pending, now = Date.now()) {
  if (!settle(pending, status, now)) {
    return status || null;
  }
  return {
    id: pending.id, state: 'queued', channel: pending.channel, from: pending.from,
    to: pending.sha, requested_by: pending.requested_by, requested_at: pending.requested_at,
    updated_at: new Date(pending.at).toISOString(), finished_at: null, code: '', detail: '',
  };
}

/** Whether a status belongs on a channel card: a run in progress, a fresh success, or a
 * problem somebody still has to read. Older ones live in the history list. */
export function statusShown(status, now = Date.now()) {
  if (!status) {
    return false;
  }
  if (RUNNING.includes(status.state)) {
    return isRunning(status, now);
  }
  const age = now - stamp(status.finished_at || status.updated_at);
  if (status.state === 'done') {
    return age <= DONE_SHOWN_MS;
  }
  return PROBLEMS.includes(status.state) && age <= PROBLEM_SHOWN_MS;
}

// The step a failure code belongs to. A code that is not here leaves no step marked, except
// after the swap (rolled back), where the last step is the one that failed.
const CODE_STEP = {
  NOT_ON_MAIN: 0, CI_FAILED: 0, CI_PENDING: 0, CI_UNKNOWN: 0, NO_VERSIONS_FEATURE: 0,
  NO_TESTERS_FEATURE: 0, NEEDS_MIGRATION: 0, PROTOCOL_MISMATCH: 0, ALREADY_RUNNING: 0,
  NOT_INSTALLED: 0, COOLDOWN: 0, BAD_REQUEST: 0, MIRROR_UNAVAILABLE: 0, BUSY: 0,
  BUILD_FAILED: 1, PREFLIGHT_FAILED: 2, HEALTH_FAILED: 4,
};

/**
 * {steps: [{key, state: done|current|todo|failed}], end: null|done|failed|rolled_back|
 * failed_rollback} for a status. While it runs `end` is null and one step is current.
 */
export function stepper(status) {
  const state = status ? status.state : '';
  let marks;
  if (state === 'done') {
    marks = STEPS.map(() => 'done');
  } else if (PROBLEMS.includes(state)) {
    const late = state !== 'failed';
    const known = Object.hasOwn(CODE_STEP, status.code) ? CODE_STEP[status.code] : null;
    const bad = known === null ? (late ? STEPS.length - 1 : -1) : known;
    marks = STEPS.map((_, index) => (index < bad ? 'done' : index === bad ? 'failed' : 'todo'));
  } else {
    const at = state === 'queued' ? 0 : Math.max(0, STEPS.indexOf(state));
    marks = STEPS.map((_, index) => (index < at ? 'done' : index === at ? 'current' : 'todo'));
  }
  return {
    steps: STEPS.map((key, index) => ({ key, state: marks[index] })),
    end: state === 'done' || PROBLEMS.includes(state) ? state : null,
  };
}

/**
 * Reload this page: the site restarted into another release (new scripts to load), or a
 * switch this page watched reached done on the channel that serves the site while the site's
 * release does not say it has restarted. A status that was already done when the page opened is
 * the steady state and never reloads it.
 */
export function shouldReload({ loadedRelease, site, status, watchedId }) {
  if (loadedRelease && site && site.release && site.release !== loadedRelease) {
    return true;
  }
  // A site that already runs the release the switch put on its channel has loaded its new
  // scripts: a page opened after the restart must not reload once more at done.
  return Boolean(status && watchedId && status.id === watchedId && status.state === 'done'
    && site && status.channel === site.channel && status.to !== site.release);
}

// -- polling -----------------------------------------------------------------------------

/** Milliseconds until the next poll. */
export function nextDelay({ running = false, failures = 0, visible = true } = {}) {
  if (!running) {
    return IDLE_MS;
  }
  if (failures > 0) {
    return Math.min(RUNNING_BACKOFF_MAX_MS, RUNNING_MS * 2 ** (failures - 1));
  }
  return visible ? RUNNING_MS : HIDDEN_RUNNING_MS;
}

// Real answers that happen to be 503: not "the site is restarting".
const ANSWERS = ['VERSIONS_NOT_CONFIGURED', 'VERSIONS_STALE'];

/** What a failed poll means: signed_out, admin_only, not_configured, restarting (the site is
 * going down for the switch it is making: no error to show) or failed. */
export function classify(error, running) {
  const status = error ? error.status : 0;
  const code = error ? error.code : '';
  if (status === 401) {
    return 'signed_out';
  }
  if (status === 403 && code === 'ADMIN_ONLY') {
    return 'admin_only';
  }
  if (code === 'VERSIONS_NOT_CONFIGURED') {
    return 'not_configured';
  }
  const down = code === 'NETWORK' || (status >= 500 && !ANSWERS.includes(code));
  return running && down ? 'restarting' : 'failed';
}

/** A string that changes when what the page shows changes. The time stamps that move on every
 * refresh (generated_at, updated_at, the mirror's fetched_at while it is fine) are left out:
 * the stamp text is updated in place, and a redraw under the person's cursor is not worth it. */
export function viewSignature(data) {
  if (!data) {
    return '';
  }
  const { generated_at: generated, mirror, status, ...rest } = data;
  return JSON.stringify({
    ...rest,
    mirror: mirror && mirror.ok ? { ok: true } : mirror,
    status: status ? { ...status, updated_at: undefined } : null,
  });
}

// -- buttons and reasons -----------------------------------------------------------------

/** Why no switch can start now for any commit, or null: this page's own reasons. */
export function pageBlock({ running, stale }) {
  if (running) {
    return 'SWITCH_BUSY';
  }
  return stale ? 'VERSIONS_STALE' : null;
}

/**
 * The buttons of one commit row and the reasons to print under them. A channel that is not
 * installed has no button. `block` (pageBlock) disables every button but is said once on the
 * page, not under each row; the other reasons are grouped: one line for the channels that
 * share a code.
 */
export function rowActions(commit, channels, block = null) {
  const buttons = [];
  for (const channel of CHANNELS) {
    const info = channels && channels[channel];
    if (!info || !info.installed) {
      continue;
    }
    const can = commit.can && commit.can[channel];
    const same = info.sha === commit.sha ? 'ALREADY_RUNNING' : null;
    buttons.push({ channel, reason: block || can || same });
  }
  const why = [];
  for (const { channel, reason } of buttons) {
    if (!reason || reason === block) {
      continue;
    }
    const line = why.find((entry) => entry.code === reason);
    if (line) {
      line.channels.push(channel);
    } else {
      why.push({ code: reason, channels: [channel] });
    }
  }
  return { buttons, why };
}

/** What the confirmation says for a channel: a caution, and the things that will happen. */
export function warningsFor(commit, channel) {
  const ran = (commit.ran_on || []).includes('testers');
  return {
    caution: channel === 'everyone' && !ran ? 'never_testers' : null,
    notes: channel === 'everyone' ? ['site', 'bot', 'back', 'db'] : ['testers_bot', 'back', 'db'],
  };
}

const CI = {
  success: { glyph: 'good', tone: 'good' },
  failure: { glyph: 'critical', tone: 'critical' },
  pending: { glyph: 'pending', tone: 'info' },
  none: { glyph: 'neutral', tone: '' },
  unknown: { glyph: 'unknown', tone: 'warning' },
};

/** The glyph and chip tone of a CI result; an unexpected value reads as unknown. */
export function ciOf(value) {
  return CI[value] ? { key: value, ...CI[value] } : { key: 'unknown', ...CI.unknown };
}

// -- sentences ---------------------------------------------------------------------------

/** The string key of a code; a code this page does not know reads as "reason unknown". */
export function codeKey(code) {
  return `versions.code.${CODES.includes(code) || PAGE_CODES.includes(code) ? code : 'UNKNOWN'}`;
}

/** The string key for how a switch ended. */
export function endKey(end) {
  return `versions.end.${end}`;
}

/** "panel:boss" is a person at the panel, anything else an SSH deploy. */
export function whoOf(by) {
  const match = /^panel:(.+)$/.exec(String(by || ''));
  return match ? { panel: true, name: match[1] } : { panel: false, name: '' };
}

/**
 * What a refused switch (an ApiError: status, code, fields) says in the dialog: where
 * (the password field or the form), the string key, and whether the list is out of date and
 * should be asked for again. Null for an error the dialog has no sentence for.
 */
export function switchProblem(error) {
  const code = error ? error.code : '';
  if (code === 'INVALID_CREDENTIALS') {
    return { where: 'password', key: 'versions.wrong_password', refresh: false };
  }
  if (code === 'TOO_MANY_ATTEMPTS') {
    return { where: 'password', key: 'account.throttled', refresh: false };
  }
  if (code === 'NOT_ELIGIBLE') {
    const reason = error.fields && error.fields.reason;
    return { where: 'form', key: codeKey(reason), refresh: true };
  }
  const keys = {
    SWITCH_BUSY: 'versions.code.SWITCH_BUSY', VERSIONS_STALE: 'versions.code.VERSIONS_STALE',
    VERSIONS_NOT_CONFIGURED: 'versions.not_configured_title', NOT_FOUND: 'versions.gone',
  };
  if (!keys[code]) {
    return null;
  }
  return { where: 'form', key: keys[code], refresh: code !== 'VERSIONS_NOT_CONFIGURED' };
}
