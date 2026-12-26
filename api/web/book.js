// The book of one simulated engine, from /api/v1/bots/{mode}/. Every figure in
// USD comes from the API; this file adds signs and shares of the start.

import {
  $, absent, addHints, amount, cell, chosenEngine, closedBecause, coinName, count, engineState, engineTrouble, expandable, make,
  number, orAbsent, price, read, redraw, say, share, showMessage, signed, startRow, statementLine, time, venueName,
} from './common.js';

const PAGE = 50;
const REFRESH_MS = 60_000;
const RETRY_MS = 10_000;
const MAX_TRADES = 1000; // the API's own limit
const day = new Intl.DateTimeFormat('en-GB', { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' });
const date = new Intl.DateTimeFormat('en-GB', { day: 'numeric', month: 'short', year: 'numeric' });
const whole = new Intl.NumberFormat('en', { maximumFractionDigits: 0 });
const state = { shown: PAGE, open: new Set(), updated: null, timer: 0, request: 0 };

function held(hours) {
  if (hours < 1) return `${Math.max(0, Math.round(hours * 60))} min`;
  return hours < 48 ? `${Math.round(hours)} h` : `${(hours / 24).toFixed(1)} days`;
}

// -- Drawing ------------------------------------------------------------

function drawLeg(row, side, venue, from, to) {
  const name = make('span', 'venue-name', venueName(venue));
  name.translate = false;
  const prices = make('small');
  prices.append(orAbsent(from, 'no price', price), ' -> ', orAbsent(to, 'no price', price));
  cell(row, `leg ${side}`, '', name, prices);
}

function drawResult(row, value, start) {
  const td = cell(row, 'num result', '', orAbsent(value, 'no price', signed));
  if (start && value !== null) td.append(make('small', '', share(value, start)));
}

/** What `/positions/open` says about each leg, under one set of names. */
const bothLegs = (position) => [
  {
    side: 'long', venue: position.long_exchange, quantity: position.long_leg_quantity, size: position.long_leg_notional_usd,
    move: position.long_leg_pnl_usd, read: position.long_price_updated_at,
    interval: position.long_funding_interval_hours, next: position.long_next_funding_at,
    depth: position.long_book_depth_usd, gap: position.long_book_spread_pct, suspect: position.long_mark_suspect,
  },
  {
    side: 'short', venue: position.short_exchange, quantity: position.short_leg_quantity, size: position.short_leg_notional_usd,
    move: position.short_leg_pnl_usd, read: position.short_price_updated_at,
    interval: position.short_funding_interval_hours, next: position.short_next_funding_at,
    depth: position.short_book_depth_usd, gap: position.short_book_spread_pct, suspect: position.short_mark_suspect,
  },
];

const moment = (value) => day.format(new Date(value));
const LEG_LINES = [
  ['Size, coins', (leg) => orAbsent(leg.quantity, 'not filled', (coins) => price(Math.abs(coins)))],
  ['Size at entry, USD', (leg) => orAbsent(leg.size, 'not filled', amount)],
  ['Price move, USD', (leg) => orAbsent(leg.move, 'no price', signed)],
  ['Price read at', (leg) => orAbsent(leg.read, 'no price', moment)],
  ['Funding paid every', (leg) => orAbsent(leg.interval, 'unknown', (hours) => `${hours} h`)],
  ['Next funding at', (leg) => orAbsent(leg.next, 'unknown', moment)],
  // Nobody has looked at a book that is not judged; a zero in a judged one is a fact.
  ['Order book within 1%, USD', (leg) => (leg.suspect === null ? absent('not measured') : orAbsent(leg.depth, 'not measured', (usd) => (usd > 0 ? whole.format(usd) : 'empty')))],
  ['From bid to ask, %', (leg) => orAbsent(leg.gap, 'not measured', (gap) => number(gap, 2))],
];

function drawDetails(position) {
  const legs = bothLegs(position);
  const table = make('table', 'legs');
  const head = table.createTHead().insertRow();
  head.append(make('td'));
  for (const leg of legs) {
    const th = make('th', `num ${leg.side}`);
    th.scope = 'col';
    const name = make('span', 'venue-name', venueName(leg.venue));
    name.translate = false;
    th.append(name);
    head.append(th);
  }
  const body = table.createTBody();
  for (const [title, show] of LEG_LINES) {
    const line = body.insertRow();
    const th = make('th', '', title);
    th.scope = 'row';
    line.append(th);
    for (const leg of legs) {
      const td = make('td', 'num');
      td.append(show(leg));
      line.append(td);
    }
  }
  const row = make('tr', 'details');
  row.setAttribute('role', 'row');
  const td = cell(row, '', '');
  td.colSpan = 9;
  if (position.basis_bps !== null) {
    const gap = number(Math.abs(position.basis_bps) / 100, 2);
    td.append(make('p', '', gap === '0.00'
      ? 'At entry both prices were the same.'
      : `At entry the long side was ${gap}% ${position.basis_bps > 0 ? 'more expensive' : 'cheaper'} than the short side.`));
  }
  td.append(table);
  return row;
}

function drawOpen(position, start) {
  const opened = position.opened_at === null ? null : new Date(position.opened_at);
  const note = position.state === 'open' ? `opened ${day.format(opened)}` : `order ${position.state}`;
  const row = startRow(coinName(position.symbol), note);
  drawLeg(row, 'long', position.long_exchange, position.long_leg_price, position.long_current_price);
  drawLeg(row, 'short', position.short_exchange, position.short_leg_price, position.short_current_price);
  cell(row, 'num', 'Held', opened === null ? absent('not yet') : held((Date.now() - opened) / 3_600_000));
  const move = cell(row, 'num', 'Price move', orAbsent(position.basis_pnl_usd, 'no price', signed));
  if (position.long_mark_suspect || position.short_mark_suspect) move.append(make('small', '', 'thin order book'));
  cell(row, 'num', 'Funding', signed(position.funding_received_usd));
  cell(row, 'num', 'Fees', signed(-position.total_fees_usd));
  drawResult(row, position.unrealized_pnl_usd, start);
  const next = [position.long_next_funding_at, position.short_next_funding_at].filter(Boolean).sort()[0];
  cell(row, 'num', 'Next funding', next ? time.format(new Date(next)) : absent('unknown'));
  return expandable(row, position.id, state.open, () => drawDetails(position));
}

function drawClosed(trade, start) {
  const row = startRow(coinName(trade.symbol), `closed ${day.format(new Date(trade.closed_at))}`);
  drawLeg(row, 'long', trade.long_exchange, trade.long_entry_price, trade.long_exit_price);
  drawLeg(row, 'short', trade.short_exchange, trade.short_entry_price, trade.short_exit_price);
  cell(row, 'num', 'Held', held(trade.duration_hours));
  cell(row, 'num', 'Price move', signed(trade.basis_pnl_usd));
  cell(row, 'num', 'Funding', signed(trade.funding_received_usd));
  cell(row, 'num', 'Fees', signed(-trade.total_fees_usd));
  drawResult(row, trade.realized_pnl_usd, start);
  cell(row, 'why', 'Closed because', closedBecause(trade.close_reason));
  return row;
}

function drawVenue(venue) {
  const row = startRow(venueName(venue.venue), '');
  cell(row, 'num', 'At the start', amount(Number(venue.seed_usd)));
  cell(row, 'num', 'Booked here', signed(Number(venue.realised_usd)));
  cell(row, 'num', 'Transfers', signed(Number(venue.transferred_usd)));
  cell(row, 'num now', '', amount(Number(venue.equity_usd)));
  cell(row, 'num', 'In positions', amount(Number(venue.used_margin_usd)));
  cell(row, 'num', 'Free', amount(Number(venue.free_margin_usd)));
  return row;
}

function drawStatement(capital, positions, start) {
  $('booked').replaceChildren(
    statementLine('Price move, closed positions', Number(capital.price_usd), start),
    statementLine('Funding, open and closed positions', Number(capital.funding_usd), start),
    statementLine('Trading fees', -Number(capital.fees_usd), start),
    statementLine('Fees of transfers between venues', -Number(capital.transfer_cost_usd), start),
    statementLine('Booked', Number(capital.result_usd), start, 'sum'),
  );
  $('unbooked').replaceChildren(
    statementLine(`Price move, open positions${leftOut(positions)}`, positions.open_price_pnl_usd, start),
  );
  const moving = Number(capital.in_transit_usd);
  $('result-lead').textContent =
    `Started with ${whole.format(start)} USD on ${date.format(new Date(capital.epoch))}. ` +
    `Now ${whole.format(Number(capital.total_equity_usd) + moving)} USD` +
    (moving > 0 ? `, of which ${whole.format(moving)} is on its way between venues.` : '.');
}

const leftOut = (positions) => (positions.unpriced ? `, ${positions.unpriced} without a price left out` : '');

/** The engine keeps no balances of its own: what is left is the sum of the closed positions. */
function drawTotals(totals, positions, start) {
  $('booked').replaceChildren(
    statementLine('Price move', totals.basis_pnl_usd, start),
    statementLine('Funding', totals.funding_pnl_usd, start),
    statementLine('Trading fees', -totals.fees_usd, start),
    statementLine('Closed positions', totals.realized_pnl_usd, start, 'sum'),
  );
  const open = positions.items.reduce((sum, position) => sum + (position.unrealized_pnl_usd ?? 0), 0);
  $('unbooked').replaceChildren(statementLine(`Open positions so far${leftOut(positions)}`, open, start));
  $('result-lead').textContent = `All closed positions: ${count.format(totals.trade_count)}. ` +
    'Transfers between venues and entries that failed have costs of their own, and those are not in it. ' +
    (start ? `The config sets the capital at ${whole.format(start)} USD.` : 'The config sets no capital to compare with.');
}

function drawVenues(capital) {
  const venues = [...capital.venues].sort((a, b) => Number(b.equity_usd) - Number(a.equity_usd));
  const idle = (v) => [v.seed_usd, v.equity_usd, v.used_margin_usd].every((value) => Number(value) === 0);
  $('venue-rows').replaceChildren(...venues.filter((v) => !idle(v)).map(drawVenue));
  const names = venues.filter(idle).map((v) => venueName(v.venue)).sort();
  $('venues-idle').hidden = names.length === 0;
  $('venues-idle').textContent = `No capital on ${names.join(', ')}.`;
}

function draw({ capital, totals, positions, trades, health, config }) {
  const start = capital ? Number(capital.start_usd) : config.knobs.initial_capital;
  $('message').hidden = true;
  $('book').hidden = false;

  const limit = config.knobs.max_positions;
  $('open-title').textContent = limit
    ? `Open positions: ${positions.total} of ${limit}`
    : `Open positions: ${positions.total}`;
  $('open').hidden = positions.total === 0;
  $('open-empty').hidden = positions.total > 0;
  $('open-wait').hidden = trades.total > 0;
  redraw($('open-rows'), positions.items.flatMap((p) => drawOpen(p, start)));

  $('closed-title').textContent = `Closed positions: ${count.format(trades.total)}`;
  $('closed').hidden = trades.total === 0;
  $('closed-empty').hidden = trades.total > 0;
  $('closed-rows').replaceChildren(...trades.items.map((t) => drawClosed(t, start)));
  const left = Math.min(trades.total, MAX_TRADES) - trades.items.length;
  $('more').hidden = left <= 0;
  $('more').textContent = `Show ${Math.min(PAGE, left)} more of ${count.format(left)}`;

  $('capital').hidden = capital === null;
  $('share-head').hidden = !start;
  if (capital) {
    drawStatement(capital, positions, start);
    drawVenues(capital);
  } else drawTotals(totals, positions, start);

  state.updated = new Date();
  say('status', engineState(health));
  say('freshness', `Read at ${time.format(state.updated)} your time. The page updates itself every minute.`);
}

// -- Loading ------------------------------------------------------------

async function readBook() {
  const { modes } = await read('bots');
  if (modes.length === 0) return null;
  const bot = `bots/${chosenEngine(modes)}`;
  // An engine without simulated balances keeps no capital per venue.
  const capital = await read(`${bot}/capital`).catch((error) => {
    if (error.status === 404) return null;
    throw error;
  });
  const query = new URLSearchParams({ limit: state.shown, since: capital?.epoch ?? '2000-01-01T00:00:00Z' });
  const [positions, trades, health, config, totals] = await Promise.all([
    read(`${bot}/positions/open`), read(`${bot}/trades?${query}`), read(`${bot}/health`), read(`${bot}/config`),
    capital ? null : read(`${bot}/pnl/summary?period=all`),
  ]);
  return { capital, totals, positions, trades, health, config };
}

function replaceBook([status, title, text]) {
  $('book').hidden = true;
  say('status', status);
  say('freshness', '');
  showMessage(title, text);
}

function explain(error) {
  if (state.updated && error.code !== 'real_orders') {
    say('status', 'The dashboard is not answering.');
    say('freshness', `This is the book as of ${time.format(state.updated)} your time. Trying again every 10 seconds.`);
  } else replaceBook(engineTrouble(error));
}

async function load() {
  clearTimeout(state.timer);
  const request = ++state.request;
  let delay = REFRESH_MS;
  try {
    const book = await readBook();
    if (request !== state.request) return;
    if (book) draw(book);
    else replaceBook(engineTrouble(null));
  } catch (error) {
    if (request !== state.request) return;
    delay = RETRY_MS;
    explain(error);
  }
  state.timer = setTimeout(load, delay);
}

$('more').addEventListener('click', () => { state.shown = Math.min(state.shown + PAGE, MAX_TRADES); load(); });
document.addEventListener('visibilitychange', () => { if (!document.hidden) load(); });
addHints();
load();
