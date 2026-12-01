// Offers (admin): the headline band with what is selling, then bundles, discounts and
// services, each with its editor under its own address.

import { api } from '../api.js';
import { h, icon, mount } from '../dom.js';
import { num } from '../format.js';
import { t } from '../strings.js';
import {
  adminOnly, band, busy, button, card, confirmDialog, emptyState, errorState, isForbidden,
  loadingBlock, notice, revealCurrentTab, skeleton, toast, toastError,
} from '../ui.js';
import { mountBundleEditor } from './bundle-editor.js';
import { mountDiscountEditor } from './discount-editor.js';
import { named, periodText, priceTag, stateChip, ticket } from './offer-ticket.js';
import * as services from './services.js';

const TABS = ['bundles', 'discounts', 'services'];
const PREVIEWED = 4;

export function mountView(root, ctx, params) {
  const state = { status: 'loading', error: null, data: null, tab: null, rest: '' };
  let alive = true;
  let sub = null;
  let loading = 0;
  const head = h('div', {});
  const tabs = h('nav', { class: 'subtabs', 'aria-label': t('offers.tabs') });
  const body = h('div', { class: 'content__body' });
  const contentCache = { pending: null, content() {
    this.pending = this.pending || api.content().catch((error) => {
      this.pending = null;
      throw error;
    });
    return this.pending;
  } };

  const editing = () => state.tab !== 'services' && Boolean(state.rest);

  function drawFrame() {
    const summary = state.data?.summary;
    // An editor needs the room: the band is for the lists.
    mount(head, !editing() && band(t('offers.title'), {
      figures: ['selling', 'hidden', 'discounted', 'ending'].map((key) => ({
        label: t(`offers.figure.${key}`), value: summary ? num(summary[key]) : null,
      })),
    }));
    tabs.setAttribute('aria-label', t('offers.tabs'));
    tabs.hidden = editing();
    mount(tabs, TABS.map((name) => h('a', {
      class: 'subtabs__tab', href: `/admin/offers/${name}`, dataset: { link: '' },
      'aria-current': name === state.tab ? 'page' : null,
    }, t(`offers.tab.${name}`))));
    revealCurrentTab(tabs);
  }

  async function load() {
    const mine = ++loading;
    try {
      const data = await api.offers();
      if (!alive || mine !== loading) {
        return;
      }
      state.data = data;
      state.status = 'ready';
    } catch (error) {
      if (!alive || mine !== loading) {
        return;
      }
      state.error = error;
      state.status = 'error';
    }
    drawFrame();
    if (state.tab !== 'services') {
      drawBody();
    }
  }

  // -- lists ---------------------------------------------------------------------------

  async function toggle(kind, view, trigger) {
    const restore = busy(trigger, t('common.saving'));
    try {
      await api.switchOffer(kind, view.id, view.version, !view.published);
      toast(t(view.published ? 'offers.paused_toast' : 'offers.resumed_toast'));
    } catch (error) {
      restore();
      toastError(error);
    }
    await load();
  }

  async function remove(kind, view, trigger) {
    const sure = await confirmDialog({
      title: t('offers.delete_title'), text: t('offers.delete_text', { name: named(view) }),
      confirmLabel: t('common.delete'), danger: true, opener: trigger,
    });
    if (!sure) {
      return;
    }
    try {
      await api.deleteOffer(kind, view.id);
      toast(t('offers.deleted'));
    } catch (error) {
      toastError(error);
    }
    await load();
  }

  function actions(kind, view) {
    const link = (href, iconName, label) => h('a', { class: 'btn btn--secondary btn--small', href,
      dataset: { link: '' }, 'aria-label': `${label}: ${named(view)}` },
    icon(iconName, 16), h('span', { class: 'btn__label', text: label }));
    const power = button(t(view.published ? 'offers.pause' : 'offers.resume'),
      { small: true, variant: 'ghost', onClick: () => toggle(kind, view, power) });
    const del = button(t('common.delete'),
      { small: true, variant: 'ghost', onClick: () => remove(kind, view, del) });
    return [
      link(`/admin/offers/${kind}/${view.id}`, 'edit', t('common.edit')),
      kind === 'bundles' && link(`/admin/offers/bundles/copy-${view.id}`, 'copy', t('offers.duplicate')),
      power, del,
    ];
  }

  function listHead(kind) {
    return h('div', { class: 'toolbar' }, h('a', { class: 'btn btn--primary',
      href: `/admin/offers/${kind}/new`, dataset: { link: '' } }, icon('plus', 18),
    h('span', { class: 'btn__label', text: t(kind === 'bundles' ? 'offers.new_bundle' : 'offers.new_discount') })));
  }

  function bundleList() {
    const rows = state.data.bundles;
    return [listHead('bundles'), rows.length
      ? h('div', { class: 'tickets' }, rows.map((view) => ticket(view, { actions: actions('bundles', view) })))
      : card({}, emptyState({ iconName: 'tag', title: t('offers.empty_bundles') }))];
  }

  function discountList() {
    const rows = state.data.discounts;
    return [listHead('discounts'), rows.length
      ? h('div', { class: 'stack' }, rows.map((view) => card({ class: `campaign campaign--${view.state}` },
        h('header', { class: 'campaign__head' },
          h('span', { class: 'campaign__off display', text: view.kind === 'percent'
            ? `-${view.percent}%` : t('discount.new_prices') }),
          h('div', { class: 'campaign__names' },
            h('h3', { class: 'campaign__title', text: named(view) }),
            h('p', { class: 'campaign__meta',
              text: `${t('discount.count', { count: view.items.length })} · ${periodText(view)}` })),
          stateChip(view.state)),
        h('ul', { class: 'ptags' }, view.items.slice(0, PREVIEWED).map(priceTag)),
        view.items.length > PREVIEWED && h('p', { class: 'field__hint',
          text: t('discount.more', { count: view.items.length - PREVIEWED }) }),
        h('div', { class: 'campaign__actions' }, actions('discounts', view)))))
      : card({}, emptyState({ iconName: 'tag', title: t('offers.empty_discounts') }))];
  }

  // -- body ------------------------------------------------------------------------------

  function dropSub() {
    if (sub) {
      sub.destroy();
      sub = null;
    }
    ctx.setGuard(null);
  }

  function openEditor() {
    const kind = state.tab;
    const copy = /^copy-(\d+)$/.exec(state.rest);
    const wanted = copy ? copy[1] : state.rest;
    const view = wanted === 'new' ? null : state.data[kind].find((row) => String(row.id) === wanted);
    if (wanted !== 'new' && !view) {
      mount(body, card({}, emptyState({ iconName: 'tag', title: t('offers.missing') })));
      return;
    }
    const options = {
      data: state.data, view, id: view && !copy ? view.id : null,
      saved: async () => {
        await load();
        ctx.navigate(`/admin/offers/${kind}`, { force: true });
      },
    };
    sub = (kind === 'bundles' ? mountBundleEditor : mountDiscountEditor)(body, ctx, options);
  }

  function drawBody() {
    dropSub();
    if (state.tab === 'services') {
      sub = services.mountView(body, ctx, { rest: state.rest, shared: contentCache, changed: load });
      return;
    }
    if (state.status === 'loading') {
      mount(body, loadingBlock(h('div', { class: 'tickets' },
        Array.from({ length: 3 }, () => h('div', { class: 'card' }, skeleton('line', 4))))));
      return;
    }
    if (state.status === 'error') {
      mount(body, isForbidden(state.error) ? adminOnly() : card({}, errorState(state.error, load)));
      return;
    }
    if (state.rest) {
      openEditor();
      return;
    }
    mount(body, !state.data.catalog_ready && notice('warning', t('offers.not_ready')),
      state.tab === 'bundles' ? bundleList() : discountList());
  }

  function show(next) {
    const tab = TABS.includes(next.tab) ? next.tab : 'bundles';
    const rest = next.rest || '';
    // The services page moves between its list and form by itself, keeping what it loaded.
    if (tab === 'services' && state.tab === 'services' && sub?.update) {
      state.rest = rest;
      sub.update({ rest });
      drawFrame();
      return;
    }
    state.tab = tab;
    state.rest = rest;
    drawFrame();
    drawBody();
  }

  mount(root, head, tabs, body);
  show(params);
  load();

  return {
    update: show,
    redraw() {
      drawFrame();
      if (sub?.redraw) {
        sub.redraw();
      } else if (!state.rest) {
        drawBody();
      }
    },
    destroy() {
      alive = false;
      if (sub) {
        sub.destroy();
      }
    },
  };
}
