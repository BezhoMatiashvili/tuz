// Choosing inventory rows for an offer: search by name, code, car or brand, tick, add.

import { api, describeError, isAbort } from '../api.js';
import { h, icon, mount, uid } from '../dom.js';
import { t } from '../strings.js';
import { button, openDialog, skeleton, textInput } from '../ui.js';
import { lari } from './offer-ticket.js';

const WAIT = 250;

/**
 * kind: all | oil | part. `taken` is the set of ids already chosen (shown ticked and locked).
 * Resolves with the newly ticked rows [{id, name, ...}], or null when closed.
 */
export function pickItems({ kind = 'all', taken = new Set(), opener }) {
  return openDialog({
    title: t(kind === 'oil' ? 'picker.title_oil' : 'picker.title'),
    wide: true,
    keepOpen: true,
    opener,
    build: (close) => {
      const chosen = new Map();
      let page = 1;
      let query = '';
      let timer = 0;
      let controller = null;
      const results = h('ul', { class: 'picker__list' });
      const status = h('p', { class: 'picker__status', role: 'status' });
      const more = button(t('picker.more'), { small: true, onClick: () => load(page + 1) });
      const add = button(t('picker.add', { count: 0 }), {
        variant: 'primary', disabled: true, onClick: () => close([...chosen.values()]),
      });
      const search = textInput({ type: 'search', class: 'input input--search', 'aria-label': t('picker.search'),
        placeholder: t('picker.search'), autofocus: true });
      search.addEventListener('input', () => {
        window.clearTimeout(timer);
        timer = window.setTimeout(() => {
          query = search.value.trim();
          load(1);
        }, WAIT);
      });
      search.addEventListener('keydown', (event) => {
        if (event.key === 'Enter') {
          event.preventDefault();
        }
      });

      function row(item) {
        const id = uid('pick');
        const locked = taken.has(item.id);
        const box = h('input', { type: 'checkbox', id, class: 'picker__box',
          checked: locked || chosen.has(item.id), disabled: locked });
        box.addEventListener('change', () => {
          if (box.checked) {
            chosen.set(item.id, item);
          } else {
            chosen.delete(item.id);
          }
          add.disabled = !chosen.size;
          add.querySelector('.btn__label').textContent = t('picker.add', { count: chosen.size });
        });
        const detail = [item.brand, item.fits, item.code].filter(Boolean).join(' · ');
        return h('li', {}, h('label', { class: ['picker__row', !item.stock && 'picker__row--out'], for: id },
          box,
          h('span', { class: 'picker__names' },
            h('span', { class: 'picker__name', text: item.name }),
            detail && h('span', { class: 'picker__detail', text: detail })),
          h('span', { class: 'picker__side' },
            h('span', { class: 'picker__price', text: item.price === null ? '' : lari(item.deal_price ?? item.price) }),
            h('span', { class: 'picker__stock', text: item.stock ? t('picker.stock', { count: item.stock })
              : t('picker.out') }))));
      }

      async function load(next) {
        if (controller) {
          controller.abort();
        }
        controller = new AbortController();
        if (next === 1) {
          mount(results, skeleton('line', 5).map((node) => h('li', {}, node)));
        }
        more.hidden = true;
        status.textContent = '';
        try {
          const found = await api.items({ q: query, kind, page: next }, controller.signal);
          page = next;
          const rows = found.items.map(row);
          if (next === 1) {
            mount(results, rows);
          } else {
            results.append(...rows);
          }
          status.textContent = found.total ? '' : t('picker.none');
          more.hidden = !found.has_more;
        } catch (error) {
          if (!isAbort(error)) {
            mount(results);
            status.textContent = describeError(error);
          }
        }
      }

      load(1);
      return [
        h('div', { class: 'input-wrap input-wrap--lead' }, icon('search', 18), search),
        kind === 'oil' && h('p', { class: 'field__hint', text: t('picker.one_oil') }),
        results,
        status,
        h('div', { class: 'picker__more' }, more),
        h('div', { class: 'dialog__actions' },
          button(t('common.cancel'), { onClick: () => close(null) }), add),
      ];
    },
  });
}
