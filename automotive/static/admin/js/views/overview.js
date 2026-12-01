// Overview: a headline band with the few figures that matter, stock gauges and rankings,
// and for admins the inferred trade and chat reports. Single numbers lead their card, a
// ranking is bars in one hue, a distribution is columns, days are columns or an area.

import { api, isAbort } from '../api.js';
import {
  chartCard, chartEmpty, columnChart, dayColumns, delta, gauge, inlineBar, lineChart, rankedBars,
  sparkline,
} from '../charts.js';
import { h, icon, mount, statusIcon, uid } from '../dom.js';
import {
  dateTime, dayLabel, dayRange, longDate, money, num, percent, qty, relativeTime, toNumber,
} from '../format.js';
import { pick, t } from '../strings.js';
import { band, card, errorState, loadingBlock, notice, skeleton } from '../ui.js';

const DAYS = 30;
const MIN_DAYS = 3; // Fewer days than this is a "collecting" state, not a trend.
const TOP_SELLERS = 5;
// A finished sync is recorded as `partial` by design (it never deactivates products), so
// it is the normal outcome here, not a warning.
const SYNC_KIND = { succeeded: 'good', partial: 'good', failed: 'critical', running: 'pending' };
const SETUP_LINKS = {
  phone: '/admin/content/texts/brand?focus=phone',
  map_url: '/admin/content/texts/brand?focus=map_url',
  address: '/admin/content/texts/brand?focus=address',
  hours: '/admin/content/texts/brand?focus=hours',
  milestones: '/admin/content/texts/story?focus=milestones',
  service_prices: '/admin/content/services',
};

function sum(values) {
  return [...values].reduce((total, value) => total + value, 0);
}

function byDay(rows, field) {
  const map = new Map();
  for (const row of rows || []) {
    map.set(String(row.day), toNumber(row[field]) || 0);
  }
  return map;
}

/** Every day from the first to the last one that any of the maps has. */
function spanOf(...maps) {
  const seen = [...new Set(maps.flatMap((map) => [...map.keys()]))].sort();
  return seen.length ? dayRange(seen[0], seen[seen.length - 1]) : [];
}

/** Units sold against the period before, when the server could compare them. */
function soldChange(report, sold) {
  const before = toNumber(report.previous && report.previous.units);
  return before > 0 ? delta((sold - before) / before) : null;
}

// -- headline band ----------------------------------------------------------------------

function syncStamp(sync) {
  let kind = 'unknown';
  let text = t('sync.unavailable');
  let when = '';
  if (sync && sync.available && !sync.last_finished_at) {
    text = t('sync.never');
  } else if (sync && sync.available) {
    kind = SYNC_KIND[sync.last_status] || 'unknown';
    const label = SYNC_KIND[sync.last_status] ? t(`sync.${sync.last_status}`) : t('sync.unknown');
    text = `${t('tile.last_sync')}: ${relativeTime(sync.last_finished_at)}, ${label}`;
    when = dateTime(sync.last_finished_at);
  }
  return h('p', { class: 'band__stamp', title: when || null }, statusIcon(kind, 16), h('span', { text }));
}

function salesFigure(slot) {
  const figure = { label: t('band.sold') };
  if (slot.status === 'loading') {
    return { ...figure, value: null };
  }
  const report = slot.report;
  if (slot.status === 'error' || !report || !report.available) {
    return { ...figure, value: '-', note: t('trade.unavailable') };
  }
  const sold = byDay(report.sales, 'units');
  const days = spanOf(sold);
  const total = sum(sold.values());
  return {
    ...figure,
    value: num(total),
    extra: days.length >= MIN_DAYS
      ? [sparkline(days.map((day) => sold.get(day) || 0)), soldChange(report, total)] : null,
  };
}

function chatDays(report) {
  const staff = byDay(report && report.staff && report.staff.daily, 'turns');
  const site = byDay(report && report.site && report.site.daily, 'turns');
  return { staff, site, days: spanOf(staff, site) };
}

function chatFigure(slot) {
  const figure = { label: t('band.chats') };
  if (slot.status === 'loading') {
    return { ...figure, value: null };
  }
  const { staff, site, days } = chatDays(slot.report);
  return {
    ...figure,
    value: slot.status === 'error' ? '-' : num(sum(staff.values()) + sum(site.values())),
    extra: days.length >= MIN_DAYS
      ? sparkline(days.map((day) => (staff.get(day) || 0) + (site.get(day) || 0))) : null,
    note: t('band.chats_note'),
  };
}

function headline(overview, admin, sales, chat) {
  const inventory = overview.inventory;
  const figures = inventory.tiles;
  const share = figures.items ? percent(figures.available / figures.items) : '';
  const available = {
    label: t('tile.available'), value: num(figures.available),
    note: share && t('band.of_items', { percent: share, items: num(figures.items) }),
  };
  let list;
  if (admin && inventory.stock_value !== undefined) {
    const unpriced = figures.unpriced ? t('tile.unpriced_note', { count: num(figures.unpriced) }) : '';
    list = [
      {
        label: t('tile.stock_value'), value: money(inventory.stock_value),
        note: [t('band.list_price'), unpriced].filter(Boolean).join('. '),
      },
      available, salesFigure(sales), chatFigure(chat),
    ];
  } else {
    list = [
      available,
      { label: t('tile.in_store'), value: num(figures.in_store), note: t('tile.in_store_note') },
      { label: t('tile.warehouse_only'), value: num(figures.warehouse_only),
        note: t('tile.warehouse_note') },
      { label: t('tile.out_of_stock'), value: num(figures.out_of_stock) },
    ];
  }
  return band(t('overview.title'), {
    meta: [
      syncStamp(overview.sync),
      inventory.observed_at && h('p', { class: 'band__stamp',
        text: t('overview.stock_as_of', { time: dateTime(inventory.observed_at) }) }),
    ],
    figures: list,
  });
}

function setupStrip(codes) {
  const titleId = uid('setup');
  return h('section', { class: 'todo', 'aria-labelledby': titleId },
    h('h2', { class: 'todo__title', id: titleId, text: t('setup.title') }),
    h('ul', { class: 'todo__list' }, codes.filter((code) => SETUP_LINKS[code]).map((code) => (
      h('li', {}, h('a', { class: 'todo__link', href: SETUP_LINKS[code], dataset: { link: '' } },
        h('span', { text: t(`setup.${code}`) }), icon('chevron-right', 16)))))));
}

// -- stock ------------------------------------------------------------------------------

function meter(title, parts, format) {
  const total = sum(parts.map((part) => part.value));
  return h('div', { class: 'meter' },
    h('p', { class: 'meter__title', text: title }),
    gauge(parts, `${title}: ${parts.map((part) => `${part.label} ${format(part.value)}`).join(', ')}`,
      format),
    h('ul', { class: 'meter__legend' }, parts.map((part) => h('li', {},
      h('span', { class: `swatch ${part.key}` }),
      h('strong', { class: 'meter__value', text: format(part.value) }),
      h('span', { class: 'meter__label', text: part.label }),
      total ? h('span', { class: 'meter__share', text: percent(part.value / total, 0) }) : null))));
}

function locationCard(figures, tableMode) {
  const value = (name) => toNumber(figures[name]) || 0;
  const items = [
    { key: 's1', label: t('tile.in_store'), value: value('in_store') },
    { key: 's2', label: t('tile.warehouse_only'), value: value('warehouse_only') },
    { key: 'rest', label: t('tile.out_of_stock'), value: value('out_of_stock') },
  ];
  const units = [
    { key: 's1', label: t('chart.location.store'), value: value('store_units') },
    { key: 's2', label: t('chart.location.warehouse'), value: value('warehouse_units') },
  ];
  const total = value('items');
  const measured = [
    [t('chart.location.items'), items, num],
    [t('chart.location.units_title'), units, qty],
  ];
  return chartCard({
    id: 'location', title: t('chart.location.title'), subtitle: t('chart.location.subtitle'),
    tableMode, wide: true,
    figure: total ? {
      value: percent(value('available') / total),
      unit: t('chart.location.available', { items: num(total) }),
    } : null,
    table: total ? {
      columns: [{ label: t('col.measure') }, { label: t('col.value'), numeric: true }],
      rows: measured.flatMap(([title, parts, format]) => parts.map(
        (part) => [`${title}: ${part.label}`, format(part.value)])),
    } : null,
    draw: (body) => {
      body.appendChild(total
        ? h('div', { class: 'meters' }, measured.map(([title, parts, format]) => meter(title, parts, format)))
        : chartEmpty(t('chart.empty')));
    },
  });
}

/** Server rows to ranked-bar rows: readable labels, the remainder last. */
function ranked(rows, labelOf) {
  const named = rows.map((row) => ({
    label: row.key === '__other__' ? t('common.other') : labelOf(row),
    value: toNumber(row.count) || 0,
    other: row.key === '__other__',
  }));
  return [...named.filter((row) => !row.other), ...named.filter((row) => row.other)];
}

function rankedCard({ id, title, subtitle, rows, total, column, tableMode, note }) {
  const items = (value) => t('tip.items', { count: value });
  const columns = [{ label: column }, { label: t('col.items'), numeric: true }];
  if (total) {
    columns.push({ label: t('common.share'), numeric: true });
  }
  const leader = rows.find((row) => !row.other);
  return chartCard({
    id, title, subtitle, tableMode, note,
    // The card leads with whoever is first: its share, or its count where shares overlap.
    figure: leader ? {
      value: total ? percent(leader.value / total, 0) : num(leader.value),
      unit: t(total ? 'chart.leader' : 'chart.leader_items', { name: leader.label }),
    } : null,
    table: rows.length ? {
      columns,
      rows: rows.map((row) => (total
        ? [row.label, num(row.value), percent(row.value / total)] : [row.label, num(row.value)])),
    } : null,
    draw: (body) => (rows.length
      ? rankedBars(body, { rows, total, unit: items })
      : void body.appendChild(chartEmpty(t('chart.empty')))),
  });
}

function stockCharts(inventory, tableMode) {
  const available = toNumber(inventory.tiles.available) || 0;
  const brands = ranked(inventory.brands || [], (row) => (row.key === '?' ? t('chart.brands.none') : row.key));
  const categories = ranked(inventory.categories || [], (row) => pick(row.label) || row.key);
  const makes = ranked(inventory.makes || [], (row) => row.name || row.key);
  const categorised = categories.reduce((total, row) => total + row.value, 0);
  const bins = (inventory.prices || []).map((bin) => ({
    tick: num(bin.from),
    label: bin.to === null || bin.to === undefined
      ? t('chart.prices.open', { from: num(bin.from) })
      : t('chart.prices.range', { from: num(bin.from), to: num(bin.to) }),
    short: bin.to === null || bin.to === undefined
      ? `${num(bin.from)}+ ₾` : `${num(bin.from)}-${num(bin.to)} ₾`,
    value: toNumber(bin.count) || 0,
  }));
  const priced = bins.reduce((total, bin) => total + bin.value, 0);
  const common = priced ? bins.reduce((best, bin) => (bin.value > best.value ? bin : best)) : null;
  const items = (value) => t('tip.items', { count: value });
  const prices = chartCard({
    id: 'prices', title: t('chart.prices.title'), subtitle: t('chart.prices.subtitle'), tableMode,
    figure: common ? {
      value: common.short,
      unit: t('chart.prices.most', { percent: percent(common.value / priced, 0) }),
    } : null,
    table: priced ? {
      columns: [{ label: t('col.price_range') }, { label: t('col.items'), numeric: true },
        { label: t('common.share'), numeric: true }],
      rows: bins.map((bin) => [bin.label, num(bin.value), percent(bin.value / priced)]),
    } : null,
    draw: (body) => (priced
      ? columnChart(body, {
        bins, total: priced, unit: items, axisLabel: t('chart.prices.axis'), label: t('chart.prices.title'),
      })
      : void body.appendChild(chartEmpty(t('chart.empty')))),
  });
  return [
    locationCard(inventory.tiles, tableMode),
    prices,
    rankedCard({
      id: 'brands', title: t('chart.brands.title'), subtitle: t('chart.brands.subtitle'),
      rows: brands, total: available, column: t('col.brand'), tableMode,
    }),
    rankedCard({
      id: 'categories', title: t('chart.categories.title'),
      subtitle: t('chart.categories.subtitle'),
      note: inventory.uncategorised ? t('chart.categories.note', { count: num(inventory.uncategorised) }) : '',
      rows: categories, total: categorised, column: t('col.category'), tableMode,
    }),
    rankedCard({
      id: 'makes', title: t('chart.makes.title'), subtitle: t('chart.makes.subtitle'),
      note: t('chart.makes.note'), rows: makes, total: 0, column: t('col.make'), tableMode,
    }),
  ];
}

// -- trade ------------------------------------------------------------------------------

function tradeCharts(report, tableMode) {
  if (!report || !report.available) {
    const empty = (id, title, subtitle, wide) => chartCard({
      id, title, subtitle, tableMode, table: null, wide,
      draw: (body) => void body.appendChild(chartEmpty(t('trade.unavailable'))),
    });
    return [empty('trade', t('chart.trade.title'), t('chart.trade.subtitle'), true),
      empty('amount', t('chart.amount.title'), t('chart.amount.subtitle'))];
  }
  const sold = byDay(report.sales, 'units');
  const received = byDay(report.purchases, 'units');
  const amounts = byDay(report.sales, 'amount');
  const days = spanOf(sold, received);
  const soldTotal = sum(sold.values());
  const receivedTotal = sum(received.values());
  const amountTotal = sum(amounts.values());
  const since = report.since ? t('trade.collecting', { date: longDate(report.since) }) : '';
  const enough = days.length >= MIN_DAYS;
  const unitsOf = (value) => `${num(value, 1)} ${t('chart.location.units')}`;

  const trade = chartCard({
    id: 'trade', title: t('chart.trade.title'), subtitle: t('chart.trade.subtitle'), tableMode,
    wide: true,
    figure: enough ? {
      value: num(soldTotal), unit: t('chart.trade.unit'), delta: soldChange(report, soldTotal),
    } : null,
    table: days.length ? {
      columns: [{ label: t('common.day') }, { label: t('series.sold'), numeric: true },
        { label: t('series.received'), numeric: true }],
      rows: days.map((day) => [dayLabel(day, true), num(sold.get(day) || 0, 1), num(received.get(day) || 0, 1)]),
      foot: [t('common.total'), num(soldTotal, 1), num(receivedTotal, 1)],
    } : null,
    draw: (body) => {
      if (!days.length) {
        body.appendChild(chartEmpty(t('trade.empty'), since));
        return null;
      }
      if (!enough) {
        body.appendChild(chartEmpty(t('trade.collecting_text'), since,
          t('trade.sofar_units', { sold: num(soldTotal, 1), received: num(receivedTotal, 1) })));
        return null;
      }
      return dayColumns(body, {
        days,
        mirror: true, // sold rises from the line, received hangs below it
        label: t('chart.trade.title'),
        format: unitsOf,
        series: [
          { key: 's1', name: t('series.sold'), values: days.map((day) => sold.get(day) || 0) },
          { key: 's2', name: t('series.received'), values: days.map((day) => received.get(day) || 0) },
        ],
      });
    },
  });
  const amount = chartCard({
    id: 'amount', title: t('chart.amount.title'), subtitle: t('chart.amount.subtitle'), tableMode,
    figure: enough ? { value: money(amountTotal), unit: t('chart.amount.unit') } : null,
    table: sold.size ? {
      columns: [{ label: t('common.day') }, { label: t('series.amount'), numeric: true }],
      rows: days.map((day) => [dayLabel(day, true), num(amounts.get(day) || 0, 2)]),
      foot: [t('common.total'), num(amountTotal, 2)],
    } : null,
    draw: (body) => {
      if (!sold.size) {
        body.appendChild(chartEmpty(t('trade.empty'), since));
        return null;
      }
      if (!enough) {
        body.appendChild(chartEmpty(t('trade.collecting_text'), since,
          t('trade.sofar_amount', { amount: money(amountTotal) })));
        return null;
      }
      return lineChart(body, {
        days,
        label: t('chart.amount.title'),
        format: (value) => money(value, 2),
        area: true,
        series: [{ key: 's1', name: t('series.amount'), values: days.map((day) => amounts.get(day) || 0) }],
      });
    },
  });
  return [trade, amount];
}

/** The ranked list of what sold most: the first five, the rest on request. */
function bestSellers(report) {
  const rows = (report && report.available && report.best_sellers) || [];
  const titleId = uid('best');
  const max = Math.max(1, ...rows.map((row) => toNumber(row.units) || 0));
  const tbody = h('tbody', {});
  const line = (row, index) => {
    const units = toNumber(row.units) || 0;
    const about = [row.fits, row.brand].filter(Boolean).join(' · ');
    return h('tr', {},
      h('td', { class: 'best__rank', text: String(index + 1) }),
      h('th', { scope: 'row' },
        h('span', { class: 'best__name', text: row.name || about || '?' }),
        row.name && about && h('span', { class: 'best__about', text: about }),
        h('span', { class: 'best__bar' }, inlineBar(units / max))),
      h('td', { class: 'num' }, h('span', { class: 'best__count', text: num(units, 1) })),
      h('td', { class: 'num', text: money(row.amount) }));
  };
  let all = false;
  const more = h('button', { type: 'button', class: 'btn btn--ghost btn--small best__more' });
  const fill = () => {
    mount(tbody, (all ? rows : rows.slice(0, TOP_SELLERS)).map(line));
    mount(more, h('span', { class: 'btn__label',
      text: all ? t('best.fewer') : t('best.all', { count: rows.length }) }));
    more.setAttribute('aria-expanded', String(all));
  };
  more.addEventListener('click', () => {
    all = !all;
    fill();
  });
  fill();
  const body = rows.length ? h('div', { class: 'table-wrap' },
    h('table', { class: 'table table--best' },
      h('caption', { class: 'visually-hidden', text: t('best.title') }),
      h('thead', {}, h('tr', {},
        h('th', { scope: 'col' }, h('span', { class: 'visually-hidden', text: t('best.rank') })),
        h('th', { scope: 'col', text: t('best.item') }),
        h('th', { scope: 'col', class: 'num', text: t('best.units') }),
        h('th', { scope: 'col', class: 'num', text: t('best.amount') }))),
      tbody))
    : chartEmpty(t('best.empty'));
  return h('section', { class: 'card chart', 'aria-labelledby': titleId },
    h('div', { class: 'chart__head' }, h('div', { class: 'chart__titles' },
      h('h3', { class: 'chart__title', id: titleId, text: t('best.title') }),
      h('p', { class: 'chart__subtitle', text: t('best.subtitle') }))),
    body,
    rows.length > TOP_SELLERS && more);
}

// -- chat -------------------------------------------------------------------------------

function chatCharts(report, tableMode) {
  const { staff, site, days } = chatDays(report);
  const staffTotal = sum(staff.values());
  const siteTotal = sum(site.values());
  const turns = chartCard({
    id: 'chat', title: t('chart.chat.title'), subtitle: t('chart.chat.subtitle'), tableMode,
    figure: days.length >= MIN_DAYS
      ? { value: num(staffTotal + siteTotal), unit: t('chart.chat.unit') } : null,
    table: days.length ? {
      columns: [{ label: t('common.day') }, { label: t('series.staff_chat'), numeric: true },
        { label: t('series.site_chat'), numeric: true }],
      rows: days.map((day) => [dayLabel(day, true), num(staff.get(day) || 0), num(site.get(day) || 0)]),
      foot: [t('common.total'), num(staffTotal), num(siteTotal)],
    } : null,
    draw: (body) => {
      if (!days.length) {
        body.appendChild(chartEmpty(t('chat.empty')));
        return null;
      }
      if (days.length < MIN_DAYS) {
        body.appendChild(chartEmpty(t('chat.collecting_text'), null,
          t('chat.sofar', { staff: num(staffTotal), site: num(siteTotal) })));
        return null;
      }
      return dayColumns(body, {
        days,
        label: t('chart.chat.title'),
        format: (value) => num(value),
        series: [
          { key: 's1', name: t('series.staff_chat'), values: days.map((day) => staff.get(day) || 0) },
          { key: 's2', name: t('series.site_chat'), values: days.map((day) => site.get(day) || 0) },
        ],
      });
    },
  });
  // Topics from both chats, merged by key.
  const merged = new Map();
  for (const source of [report && report.staff, report && report.site]) {
    for (const topic of (source && source.topics) || []) {
      const entry = merged.get(topic.key) || { key: topic.key, count: 0, label: topic.label };
      entry.count += toNumber(topic.count) || 0;
      merged.set(topic.key, entry);
    }
  }
  const topicRows = ranked([...merged.values()].sort((a, b) => b.count - a.count),
    (row) => pick(row.label) || row.key);
  const topicTotal = topicRows.reduce((total, row) => total + row.value, 0);
  const leader = topicRows.find((row) => !row.other);
  const topics = chartCard({
    id: 'topics', title: t('chart.topics.title'), subtitle: t('chart.topics.subtitle'), tableMode,
    figure: leader ? {
      value: percent(leader.value / topicTotal, 0), unit: t('chart.leader', { name: leader.label }),
    } : null,
    table: topicRows.length ? {
      columns: [{ label: t('col.topic') }, { label: t('col.turns'), numeric: true },
        { label: t('common.share'), numeric: true }],
      rows: topicRows.map((row) => [row.label, num(row.value), percent(row.value / topicTotal)]),
    } : null,
    draw: (body) => (topicRows.length
      ? rankedBars(body, { rows: topicRows, total: topicTotal, unit: (value) => value })
      : void body.appendChild(chartEmpty(t('chat.empty')))),
  });
  return [turns, topics];
}

// -- view --------------------------------------------------------------------------------

function skeletonCards(count) {
  return Array.from({ length: count }, () => h('div', { class: 'card chart chart--skeleton', 'aria-hidden': 'true' },
    skeleton('title'), skeleton('line'), h('div', { class: 'skel-bars' }, skeleton('bar', 6))));
}

export function mountView(root, ctx) {
  const state = {
    status: 'loading', error: null, overview: null,
    sales: { status: 'loading', report: null, error: null },
    chat: { status: 'loading', report: null, error: null },
    tableMode: new Set(),
  };
  let controller = null;
  let cards = [];

  const disposeCards = () => {
    for (const item of cards) {
      item.dispose();
    }
    cards = [];
  };

  const section = (title, ...children) => {
    const id = uid('sec');
    return h('section', { class: 'block', 'aria-labelledby': id },
      h('h2', { class: 'block__title', id, text: title }), children);
  };

  const reportBlock = (slot, build, reload, count) => {
    if (slot.status === 'loading') {
      return h('div', { class: 'grid grid--2', 'aria-busy': 'true' }, skeletonCards(count));
    }
    if (slot.status === 'error') {
      return card({}, errorState(slot.error, reload));
    }
    return build();
  };

  function draw() {
    disposeCards();
    if (state.status === 'loading') {
      mount(root, band(t('overview.title'), {
        figures: Array.from({ length: 4 }, () => ({ label: '', value: null })),
      }), loadingBlock(h('div', { class: 'grid grid--2' }, skeletonCards(4))));
      return;
    }
    if (state.status === 'error') {
      mount(root, band(t('overview.title'), {}), card({}, errorState(state.error, load)));
      return;
    }
    const { overview } = state;
    const inventory = overview.inventory;
    const notes = [];
    if (!overview.catalog_ready) {
      notes.push(notice('info', t('overview.catalog_loading')));
    } else if (inventory.freshness === 'confirm' || inventory.freshness === 'stale') {
      notes.push(notice(inventory.freshness === 'stale' ? 'critical' : 'warning',
        t(`fresh.${inventory.freshness}`)));
    }
    const stock = stockCharts(inventory, state.tableMode);
    cards.push(...stock);
    const blocks = [
      headline(overview, ctx.isAdmin, state.sales, state.chat), notes,
      ctx.isAdmin && overview.setup && overview.setup.length ? setupStrip(overview.setup) : null,
      section(t('section.stock'), h('div', { class: 'grid grid--2' }, stock.map((item) => item.node))),
    ];
    if (ctx.isAdmin) {
      blocks.push(section(t('section.trade'), reportBlock(state.sales, () => {
        const charts = tradeCharts(state.sales.report, state.tableMode);
        cards.push(...charts);
        return h('div', { class: 'grid grid--2' }, charts.map((item) => item.node),
          bestSellers(state.sales.report));
      }, loadSales, 2)));
      blocks.push(section(t('section.chat'), reportBlock(state.chat, () => {
        const charts = chatCharts(state.chat.report, state.tableMode);
        cards.push(...charts);
        return h('div', { class: 'grid grid--2' }, charts.map((item) => item.node));
      }, loadChat, 2)));
    }
    mount(root, blocks);
  }

  async function loadReport(slot, fetcher) {
    slot.status = 'loading';
    slot.error = null;
    try {
      slot.report = await fetcher(controller.signal);
      slot.status = 'ready';
    } catch (error) {
      if (isAbort(error)) {
        return;
      }
      slot.error = error;
      slot.status = 'error';
    }
    if (state.status === 'ready') {
      draw();
    }
  }

  function loadSales() {
    const pending = loadReport(state.sales, (signal) => api.sales(DAYS, signal));
    draw();
    return pending;
  }

  function loadChat() {
    const pending = loadReport(state.chat, (signal) => api.chat(DAYS, signal));
    draw();
    return pending;
  }

  async function load() {
    if (controller) {
      controller.abort();
    }
    controller = new AbortController();
    state.status = 'loading';
    state.error = null;
    draw();
    if (ctx.isAdmin) {
      loadReport(state.sales, (signal) => api.sales(DAYS, signal));
      loadReport(state.chat, (signal) => api.chat(DAYS, signal));
    }
    try {
      state.overview = await api.overview(controller.signal);
      state.status = 'ready';
    } catch (error) {
      if (isAbort(error)) {
        return;
      }
      state.error = error;
      state.status = 'error';
    }
    draw();
  }

  load();
  return {
    redraw: draw,
    destroy() {
      if (controller) {
        controller.abort();
      }
      disposeCards();
    },
  };
}
