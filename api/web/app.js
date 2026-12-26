'use strict';

// Everything shown here is computed by GET /api/v1/funding/spreads. This file
// filters by name, sorts, and draws. Text from the API goes in as textContent.

const PAGE = 100;
const REFRESH_MS = 60_000;
const RETRY_MS = 10_000;
const NAMES = {
  apex: 'ApeX', bingx: 'BingX', coinw: 'CoinW', dydx: 'dYdX', edgex: 'edgeX',
  htx: 'HTX', kucoin: 'KuCoin', mexc: 'MEXC', okx: 'OKX',
};

const $ = (id) => document.getElementById(id);
const params = new URLSearchParams(location.search);
const state = {
  report: null,
  query: params.get('q') ?? '',
  sort: params.get('sort') ?? 'spread_8h',
  ascending: params.get('order') === 'asc',
  dexToCex: params.get('dex') === '1',
  venues: params.has('venues') ? params.get('venues').split(',').filter(Boolean) : null, // null: all of them
  known: [],
  open: new Set(),
  shown: PAGE,
  request: 0,
  timer: 0,
};

const venueName = (id) => NAMES[id] ?? id.charAt(0).toUpperCase() + id.slice(1);
const coinName = (symbol) => symbol.replace(/USDT$/, '') || symbol;
const count = new Intl.NumberFormat('en');
const time = new Intl.DateTimeFormat('en', { hour: '2-digit', minute: '2-digit', hourCycle: 'h23' });

/** A signed number with a real minus sign. */
function number(value, digits) {
  const text = Math.abs(value).toFixed(digits);
  return value < 0 && Number(text) !== 0 ? `−${text}` : text;
}
const percent = (fraction, digits = 4) => number(fraction * 100, digits);

function price(value) {
  return new Intl.NumberFormat('en', { maximumSignificantDigits: 6 }).format(value);
}

/** Known fees and no payback means the average spread pays nothing. */
function payback(item) {
  const value = item.hours_to_cover_fees;
  if (value === null) return absent(item.round_trip_fee === null ? 'fee unknown' : 'never');
  if (value > 999) return '>999';
  return value < 10 ? value.toFixed(1) : String(Math.round(value));
}

function ago(date) {
  const minutes = Math.max(0, Math.round((Date.now() - date) / 60_000));
  if (minutes < 1) return 'just now';
  return minutes < 90 ? `${minutes} min ago` : `${Math.round(minutes / 60)} h ago`;
}

function make(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

/** A value that is not there, said in words: a dash reads as a zero. */
const absent = (words) => make('span', 'absent', words);
const orAbsent = (value, words, show) => (value === null ? absent(words) : show(value));

/** Set only what changed, so that a screen reader is not told the same twice. */
function say(id, text) {
  if ($(id).textContent !== text) $(id).textContent = text;
}

// -- Drawing ------------------------------------------------------------

function drawLeg(cell, venue) {
  const top = make('span', 'venue');
  const name = make('span', 'venue-name', venueName(venue.exchange));
  name.translate = false;
  top.append(name, make('span', 'rate', percent(venue.rate_8h)));
  cell.append(top, make('small', '', `${venue.is_dex ? 'DEX' : 'CEX'}, every ${venue.interval_hours} h`));
}

/** One dot per venue between the lowest rate and the highest, zero marked. */
function drawStrip(strip, item) {
  const venues = item.venues.filter((v) => v.same_price);
  const low = venues[0].rate_8h;
  const high = venues[venues.length - 1].rate_8h;
  const place = (rate) => `${high === low ? 50 : ((rate - low) / (high - low)) * 100}%`;
  strip.setAttribute('aria-label', `${venues.length} venues from ${percent(low)} to ${percent(high)} percent`);
  if (low < 0 && high > 0) {
    const zero = make('i', 'zero');
    zero.style.left = place(0);
    zero.title = 'Zero funding';
    strip.append(zero);
  }
  // The two legs go last so that no other dot covers them.
  const isLeg = (v) => v.exchange === item.long_exchange || v.exchange === item.short_exchange;
  for (const venue of [...venues.filter((v) => !isLeg(v)), ...venues.filter(isLeg)]) {
    const dot = make('i', 'dot');
    if (venue.exchange === item.long_exchange) dot.classList.add('is-long');
    if (venue.exchange === item.short_exchange) dot.classList.add('is-short');
    dot.style.left = place(venue.rate_8h);
    dot.title = `${venueName(venue.exchange)} ${percent(venue.rate_8h)}%`;
    strip.append(dot);
  }
}

function drawVenues(item) {
  const row = make('tr', 'venues-row');
  row.setAttribute('role', 'row');
  const cell = make('td');
  cell.setAttribute('role', 'cell');
  cell.colSpan = 8;
  const table = make('table', 'venues');
  table.append(make('caption', '', `${coinName(item.symbol)} on every venue, lowest rate first`));
  const head = table.createTHead().insertRow();
  for (const [title, cls] of [
    ['Venue', ''], ['Rate, % per 8 h', 'num'], ['Average, % per 8 h', 'num'], ['Paid every', 'num'],
    ['Price', 'num'], ['Taker fee, %', 'num'], ['Sampled, your time', 'num'],
  ]) {
    const th = make('th', cls, title);
    th.scope = 'col';
    head.append(th);
  }
  const body = table.createTBody();
  for (const v of item.venues) {
    const line = body.insertRow();
    const role = v.exchange === item.long_exchange ? 'long' : v.exchange === item.short_exchange ? 'short' : '';
    const name = make('th', role);
    name.scope = 'row';
    name.append(make('span', 'venue-name', venueName(v.exchange)));
    const note = !v.same_price ? 'skipped, price too far off' : role;
    if (note) name.append(' ', make('small', '', note));
    line.append(name);
    for (const value of [
      percent(v.rate_8h),
      percent(v.avg_rate_8h),
      `${v.interval_hours} h`,
      orAbsent(v.price, 'no price', price),
      orAbsent(v.taker_fee, 'unknown', (fee) => percent(fee, 3)),
      time.format(new Date(v.timestamp)),
    ]) {
      const td = make('td', 'num');
      td.append(value);
      line.append(td);
    }
  }
  const scroller = make('div', 'scroll');
  scroller.append(table);
  cell.append(scroller);
  row.append(cell);
  return row;
}

function drawRow(item) {
  const row = $('row').content.firstElementChild.cloneNode(true);
  const toggle = row.querySelector('.toggle');
  const open = state.open.has(item.symbol);
  const bySide = (id) => item.venues.find((v) => v.exchange === id);
  row.querySelector('.name').textContent = coinName(item.symbol);
  row.querySelector('.count').textContent = `${item.venues.length} venues`;
  drawLeg(row.querySelector('.long'), bySide(item.long_exchange));
  drawLeg(row.querySelector('.short'), bySide(item.short_exchange));
  drawStrip(row.querySelector('.strip'), item);
  row.querySelector('.spread').textContent = percent(item.spread_8h);
  row.querySelector('.average').textContent = percent(item.avg_spread_8h);
  row.querySelector('.cover').append(payback(item));
  row.querySelector('.gap').append(orAbsent(item.price_gap, 'no price', (gap) => percent(gap, 2)));
  toggle.setAttribute('aria-expanded', String(open));
  toggle.addEventListener('click', () => {
    if (state.open.delete(item.symbol)) {
      row.nextElementSibling.remove();
    } else {
      state.open.add(item.symbol);
      row.after(drawVenues(item));
    }
    toggle.setAttribute('aria-expanded', String(state.open.has(item.symbol)));
  });
  return open ? [row, drawVenues(item)] : [row];
}

function visibleItems() {
  const wanted = state.query.trim().toUpperCase();
  const items = state.report.items.filter((item) => item.symbol.includes(wanted));
  const sign = state.ascending ? 1 : -1;
  // An unknown value goes last in both directions.
  return items.sort((a, b) => {
    const [x, y] = [a[state.sort], b[state.sort]];
    if (x === null || y === null) return (x === null) - (y === null);
    return sign * (x - y) || a.symbol.localeCompare(b.symbol);
  });
}

function drawTable() {
  const items = visibleItems();
  const focused = document.activeElement?.closest?.('.row')?.querySelector('.name')?.textContent;
  $('rows').replaceChildren(...items.slice(0, state.shown).flatMap(drawRow));
  if (focused) {
    // A refresh rebuilds the rows; leave the keyboard where it was.
    for (const name of $('rows').querySelectorAll('.name')) {
      if (name.textContent === focused) name.closest('button').focus({ preventScroll: true });
    }
  }
  for (const th of document.querySelectorAll('th[data-sort]')) {
    if (th.dataset.sort === state.sort) th.setAttribute('aria-sort', state.ascending ? 'ascending' : 'descending');
    else th.removeAttribute('aria-sort');
  }
  const left = items.length - state.shown;
  $('more').hidden = left <= 0;
  $('more').textContent = `Show ${Math.min(PAGE, left)} more of ${count.format(left)}`;
  $('spreads').hidden = items.length === 0;
  drawStatus(items.length);
  return items.length;
}

function drawStatus(matches) {
  const { report } = state;
  const updated = new Date(report.updated_at);
  const coins = matches === report.total ? '' : `${count.format(matches)} of `;
  say('status', `${coins}${count.format(report.total)} coins across ${state.venues?.length ?? report.exchanges.length} venues.`);
  say('freshness',
    `Rates sampled at ${time.format(updated)} your time, ${ago(updated)}. ` +
    'The page updates itself: new rates every 15 minutes, new prices every minute.');

  const covered = Math.min(72, report.history_hours);
  $('average-window').textContent = `% per 8 h, last ${covered < 10 ? covered.toFixed(1) : Math.round(covered)} h`;
  const needed = report.required_history_hours;
  const waiting = needed !== null && report.history_hours < needed;
  $('history').hidden = !waiting;
  if (waiting) {
    $('history-bar').value = report.history_hours / needed;
    $('history-text').textContent =
      `${report.history_hours.toFixed(1)} h of rate history collected. ` +
      `The engine opens nothing until it has ${needed} h.`;
  }

  say('left-out',
    `${count.format(report.stale_rates)} rates older than 45 minutes: delisted markets and venues that stopped answering. ` +
    `On ${count.format(report.price_mismatches)} coins some venues are more than 5% apart in price, and those were not paired.`);
}

function drawVenuePicker() {
  const list = $('venue-list');
  if (list.childElementCount !== state.known.length) {
    list.replaceChildren(...state.known.map((id) => {
      const label = make('label', 'check');
      const box = make('input');
      box.type = 'checkbox';
      box.name = 'venue';
      box.value = id;
      label.append(box, ` ${venueName(id)}`);
      return label;
    }));
  }
  for (const box of list.querySelectorAll('input')) box.checked = state.venues === null || state.venues.includes(box.value);
  $('venues-count').textContent =
    state.venues === null ? `all ${state.known.length}` : `${state.venues.length} of ${state.known.length}`;
}

/** Say what is wrong and what to do about it, in place of the table. */
function showMessage(title, text, action) {
  $('message').hidden = false;
  $('message-title').textContent = title;
  $('message-text').textContent = text;
  $('message-action').hidden = !action;
  if (action) {
    $('message-action').textContent = action.label;
    $('message-action').onclick = action.run;
  }
}

function draw() {
  const { report } = state;
  $('message').hidden = true;
  drawVenuePicker();
  if (report.updated_at === null) {
    $('spreads').hidden = true;
    $('more').hidden = true;
    $('history').hidden = true;
    say('status', 'No current rates.');
    say('freshness', '');
    if (report.stale_rates > 0) {
      showMessage(
        'The daemon has stopped collecting',
        'The newest funding rate is more than 45 minutes old. The log of the daemon container says why.',
      );
    } else showWaiting();
    return;
  }
  if (drawTable() > 0) return;
  if (state.query.trim() && report.total > 0) {
    showMessage(`No coin matches "${state.query.trim()}"`, 'The search looks at coin tickers, for example ETH or DOGE.', {
      label: 'Clear the search',
      run: () => { $('search').value = state.query = ''; changed(); },
    });
  } else {
    showMessage('No pair to compare', 'A spread needs the same coin on two of the selected venues.', {
      label: 'Compare all venues',
      run: allVenues,
    });
  }
}

function showWaiting() {
  say('status', 'Waiting for the first sample.');
  say('freshness', '');
  showMessage(
    'No funding rates yet',
    'The daemon writes its first sample a minute or two after it starts. This page checks every 10 seconds.',
  );
}

// -- Loading ------------------------------------------------------------

async function load() {
  clearTimeout(state.timer);
  const request = ++state.request;
  const query = new URLSearchParams();
  if (state.dexToCex) query.set('dex_to_cex_only', 'true');
  for (const id of state.venues ?? []) query.append('exchanges', id);
  let delay = REFRESH_MS;
  try {
    const response = await fetch(`/api/v1/funding/spreads?${query}`);
    if (request !== state.request) return; // a newer filter is already on its way
    if (response.status === 503) {
      if (state.report === null) showWaiting();
      delay = RETRY_MS;
    } else if (!response.ok) {
      throw new Error(`HTTP ${response.status}`);
    } else {
      const report = await response.json();
      if (request !== state.request) return;
      state.report = report;
      state.known = [...new Set([...state.known, ...report.exchanges])].sort();
      draw();
      if (report.updated_at === null) delay = RETRY_MS;
    }
  } catch (error) {
    if (request !== state.request) return;
    delay = RETRY_MS;
    if (state.report?.updated_at) {
      say('status', 'The dashboard is not answering.');
      say('freshness', `These rates are from ${time.format(new Date(state.report.updated_at))} your time. Trying again every 10 seconds.`);
    } else {
      say('status', 'The dashboard is not answering.');
      say('freshness', '');
      showMessage('Cannot load the rates', `Check that the dashboard container is running. ${error.message}. Trying again every 10 seconds.`);
    }
  }
  state.timer = setTimeout(load, delay);
}

// -- Hints --------------------------------------------------------------

/** Each column header gets the text of its entry in "How to read this". */
function addHints() {
  for (const th of document.querySelectorAll('th[data-hint]')) {
    const about = $(th.dataset.hint);
    const hint = make('div', 'hint');
    hint.append(...about.cloneNode(true).childNodes);
    // The entry itself describes the header; the copy is for the eye only.
    hint.setAttribute('aria-hidden', 'true');
    th.querySelector('button').setAttribute('aria-describedby', about.id);
    th.append(hint);
    for (const event of ['pointerenter', 'focusin']) th.addEventListener(event, () => th.classList.remove('dismissed'));
  }
  document.addEventListener('keydown', (event) => {
    if (event.key !== 'Escape') return;
    for (const th of document.querySelectorAll('th[data-hint]')) th.classList.add('dismissed');
  });
}

// -- Controls -----------------------------------------------------------

function saveToUrl() {
  const query = new URLSearchParams();
  if (state.query.trim()) query.set('q', state.query.trim());
  if (state.sort !== 'spread_8h') query.set('sort', state.sort);
  if (state.ascending) query.set('order', 'asc');
  if (state.dexToCex) query.set('dex', '1');
  if (state.venues !== null) query.set('venues', state.venues.join(','));
  history.replaceState(null, '', query.size ? `?${query}` : location.pathname);
}

function changed({ reload = false } = {}) {
  state.shown = PAGE;
  saveToUrl();
  if (reload) load();
  else if (state.report) draw();
}

function allVenues() {
  state.venues = null;
  changed({ reload: true });
}

$('filters').addEventListener('submit', (event) => event.preventDefault());
$('search').addEventListener('input', (event) => { state.query = event.target.value; changed(); });
$('dex').addEventListener('change', (event) => { state.dexToCex = event.target.checked; changed({ reload: true }); });
$('venues-all').addEventListener('click', allVenues);
$('venue-list').addEventListener('change', () => {
  const picked = [...$('venue-list').querySelectorAll('input:checked')].map((box) => box.value);
  state.venues = picked.length === state.known.length ? null : picked;
  $('venues-count').textContent = `${picked.length} of ${state.known.length}`;
  // One venue has nothing to be compared with; wait for the second.
  if (picked.length >= 2) changed({ reload: true });
});
$('more').addEventListener('click', () => { state.shown += PAGE; drawTable(); });
for (const th of document.querySelectorAll('th[data-sort]')) {
  th.querySelector('button').addEventListener('click', () => {
    const same = state.sort === th.dataset.sort;
    state.sort = th.dataset.sort;
    // Fast payback first; for every other column, largest first.
    state.ascending = same ? !state.ascending : state.sort === 'hours_to_cover_fees';
    changed();
  });
}
document.addEventListener('visibilitychange', () => { if (!document.hidden) load(); });

if (!document.querySelector(`th[data-sort="${CSS.escape(state.sort)}"]`)) state.sort = 'spread_8h';
addHints();
$('search').value = state.query;
$('dex').checked = state.dexToCex;
load();
