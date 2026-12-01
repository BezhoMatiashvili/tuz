// How an offer looks everywhere in the dashboard: a bundle as a perforated job ticket, a
// discounted item as a shelf price tag. Figures and states come from the server's view of the
// offer (automotive.offers), never recomputed here.

import { h, statusIcon } from '../dom.js';
import { dayLabel, money } from '../format.js';
import { getLang, t } from '../strings.js';

const STATE_ICON = { selling: 'good', running: 'good', hidden: 'warning', scheduled: 'pending',
  draft: 'neutral', ended: 'neutral' };

export const lari = (value) => money(value, 2);

/** The name of an offer or line in the interface language. */
export const named = (row, key = 'title') => row[`${key}_${getLang()}`] || row[`${key}_en`] || row[`${key}_ka`] || '';

export function stateChip(state) {
  return h('span', { class: ['chip', 'chip--state', `chip--${state}`] },
    statusIcon(STATE_ICON[state] || 'neutral', 14), h('span', { text: t(`offers.state.${state}`) }));
}

export function periodText(view) {
  const from = view.starts_on ? dayLabel(view.starts_on, true) : '';
  const to = view.ends_on ? dayLabel(view.ends_on, true) : '';
  if (from && to) {
    return t('offers.period', { from, to });
  }
  if (from) {
    return t('offers.starts', { day: from });
  }
  return to ? t('offers.ends', { day: to }) : t('offers.no_end');
}

/** What a line of a bundle is called, with its quantity and the choice it leaves. */
function lineText(line) {
  const name = named(line, 'label');
  const notes = [];
  if (line.kind === 'part' && line.choices.length > 1) {
    notes.push(t('offers.one_of', { count: line.choices.length }));
  }
  if (line.kind === 'service' && line.duration_minutes) {
    notes.push(t('offers.minutes', { count: line.duration_minutes }));
  }
  const litres = line.kind === 'oil' && line.litres ? `, ${t('offers.litres', { litres: line.litres })}` : '';
  // In an unfinished bundle a line may have no name yet: it goes by what it is.
  return { name: `${name || t(`bundle.line_${line.kind}`)}${litres}`, note: notes.join(' · ') };
}

export function reasonText(view, reason) {
  const line = view.lines[reason.line];
  if (reason.code === 'MISSING_ITEM' && !line.choices.length) {
    return t('offers.reason.NOT_CHOSEN', { name: t(`bundle.line_${line.kind}`) });
  }
  let name = named(line, 'label');
  if (!name && line.choices && line.choices.length) {
    name = line.choices[0].name;
  }
  return t(`offers.reason.${reason.code}`, { name });
}

/**
 * A bundle drawn as a job ticket. `actions` are the buttons under it; `heading` is the level of
 * its title (h3 in a list, h2 in a preview).
 */
export function ticket(view, { actions, heading = 'h3' } = {}) {
  const lang = getLang();
  const lines = view.lines.map((line) => {
    const { name, note } = lineText(line);
    return h('li', { class: ['tline', line.reason && 'tline--out'] },
      h('span', { class: 'tline__name', text: name }),
      h('span', { class: 'tline__dots', 'aria-hidden': 'true' }),
      h('span', { class: 'tline__amount', text: line.amount === null ? '' : lari(line.amount) }),
      note && h('span', { class: 'tline__note', text: note }));
  });
  const why = view.reasons.length && view.state !== 'draft' && h('div', { class: 'ticket__why' },
    h('p', { class: 'ticket__why-title' }, statusIcon('warning', 16), h('span', { text: t('offers.why') })),
    h('ul', {}, view.reasons.map((reason) => h('li', { text: reasonText(view, reason) }))));
  const saves = view.saves !== null && view.saves !== undefined;
  return h('article', { class: ['ticket', `ticket--${view.state}`] },
    h('header', { class: 'ticket__head' },
      h('div', { class: 'ticket__names' },
        h(heading, { class: 'ticket__title display', lang: named(view) === view.title_ka ? 'ka' : lang,
          text: named(view) || t(`bundle.new_title`) }),
        view.cars && h('p', { class: 'ticket__cars', text: view.cars })),
      stateChip(view.state)),
    h('ul', { class: 'ticket__lines' }, lines),
    why || null,
    !saves && view.price > 0 && view.separately !== null
      && h('p', { class: 'ticket__note', text: t('offers.not_cheaper') }),
    h('div', { class: 'ticket__tear', 'aria-hidden': 'true' }),
    h('footer', { class: 'ticket__foot' },
      h('div', {},
        saves && h('p', { class: 'ticket__separately' }, `${t('offers.separately')} `,
          h('s', { text: lari(view.separately) })),
        h('p', { class: 'ticket__price display', text: view.price > 0 ? lari(view.price) : '' })),
      saves && h('p', { class: 'stamp display', text: t('offers.save_amount', { sum: lari(view.saves) }) })),
    actions ? h('div', { class: 'ticket__actions' }, actions) : null);
}

/** A discounted item as a shelf tag: the old price struck, the new one large. */
export function priceTag(item) {
  const off = item.price && item.now !== null ? Math.round((1 - item.now / item.price) * 100) : null;
  return h('li', { class: ['ptag', item.warning && item.warning !== 'OTHER_IS_LOWER' && 'ptag--warn'] },
    off !== null && h('span', { class: 'ptag__off display', text: `-${off}%` }),
    h('div', { class: 'ptag__names' },
      h('p', { class: 'ptag__name', text: item.name }),
      h('p', { class: 'ptag__fits', text: item.warning ? t(`discount.warn.${item.warning}`)
        : [item.brand, item.fits].filter(Boolean).join(' · ') })),
    h('div', { class: 'ptag__prices' },
      item.now !== null && h('s', { class: 'ptag__was', text: lari(item.price) }),
      h('span', { class: 'ptag__now display', text: item.now !== null ? lari(item.now)
        : item.price !== null ? lari(item.price) : '' })));
}
