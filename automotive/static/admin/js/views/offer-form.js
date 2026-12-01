// What the bundle and discount editors share: the page frame with its live preview, the name,
// dates and switch fields, field errors, saving with its conflicts, and the unsaved-changes guard.

import { ApiError, api, isAbort } from '../api.js';
import { h, icon, mount } from '../dom.js';
import { fieldMessage, limitedInput } from '../forms.js';
import { t } from '../strings.js';
import { busy, button, field, notice, switchControl, textInput, toast, toastError } from '../ui.js';

const WAIT = 350;

/** What was typed as a number: '' when empty, the text itself when it is not one (the server
 * then says so on that field). */
export function typed(value) {
  const text = String(value ?? '').trim().replace(',', '.');
  if (!text) {
    return '';
  }
  return /^\d{1,7}(\.\d{1,2})?$/.test(text) ? Number(text) : text;
}

/**
 * options: root, ctx, kind ('bundles' | 'discounts'), id (null for a new one), version,
 * values (edited in place), payload(values), draw(form) -> {steps, preview}, onPreview(result),
 * backHref, backLabel, title(), saved() (reload the list and go back).
 */
export function offerForm(options) {
  const { root, ctx, kind, values } = options;
  const original = JSON.stringify(values);
  let errors = {};
  let controls = new Map();
  let alive = true;
  let done = false;
  let conflict = false;
  let timer = 0;
  let controller = null;
  let result = null;

  const dirty = () => !done && JSON.stringify(values) !== original;
  ctx.setGuard(dirty);

  const form = {
    values,
    get result() {
      return result;
    },
    /** Register a control under the server's field path, so its error lands on it. */
    add(path, control) {
      controls.set(path, control);
      control.setError(errors[path] ? fieldMessage(errors[path]) : '');
      return control.node;
    },
    /** A place for the errors of a path that has no single input. */
    slot(path) {
      const node = h('p', { class: 'field__error', hidden: true }, h('span', {}));
      controls.set(path, {
        node,
        setError(message) {
          node.hidden = !message;
          node.firstChild.textContent = message || '';
        },
      });
      controls.get(path).setError(errors[path] ? fieldMessage(errors[path]) : '');
      return node;
    },
    clear(path) {
      if (errors[path]) {
        delete errors[path];
        controls.get(path)?.setError('');
      }
    },
    /** A value changed: ask the server how the offer now looks. */
    changed() {
      window.clearTimeout(timer);
      timer = window.setTimeout(preview, WAIT);
    },
    /** The set of fields changed (a line or a row added or removed): draw again. */
    redraw() {
      errors = {};
      draw();
      form.changed();
    },
    name(lang) {
      const key = `title_${lang}`;
      const control = limitedInput({
        label: t('offers.name'), badge: t(`common.${lang}`), lang, value: values[key], max: 60,
        required: true, hint: lang === 'ka' ? t('offers.name_hint') : null,
        onInput: (value) => {
          values[key] = value;
          form.clear(key);
          form.changed();
        },
      });
      return form.add(key, control);
    },
    when() {
      const day = (key, label) => {
        const input = textInput({ type: 'date', value: values[key] });
        input.addEventListener('input', () => {
          values[key] = input.value;
          form.clear(key);
          form.changed();
        });
        return form.add(key, field({ label, control: input }));
      };
      const published = switchControl({
        checked: values.is_published, label: t('offers.publish'),
        onChange: (checked) => {
          values.is_published = checked;
          form.changed();
        },
      });
      return [
        h('div', { class: 'offer-dates' }, day('starts_on', t('offers.starts_on')),
          day('ends_on', t('offers.ends_on'))),
        h('p', { class: 'field__hint', text: t('offers.dates_hint') }),
        h('div', { class: 'field field--switch' }, published.node),
      ];
    },
  };

  function showErrors(focus) {
    let first = null;
    for (const [path, control] of controls) {
      // A row's own error (items.0.price) lands on the row; one without a control of its own
      // is shown by the nearest slot above it.
      const code = errors[path] || Object.entries(errors).find(([key]) => key.startsWith(`${path}.`)
        && !controls.has(key))?.[1];
      control.setError(code ? fieldMessage(code) : '');
      if (code && !first) {
        first = control;
      }
    }
    if (focus && first) {
      (first.input || first.node).scrollIntoView({ block: 'center' });
      first.input?.focus({ preventScroll: true });
    }
  }

  async function preview() {
    if (controller) {
      controller.abort();
    }
    controller = new AbortController();
    try {
      const next = await api.previewOffer(kind, options.payload(values), controller.signal);
      if (alive) {
        result = next;
        options.onPreview(next);
      }
    } catch (error) {
      if (alive && !isAbort(error) && !(error instanceof ApiError && error.status === 422)) {
        toastError(error);
      }
    }
  }

  async function save(submit) {
    errors = {};
    showErrors(false);
    const restore = busy(submit, t('common.saving'));
    try {
      const payload = options.payload(values);
      if (options.id === null) {
        await api.createOffer(kind, payload);
      } else {
        await api.updateOffer(kind, options.id, { ...payload, version: options.version });
      }
      done = true;
      toast(t('offers.saved'));
      options.saved();
    } catch (error) {
      restore();
      if (!alive) {
        return;
      }
      if (error instanceof ApiError && error.code === 'INVALID_FIELDS') {
        errors = { ...error.fields };
        showErrors(true);
        toastError(error);
      } else if (error instanceof ApiError && error.code === 'VERSION_CONFLICT') {
        conflict = true;
        draw();
      } else {
        toastError(error);
      }
    }
  }

  function draw() {
    controls = new Map();
    const { steps, preview: side } = options.draw(form);
    const submit = button(t('common.save'), { variant: 'primary', type: 'submit' });
    const node = h('form', { class: 'offer-editor', novalidate: true },
      h('div', { class: 'offer-editor__steps' },
        conflict && notice('critical', t('offers.conflict')),
        steps,
        h('div', { class: 'offer-save' },
          h('a', { class: 'btn btn--ghost', href: options.backHref, dataset: { link: '' } },
            h('span', { class: 'btn__label', text: t('common.cancel') })),
          submit)),
      h('aside', { class: 'offer-editor__side', 'aria-label': t('offers.preview') }, side));
    node.addEventListener('submit', (event) => {
      event.preventDefault();
      save(submit);
    });
    mount(root,
      h('a', { class: 'texts__back texts__back--always', href: options.backHref, dataset: { link: '' } },
        icon('chevron-left', 18), h('span', { text: options.backLabel() })),
      h('h2', { class: 'texts-form__title offer-editor__title', tabindex: '-1', text: options.title() }),
      node);
    showErrors(false);
    if (result) {
      options.onPreview(result);
    }
  }

  draw();
  preview();
  return {
    redraw: draw,
    destroy() {
      alive = false;
      window.clearTimeout(timer);
      controller?.abort();
    },
  };
}

/** One step of an editor: a card with its heading. */
export function step(title, ...children) {
  return h('section', { class: 'card offer-step' }, h('h3', { class: 'offer-step__title', text: title }),
    children);
}
