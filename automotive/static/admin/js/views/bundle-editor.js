// One bundle: what is inside, its price, its name and cars, and when it runs. The ticket and
// the chat message beside it are the server's own view of what has been typed so far.

import { h, icon, mount } from '../dom.js';
import { limitedInput } from '../forms.js';
import { t } from '../strings.js';
import { button, field, iconButton, notice, segmented, select, textInput } from '../ui.js';
import { pickItems } from './item-picker.js';
import { offerForm, step, typed } from './offer-form.js';
import { lari, named, ticket } from './offer-ticket.js';

const QUICK = [5, 10, 15];

/** The editable values of a bundle as the server shows it; a new one when `view` is null. */
function bundleValues(view) {
  return {
    title_ka: view?.title_ka || '', title_en: view?.title_en || '', cars: view?.cars || '',
    price: view?.price ? String(view.price) : '',
    lines: (view?.lines || []).map((line) => ({
      kind: line.kind, service_id: line.service_id ?? null,
      litres: line.litres ? String(line.litres) : '',
      label_ka: line.kind === 'part' ? line.label_ka : '',
      label_en: line.kind === 'part' ? line.label_en : '',
      items: (line.choices || []).map((item) => ({ id: item.id, name: item.name })),
    })),
    starts_on: view?.starts_on || '', ends_on: view?.ends_on || '',
    is_published: view ? view.published === true : true,
  };
}

function payload(values) {
  return {
    title_ka: values.title_ka, title_en: values.title_en, cars: values.cars,
    price: typed(values.price),
    lines: values.lines.map((line) => {
      if (line.kind === 'service') {
        return { kind: line.kind, service_id: line.service_id };
      }
      if (line.kind === 'oil') {
        return { kind: line.kind, litres: typed(line.litres), items: line.items };
      }
      return { kind: line.kind, label_ka: line.label_ka, label_en: line.label_en, items: line.items };
    }),
    starts_on: values.starts_on, ends_on: values.ends_on, is_published: values.is_published,
  };
}

export function mountBundleEditor(root, ctx, { data, view, id, saved }) {
  let shown = 'ticket';
  let chips = [];
  let separately = null;
  let ticketBox = null;
  let sumLine = null;
  let quick = [];
  const values = bundleValues(view);

  function lineCard(form, line, index) {
    const path = `lines.${index}`;
    const kind = t(`bundle.line_${line.kind}`);
    const remove = iconButton('trash', t('bundle.remove_line', { name: kind }), {
      onClick: () => {
        values.lines.splice(index, 1);
        form.redraw();
      },
    });
    const body = [];
    if (line.kind === 'service') {
      const options = [{ value: '', label: t('bundle.choose_service') }].concat(data.services.map((row) => ({
        value: String(row.service_id),
        label: `${named(row)}${row.price_from === null ? '' : ` · ${lari(row.price_from)}`}`,
      })));
      const control = select(options, line.service_id ?? '');
      control.addEventListener('change', () => {
        line.service_id = control.value ? Number(control.value) : null;
        form.clear(`${path}.service_id`);
        form.changed();
      });
      body.push(data.services.length
        ? form.add(`${path}.service_id`, field({ label: t('bundle.line_service'), control }))
        : notice('info', t('bundle.no_services')));
    } else {
      if (line.kind === 'part') {
        const label = (lang) => form.add(`${path}.label_${lang}`, limitedInput({
          label: t('bundle.part_label'), badge: t(`common.${lang}`), lang, max: 40,
          value: line[`label_${lang}`], required: true,
          onInput: (value) => {
            line[`label_${lang}`] = value;
            form.clear(`${path}.label_${lang}`);
            form.changed();
          },
        }));
        body.push(h('div', { class: 'offer-pair' }, label('ka'), label('en')));
      } else {
        const litres = textInput({ inputmode: 'decimal', value: line.litres, placeholder: '4' });
        litres.addEventListener('input', () => {
          line.litres = litres.value;
          form.clear(`${path}.litres`);
          form.changed();
        });
        body.push(h('div', { class: 'offer-narrow' },
          form.add(`${path}.litres`, field({ label: t('bundle.litres'), control: litres }))));
      }
      const list = h('ul', { class: 'chosen' });
      chips[index] = { list, line };
      drawChips(form, index, null);
      const add = button(t(line.kind === 'oil' ? 'bundle.choose_oil' : 'bundle.choose_parts'), {
        small: true, iconName: 'plus',
        onClick: async () => {
          const picked = await pickItems({ kind: line.kind,
            taken: new Set(line.items.map((item) => item.id)), opener: add });
          if (picked) {
            line.items.push(...picked.map((item) => ({ id: item.id, name: item.name })));
            form.redraw();
          }
        },
      });
      body.push(list, line.kind === 'part' && h('p', { class: 'field__hint', text: t('bundle.parts_hint') }),
        form.slot(`${path}.items`), h('div', {}, add));
    }
    return h('li', { class: 'offer-line' },
      h('div', { class: 'offer-line__head' }, h('span', { class: 'offer-line__kind', text: kind }), remove),
      body);
  }

  /** The chosen rows of a line, with what the server says of each. */
  function drawChips(form, index, seen) {
    const entry = chips[index];
    if (!entry) {
      return;
    }
    const known = new Map((seen?.choices || []).map((item) => [item.id, item]));
    mount(entry.list, entry.line.items.map((item, position) => {
      const info = known.get(item.id);
      const state = !info ? '' : info.missing ? t('discount.warn.MISSING_ITEM')
        : info.stock ? t('picker.stock', { count: info.stock }) : t('picker.out');
      return h('li', { class: ['chosen__row', info && !info.stock && 'chosen__row--out'] },
        h('span', { class: 'chosen__names' },
          h('span', { class: 'chosen__name', text: item.name }),
          h('span', { class: 'chosen__detail',
            text: [info?.fits, state, info && info.price !== null ? lari(info.deal_price ?? info.price) : '']
              .filter(Boolean).join(' · ') })),
        iconButton('close', t('discount.remove', { name: item.name }), {
          onClick: () => {
            entry.line.items.splice(position, 1);
            form.redraw();
          },
        }));
    }));
  }

  function drawSide(form, result) {
    if (!ticketBox) {
      return;
    }
    const preview = result?.view;
    separately = preview?.separately ?? null;
    if (shown === 'chat') {
      mount(ticketBox, result?.message
        ? ['ka', 'en'].map((lang) => h('p', { class: 'bubble', lang, text: result.message[lang] }))
        : h('p', { class: 'field__hint', text: t('bundle.chat_wait') }));
    } else {
      mount(ticketBox, preview && preview.lines.length
        ? ticket({ ...preview, state: preview.published ? preview.state : 'draft' })
        : h('p', { class: 'field__hint', text: t('bundle.preview_empty') }));
    }
    (preview?.lines || []).forEach((line, index) => drawChips(form, index, line));
    if (sumLine) {
      let text = '';
      // Nothing to sum up while a line still has nothing chosen.
      const unfinished = preview?.lines.some((line) => line.reason === 'SERVICE_MISSING'
        || (line.kind !== 'service' && !line.choices.length));
      if (preview && preview.lines.length && !unfinished) {
        if (separately === null) {
          text = t('offers.price_unknown');
        } else {
          text = `${t('offers.separately')}: ${lari(separately)}`;
          if (preview.saves !== null) {
            text += `. ${t('offers.save_amount', { sum: lari(preview.saves) })} (${Math.round(preview.saves / separately * 100)}%)`;
          } else if (preview.price > 0) {
            text += `. ${t('offers.not_cheaper')}`;
          }
        }
      }
      sumLine.textContent = text;
    }
    for (const node of quick) {
      node.disabled = separately === null;
    }
  }

  function draw(form) {
    chips = [];
    const adders = h('div', { class: 'offer-adders' }, ['oil', 'part', 'service'].map((kind) => button(
      t(`bundle.add_${kind}`), {
        small: true, iconName: 'plus',
        onClick: () => {
          values.lines.push({ kind, service_id: null, litres: kind === 'oil' ? '4' : '', label_ka: '',
            label_en: '', items: [] });
          form.redraw();
        },
      })));
    const price = textInput({ inputmode: 'decimal', value: values.price, class: 'input input--price' });
    price.addEventListener('input', () => {
      values.price = price.value;
      form.clear('price');
      form.changed();
    });
    sumLine = h('p', { class: 'offer-sum', role: 'status' });
    quick = QUICK.map((percent) => button(t('bundle.quick', { percent }), {
      small: true, disabled: true,
      onClick: () => {
        if (separately !== null) {
          // Whole lari, the way a shop writes a bundle price.
          values.price = String(Math.max(1, Math.round(separately * (100 - percent) / 100)));
          price.value = values.price;
          form.clear('price');
          form.changed();
        }
      },
    }));
    const cars = limitedInput({
      label: t('bundle.cars'), badge: t('common.optional'), value: values.cars, max: 120,
      hint: t('bundle.cars_hint'),
      onInput: (value) => {
        values.cars = value;
        form.clear('cars');
        form.changed();
      },
    });
    ticketBox = h('div', { class: 'offer-preview' });
    const tabs = segmented({
      label: t('offers.preview'), value: shown,
      options: [{ value: 'ticket', label: t('bundle.preview_ticket') },
        { value: 'chat', label: t('bundle.preview_chat') }],
      onChange: (value) => {
        shown = value;
        drawSide(form, form.result);
      },
    });
    return {
      steps: [
        step(t('bundle.step_inside'),
          h('ol', { class: 'offer-lines' }, values.lines.map((line, index) => lineCard(form, line, index))),
          form.slot('lines'), adders),
        step(t('bundle.step_price'),
          h('div', { class: 'offer-price' },
            form.add('price', field({ label: t('bundle.price'), control: price })),
            h('div', { class: 'offer-quick' }, quick)),
          sumLine),
        step(t('bundle.step_name'),
          h('div', { class: 'offer-pair' }, form.name('ka'), form.name('en')),
          form.add('cars', cars)),
        step(t('bundle.step_when'), form.when()),
      ],
      preview: [tabs.node, ticketBox],
    };
  }

  let current = null;
  const editor = offerForm({
    root, ctx, kind: 'bundles', id, version: view?.version, values, payload,
    draw: (form) => {
      current = form;
      return draw(form);
    },
    onPreview: (result) => drawSide(current, result),
    backHref: '/admin/offers/bundles', backLabel: () => t('offers.back_bundles'),
    title: () => t(id === null ? 'bundle.new_title' : 'bundle.edit_title'), saved,
  });
  return editor;
}
