// Versions (admin): the commit that runs for everyone and the one that runs for the testers,
// the commits either can be switched to, and the progress of a switch. The page only reads
// files the release helper writes (GET /api/admin/versions) and asks for a switch with the
// admin's password (POST /api/admin/versions/switch). The helper does the work on the server;
// while it runs the page asks every 2 seconds, and while the site itself restarts it says so
// instead of an error, silences the global "connection lost" bar, and loads itself again once
// the site runs the new release.

import { ApiError, api, describeError, isAbort, leaveForSignIn } from '../api.js';
import { h, icon, mount, statusIcon, uid } from '../dom.js';
import { dateTime, relativeTime } from '../format.js';
import { getLang, has, t } from '../strings.js';
import {
  adminOnly, announce, band, busy, button, card, emptyState, errorState, field, loadingBlock, notice,
  openDialog, passwordInput, skeleton, toast, toastError,
} from '../ui.js';
import {
  CHANNELS, PAGE, POLL_TIMEOUT_MS, ciOf, classify, codeKey, effectiveStatus, endKey, isRunning,
  nextDelay, pageBlock, rowActions, settle, shortSha, shouldReload, statusShown, stepper,
  switchProblem, viewSignature, warningsFor, whoOf,
} from '../versions-model.js';

const GLYPH = { done: 'good', current: 'pending', todo: 'neutral', failed: 'critical' };
const END_TONE = { done: 'good', failed: 'critical', rolled_back: 'warning', failed_rollback: 'critical' };

const sha = (value) => h('span', { class: 'code vers__sha', text: shortSha(value) });
/** A commit subject is English text from the repository, whatever the interface language. */
const subject = (text) => h('span', { class: 'vers__subject', lang: 'en', text });
const channelName = (channel) => t(`versions.channel.${channel}`);

export function mountView(root, ctx) {
  const state = {
    status: 'loading', error: null, data: null, pending: null, limit: PAGE, restarting: false,
  };
  const refs = { stamp: null };
  let alive = true;
  let timer = null;
  let controller = null;
  let failures = 0;
  let drawn = '';
  let loadedRelease = null; // the release this page's scripts came from
  let watchedId = ''; // the switch this page has seen run: only that one may reload the page
  let announced = '';
  let quiet = false;
  ctx.setGuard(null);

  const now = () => Date.now();
  const live = () => effectiveStatus(state.data && state.data.status, state.pending, now());
  const running = () => isRunning(live(), now());

  // -- polling ---------------------------------------------------------------------------

  function schedule() {
    window.clearTimeout(timer);
    timer = alive ? window.setTimeout(load, nextDelay({
      running: running(), failures, visible: document.visibilityState !== 'hidden',
    })) : null;
  }

  function syncQuiet() {
    const want = running();
    if (want !== quiet) {
      quiet = want;
      ctx.quiet(want);
    }
  }

  function reload() {
    alive = false;
    window.clearTimeout(timer);
    ctx.setGuard(null);
    window.location.reload();
  }

  function accept(data) {
    failures = 0;
    state.data = data;
    state.status = 'ready';
    state.error = null;
    state.restarting = false;
    if (loadedRelease === null) {
      loadedRelease = data.site.release;
    }
    state.pending = settle(state.pending, data.status, now());
    const current = live();
    if (isRunning(current, now())) {
      watchedId = current.id;
    }
    if (shouldReload({ loadedRelease, site: data.site, status: data.status, watchedId })) {
      reload();
      return;
    }
    syncQuiet();
    announceEnd(current);
    draw();
    drawStamp();
  }

  function fail(error) {
    const kind = classify(error, running());
    if (kind === 'signed_out') {
      alive = false;
      leaveForSignIn();
      return;
    }
    if (kind === 'admin_only') {
      alive = false;
      state.status = 'forbidden';
      draw();
      return;
    }
    failures += 1;
    state.error = error;
    state.restarting = kind === 'restarting';
    if (kind === 'not_configured') {
      state.status = 'not_configured';
      state.data = null;
    } else if (!state.data) {
      state.status = 'error';
    }
    syncQuiet();
    draw();
  }

  async function load() {
    window.clearTimeout(timer);
    if (controller) {
      controller.abort();
    }
    const mine = new AbortController();
    controller = mine;
    let timedOut = false;
    const deadline = window.setTimeout(() => {
      timedOut = true;
      mine.abort();
    }, POLL_TIMEOUT_MS);
    try {
      const data = await api.versions(mine.signal);
      if (!alive || controller !== mine) {
        return;
      }
      accept(data);
    } catch (error) {
      if (!alive || controller !== mine) {
        return; // replaced on purpose: the newer load decides when to ask next
      }
      if (isAbort(error) && !timedOut) {
        return;
      }
      fail(timedOut ? new ApiError(0, 'NETWORK') : error);
    } finally {
      window.clearTimeout(deadline);
    }
    if (controller === mine) {
      controller = null;
      schedule();
    }
  }

  function onVisibility() {
    if (alive && document.visibilityState === 'visible') {
      load();
    }
  }

  function announceEnd(current) {
    const key = current && current.id ? `${current.id}:${current.state}` : '';
    const ended = stepper(current).end;
    if (ended && key !== announced && current.id === watchedId) {
      announced = key;
      announce(t(endKey(ended)));
    }
  }

  // -- the switch dialog -----------------------------------------------------------------

  function started(channel, commit, answer) {
    const data = state.data;
    state.pending = {
      id: answer.id, channel, sha: commit.sha, from: data.channels[channel].sha,
      requested_by: ctx.user.username, requested_at: new Date(now()).toISOString(), at: now(),
    };
    watchedId = answer.id;
    failures = 0;
    toast(t('versions.started'));
    syncQuiet();
    draw();
    load();
  }

  async function confirmSwitch(commit, channel, trigger) {
    const data = state.data;
    const key = `${commit.sha}-${channel}`;
    const fromSha = data.channels[channel].sha;
    const fromCommit = data.commits.find((entry) => entry.sha === fromSha);
    const warn = warningsFor(commit, channel);
    const answer = await openDialog({
      opener: trigger,
      keepOpen: true,
      wide: true,
      fallback: () => root.querySelector(`[data-key="${key}"]`),
      title: t(`versions.dialog.title_${channel}`),
      build: (close) => {
        const password = passwordInput({ autocomplete: 'current-password' });
        const passwordField = field({
          label: t('versions.password'), control: password.input, wrap: password.wrap,
          hint: t('versions.password_hint'),
        });
        const problem = h('div', { class: 'vers__problem' });
        const submit = button(t('versions.confirm'), { variant: 'primary', type: 'submit' });
        const form = h('form', { class: 'dialog__form', novalidate: true },
          h('dl', { class: 'facts facts--stacked' },
            h('div', {}, h('dt', { text: t('versions.from') }),
              h('dd', { class: 'vers__commit' }, sha(fromSha),
                fromCommit && subject(fromCommit.subject))),
            h('div', {}, h('dt', { text: t('versions.to') }),
              h('dd', { class: 'vers__commit' }, sha(commit.sha), subject(commit.subject)))),
          warn.caution && notice('warning', t(`versions.warn.${warn.caution}`)),
          h('ul', { class: 'dialog__list' },
            warn.notes.map((note) => h('li', { text: t(`versions.will.${note}`) }))),
          // A hidden username lets password managers file the password under this account.
          h('input', {
            type: 'text', class: 'visually-hidden', autocomplete: 'username',
            value: ctx.user.username, tabindex: '-1', 'aria-hidden': 'true', readonly: true,
          }),
          passwordField.node, problem,
          h('div', { class: 'dialog__actions' },
            button(t('common.cancel'), { onClick: () => close(null) }), submit));
        form.addEventListener('submit', async (event) => {
          event.preventDefault();
          mount(problem);
          if (!password.input.value) {
            passwordField.setError(t('field.REQUIRED'));
            password.input.focus();
            return;
          }
          passwordField.setError('');
          const restore = busy(submit, t('versions.confirming'));
          close.lock(true);
          try {
            const result = await api.switchVersion(channel, commit.sha, password.input.value);
            close.lock(false);
            close(result);
          } catch (error) {
            close.lock(false);
            restore();
            const found = switchProblem(error);
            if (!found) {
              toastError(error);
              return;
            }
            if (found.where === 'password') {
              passwordField.setError(t(found.key));
              password.input.focus();
              password.input.select();
            } else {
              mount(problem, notice('critical', t(found.key)));
            }
            if (found.refresh) {
              load(); // what the page showed is out of date
            }
          }
        });
        window.setTimeout(() => password.input.focus(), 0);
        return form;
      },
    });
    if (answer && answer.id && alive) {
      started(channel, commit, answer);
    }
  }

  // -- drawing ---------------------------------------------------------------------------

  function stampNode(data) {
    const bad = data.stale || !data.mirror.ok;
    refs.stamp = h('span', {});
    const node = h('p', { class: 'band__stamp' }, statusIcon(bad ? 'warning' : 'good', 16), refs.stamp);
    drawStamp(data);
    return node;
  }

  /** The "checked 2 minutes ago" text moves with the clock, so it is set in place on every
   * answer even when nothing else changed. */
  function drawStamp(data = state.data) {
    if (refs.stamp && data) {
      refs.stamp.textContent = data.generated_at
        ? t('versions.stamp', { time: relativeTime(data.generated_at) }) : t('versions.stamp_never');
    }
  }

  function drawBand(data) {
    const node = band(t('versions.title'), {
      meta: data ? stampNode(data) : null,
      figures: CHANNELS.map((channel) => {
        const info = data && data.channels[channel];
        const figure = { label: channelName(channel), value: data ? '-' : null };
        if (info && info.installed) {
          figure.value = shortSha(info.sha);
        } else if (info) {
          figure.note = t('versions.not_enabled');
        }
        return figure;
      }),
    });
    node.classList.add('band--pair');
    return node;
  }

  function progress(status) {
    const { steps, end } = stepper(status);
    const reason = status.code ? t('versions.reason', { reason: t(codeKey(status.code)) }) : '';
    const who = status.requested_by
      ? t('versions.requested', { name: status.requested_by, time: dateTime(status.requested_at) })
      : '';
    return h('div', { class: 'vers__progress' },
      h('p', { class: 'vers__move' }, sha(status.from), icon('arrow-right', 16), sha(status.to)),
      who && h('p', { class: 'tile__note', text: who }),
      h('ol', { class: 'vers__steps', 'aria-label': t('versions.progress') }, steps.map((step) => h('li', {
        class: `vers__step vers__step--${step.state}`,
        'aria-current': step.state === 'current' ? 'step' : null,
      }, step.state === 'todo' ? icon('circle', 18) : statusIcon(GLYPH[step.state], 18),
      h('span', { text: t(`versions.step.${step.key}`) }),
      h('span', { class: 'visually-hidden', text: `, ${t(`versions.step.${step.state}`)}` })))),
      end && notice(END_TONE[end], [t(endKey(end)), reason].filter(Boolean).join(' ')),
      end && status.detail && h('p', { class: 'tile__note vers__detail', lang: 'en', text: status.detail }));
  }

  function channelCard(channel, data, status) {
    const info = data.channels[channel];
    const titleId = uid('ver');
    const commit = data.commits.find((entry) => entry.sha === info.sha);
    const stopped = !(info.workers && info.workers.running);
    const chip = info.installed ? h('span', {
      class: ['chip', 'chip--state', stopped ? 'chip--warning' : 'chip--good'],
    }, statusIcon(stopped ? 'warning' : 'good', 14),
    h('span', { text: t(stopped ? 'versions.bot.stopped' : 'versions.bot.running') })) : null;
    return card({ class: 'stack vers__card', 'aria-labelledby': titleId },
      h('div', { class: 'vers__head' },
        h('h2', { class: 'card__title', id: titleId, text: channelName(channel) }), chip),
      info.installed ? [
        h('p', { class: 'vers__commit' }, sha(info.sha), commit && subject(commit.subject)),
        info.since && h('p', {
          class: 'tile__note', text: t('versions.since', { time: dateTime(info.since) }),
        }),
      ] : [
        h('p', { class: 'who' }, statusIcon('neutral', 26),
          h('span', { class: 'tile__value tile__value--text', text: t('versions.not_enabled') })),
        h('p', { class: 'card__text', text: t('versions.testers_off') }),
      ],
      status && status.channel === channel && statusShown(status, now()) ? progress(status) : null);
  }

  function chips(commit, data) {
    const nodes = [];
    const ci = ciOf(commit.ci);
    nodes.push(h('span', { class: ['chip', 'chip--state', ci.tone && `chip--${ci.tone}`] },
      statusIcon(ci.glyph, 14), h('span', { text: t(`versions.ci.${ci.key}`) })));
    for (const channel of CHANNELS) {
      const info = data.channels[channel];
      if (info.installed && info.sha === commit.sha) {
        nodes.push(h('span', { class: 'chip chip--state chip--good' },
          statusIcon('good', 14), h('span', { text: t(`versions.now.${channel}`) })));
      } else if ((commit.ran_on || []).includes(channel)) {
        nodes.push(h('span', { class: 'chip', text: t(`versions.ran.${channel}`) }));
      }
    }
    if (commit.can && Object.values(commit.can).includes('NEEDS_MIGRATION')) {
      nodes.push(h('span', { class: 'chip chip--warning', text: t('versions.needs_ssh') }));
    }
    for (const branch of commit.branches || []) {
      nodes.push(h('span', { class: 'chip chip--branch code', text: branch }));
    }
    return h('p', { class: 'vers__chips' }, nodes);
  }

  function commitRow(commit, data, block) {
    const { buttons, why } = rowActions(commit, data.channels, block);
    const whyId = uid('why');
    const lines = why.map(({ code, channels }) => h('p', { class: 'vers__why' }, icon('lock', 14),
      h('span', {
        text: t('versions.why', {
          channels: channels.length === CHANNELS.length ? t('versions.both')
            : channels.map(channelName).join(', '),
          reason: t(codeKey(code)),
        }),
      })));
    return h('li', { class: 'audit__row vers__row', dataset: { sha: commit.sha } },
      h('div', { class: 'vers__info' },
        h('p', { class: 'audit__what vers__commit' }, sha(commit.sha), subject(commit.subject)),
        chips(commit, data),
        commit.date && h('p', { class: 'audit__when' },
          h('time', { datetime: commit.date, text: dateTime(commit.date) })),
        lines.length ? h('div', { id: whyId, class: 'vers__reasons' }, lines) : null),
      h('div', { class: 'vers__buttons' }, buttons.map(({ channel, reason }) => {
        const label = t(`versions.to.${channel}`);
        const trigger = button(label, {
          small: true, disabled: Boolean(reason), 'aria-label': `${label}: ${commit.short}`,
          'aria-describedby': reason && reason !== block && lines.length ? whyId : null,
          dataset: { key: `${commit.sha}-${channel}` },
        });
        trigger.addEventListener('click', () => confirmSwitch(commit, channel, trigger));
        return trigger;
      })));
  }

  function commitList(data, block) {
    const shown = data.commits.slice(0, state.limit);
    const hidden = data.commits.length - shown.length;
    return h('section', { class: 'block', 'aria-labelledby': 'vers-commits' },
      h('h2', { class: 'block__title', id: 'vers-commits', text: t('versions.commits') }),
      block === 'SWITCH_BUSY' ? notice('info', t('versions.busy_note')) : null,
      data.commits.length
        ? h('ol', { class: 'card audit', 'aria-label': t('versions.commit_list') },
          shown.map((commit) => commitRow(commit, data, block)))
        : card({}, emptyState({ iconName: 'branch', title: t('versions.empty') })),
      hidden > 0 ? h('div', { class: 'results__footer' }, button(t('versions.more', {
        count: Math.min(hidden, PAGE),
      }), {
        block: true, dataset: { key: 'more' },
        onClick: () => {
          state.limit += PAGE;
          draw(true);
        },
      })) : null);
  }

  function historyList(data) {
    if (!data.history.length) {
      return null;
    }
    return h('section', { class: 'block', 'aria-labelledby': 'vers-history' },
      h('h2', { class: 'block__title', id: 'vers-history', text: t('versions.history') }),
      h('ol', { class: 'card audit', 'aria-label': t('versions.history_list') },
        data.history.map((entry) => {
          const who = whoOf(entry.by);
          const result = has(`versions.state.${entry.result}`) ? t(`versions.state.${entry.result}`)
            : String(entry.result || '');
          return h('li', { class: 'audit__row' },
            h('p', { class: 'audit__what' },
              h('strong', { class: 'audit__who', text: who.panel ? who.name : t('versions.by_ssh') }),
              entry.channel && h('span', { text: channelName(entry.channel) }),
              h('span', { class: 'vers__move' }, sha(entry.from), icon('arrow-right', 16), sha(entry.to))),
            h('p', { class: 'audit__when' },
              h('time', { datetime: entry.at, text: dateTime(entry.at) }),
              h('span', { text: ` · ${result}` })));
        })));
  }

  function warnings(data, busyNow) {
    const items = [];
    if (state.error && state.restarting) {
      items.push(notice('info', t('versions.restarting')));
    } else if (state.error) {
      items.push(notice('warning', describeError(state.error)));
    }
    // A long switch keeps the helper from refreshing the list: that is not a stale list.
    if (data.stale && !busyNow) {
      items.push(notice('warning', t('versions.stale')));
    }
    if (!data.mirror.ok) {
      items.push(notice('warning', [t('versions.mirror_down'), data.mirror.fetched_at
        ? t('versions.mirror_last', { time: dateTime(data.mirror.fetched_at) }) : ''].join(' ').trim()));
    }
    return items;
  }

  function draw(force = false) {
    const current = live();
    const busyNow = isRunning(current, now());
    const signature = JSON.stringify([getLang(), state.status, state.limit, state.restarting,
      state.error && state.error.code, viewSignature(state.data), current && [current.id, current.state],
      busyNow, statusShown(current, now())]);
    if (!force && signature === drawn) {
      return;
    }
    drawn = signature;
    const active = document.activeElement;
    const focusKey = active && root.contains(active) && active.dataset ? active.dataset.key : '';
    refs.stamp = null;
    if (state.status === 'loading') {
      mount(root, drawBand(null), loadingBlock(h('div', { class: 'card' }, skeleton('line', 4))));
      return;
    }
    if (state.status === 'forbidden') {
      mount(root, adminOnly());
      return;
    }
    if (state.status === 'not_configured') {
      mount(root, drawBand(null), card({}, emptyState({
        iconName: 'branch', title: t('versions.not_configured_title'),
        text: t('versions.not_configured_text'),
      })));
      return;
    }
    if (state.status === 'error') {
      mount(root, drawBand(null), card({}, errorState(state.error, () => {
        state.status = 'loading';
        draw();
        load();
      })));
      return;
    }
    const data = state.data;
    const block = pageBlock({ running: busyNow, stale: data.stale });
    mount(root,
      drawBand(data),
      ...warnings(data, busyNow),
      h('div', { class: 'grid grid--2 settings-grid' },
        CHANNELS.map((channel) => channelCard(channel, data, current))),
      commitList(data, block),
      historyList(data));
    if (focusKey) {
      const again = root.querySelector(`[data-key="${CSS.escape(focusKey)}"]`);
      if (again && !again.disabled) {
        again.focus({ preventScroll: true });
      }
    }
  }

  draw();
  load();
  document.addEventListener('visibilitychange', onVisibility);
  return {
    redraw: () => draw(true),
    destroy() {
      alive = false;
      window.clearTimeout(timer);
      if (controller) {
        controller.abort();
      }
      document.removeEventListener('visibilitychange', onVisibility);
    },
  };
}
