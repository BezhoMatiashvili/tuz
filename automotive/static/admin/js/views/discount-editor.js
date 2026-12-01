// One discount: a percent off, or a new price on each chosen item, between optional dates.

import { h, mount } from '../dom.js';
import { t } from '../strings.js';
import { button, field, iconButton, segmented, textInput } from '../ui.js';
import { pickItems } from './item-picker.js';
import { offerForm, step, typed } from './offer-form.js';
import { lari, priceTag } from './offer-ticket.js';

const TAGS = 6;

function discountValues(view) {
  return {
    title_ka: view?.title_ka || '', title_en: view?.title_en || '', kind: view?.kind || 'percent',
    percent: view?.percent ? String(view.percent) : '10',
    items: (view?.items || []).map((item) => ({ id: item.id, name: item.name,
      price: item.new_price ? String(item.new_price) : '' })),
    starts_on: view?.starts_on || '', ends_on: view?.ends_on || '',
    is_published: view ? view.published === true : true,
  };
}

function payload(values) {
  return {
    title_ka: values.title_ka, title_en: values.title_en, kind: values.kind,
    percent: values.kind === 'percent' ? typed(values.percent) : '',
    items: values.items.map((item) => (values.kind === 'price'
      ? { id: item.id, name: item.name, price: typed(item.price) }
      : { id: item.id, name: item.name })),
    starts_on: values.starts_on, ends_on: values.ends_on, is_published: values.is_published,
  };
}

export function mountDiscountEditor(root, ctx, { view, id, saved }) {
  const values = discountValues(view);
  let cells = new Map();
  let tags = null;
  let current = null;

  function row(form, item, index) {
    const detail = h('span', { class: 'chosen__detail' });
    const now = h('span', { class: 'drow__now' });
    const after = h('span', { class: 'drow__after display' });
    const saves = h('span', { class: 'drow__saves' });
    const warn = h('p', { class: 'drow__warn', hidden: true });
    let price = null;
    if (values.kind === 'price') {
      const input = textInput({ inputmode: 'decimal', value: item.price,
        class: 'input drow__input', 'aria-label': t('discount.new_price_for', { name: item.name }) });
      input.addEventListener('input', () => {
        item.price = input.value;
        form.clear(`items.${index}.price`);
        form.changed();
      });
      price = h('div', { class: 'drow__price' }, input, form.slot(`items.${index}.price`));
    }
    cells.set(item.id, { detail, now, after, saves, warn });
    return h('li', { class: 'drow' },
      h('div', { class: 'drow__names' }, h('span', { class: 'chosen__name', text: item.name }), detail, warn),
      h('div', { class: 'drow__figure' }, h('span', { class: 'drow__label', text: t('discount.now') }), now),
      h('div', { class: 'drow__figure' }, h('span', { class: 'drow__label', text: t('discount.after') }),
        price || after),
      h('div', { class: 'drow__figure' }, h('span', { class: 'drow__label', text: t('discount.saves') }), saves),
      iconButton('trash', t('discount.remove', { name: item.name }), {
        onClick: () => {
          values.items.splice(index, 1);
          form.redraw();
        },
      }));
  }

  function fill(result) {
    const items = result?.view?.items || [];
    for (const item of items) {
      const cell = cells.get(item.id);
      if (!cell) {
        continue;
      }
      cell.detail.textContent = [item.brand, item.fits,
        item.oil && item.litres ? t('discount.per_pack', { litres: item.litres }) : ''].filter(Boolean).join(' · ');
      cell.now.textContent = item.price === null ? '' : lari(item.price);
      cell.after.textContent = item.now === null ? '' : lari(item.now);
      cell.saves.textContent = item.saves === null ? '' : lari(item.saves);
      // Until a new price is typed there is nothing to warn about.
      const quiet = item.warning === 'NOT_LOWER' && values.kind === 'price' && !item.new_price;
      cell.warn.hidden = !item.warning || quiet;
      cell.warn.textContent = item.warning && !quiet ? t(`discount.warn.${item.warning}`) : '';
    }
    if (tags) {
      mount(tags, items.length
        ? [h('ul', { class: 'ptags ptags--column' }, items.slice(0, TAGS).map(priceTag)),
          items.length > TAGS && h('p', { class: 'field__hint',
            text: t('discount.more', { count: items.length - TAGS }) })]
        : h('p', { class: 'field__hint', text: t('discount.empty_items') }));
    }
  }

  function draw(form) {
    cells = new Map();
    tags = h('div', { class: 'offer-preview' });
    const percent = textInput({ inputmode: 'decimal', value: values.percent, class: 'input input--price' });
    percent.addEventListener('input', () => {
      values.percent = percent.value;
      form.clear('percent');
      form.changed();
    });
    const kinds = segmented({
      label: t('discount.kind'), value: values.kind,
      options: [{ value: 'percent', label: t('discount.percent_kind') },
        { value: 'price', label: t('discount.price_kind') }],
      onChange: (value) => {
        values.kind = value;
        form.redraw();
      },
    });
    const add = button(t('discount.add_items'), {
      small: true, iconName: 'plus',
      onClick: async () => {
        const picked = await pickItems({ taken: new Set(values.items.map((item) => item.id)), opener: add });
        if (picked) {
          values.items.push(...picked.map((item) => ({ id: item.id, name: item.name, price: '' })));
          form.redraw();
        }
      },
    });
    return {
      steps: [
        step(t('discount.kind'), kinds.node,
          values.kind === 'percent' && h('div', { class: 'offer-narrow' },
            form.add('percent', field({ label: t('discount.percent'), control: percent })))),
        step(t('discount.items'),
          values.items.length
            ? h('ul', { class: 'drows' }, values.items.map((item, index) => row(form, item, index)))
            : h('p', { class: 'field__hint', text: t('discount.empty_items') }),
          form.slot('items'), h('div', {}, add)),
        step(t('offers.name'), h('div', { class: 'offer-pair' }, form.name('ka'), form.name('en'))),
        step(t('discount.step_when'), form.when()),
      ],
      preview: tags,
    };
  }

  return offerForm({
    root, ctx, kind: 'discounts', id, version: view?.version, values, payload,
    draw: (form) => {
      current = form;
      return draw(form);
    },
    onPreview: (result) => current && fill(result),
    backHref: '/admin/offers/discounts', backLabel: () => t('offers.back_discounts'),
    title: () => t(id === null ? 'discount.new_title' : 'discount.edit_title'), saved,
  });
}
