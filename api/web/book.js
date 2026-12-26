// The book of one simulated engine, from /api/v1/bots/{mode}/. Every figure in
// USD comes from the API; this file adds signs and shares of the start.

import {
  $, absent, addHints, ago, coinName, count, make, orAbsent, price, say, showMessage, time, venueName,
} from './common.js';

const PAGE = 50;
const REFRESH_MS = 60_000;
const RETRY_MS = 10_000;
const MAX_TRADES = 1000; // the API's own limit
const day = new Intl.DateTimeFormat('en-GB', { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' });
const date = new Intl.DateTimeFormat('en-GB', { day: 'numeric', month: 'short', year: 'numeric' });
const whole = new Intl.NumberFormat('en', { maximumFractionDigits: 0 });
const WHY = {
  basis_diverged: 'safety exit', // the engine files margin, stop-loss and inversion exits under this one name
  spread_reversed: 'spread reversed',
  spread_decayed: 'spread faded',
  rate_stop_loss: 'funding stop',
  max_hold_exceeded: 'time limit',
  take_profit: 'target reached',
  manual: 'closed by hand',
  liquidity_lost: 'thin order book',
  liquidated: 'liquidated',
};
const state = { shown: PAGE, loaded: false, updated: null, timer: 0, request: 0 };

// -- Numbers ------------------------------------------------------------

const money = new Intl.NumberFormat('en', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
/** A cent-sized zero has no sign, and a minus is a real minus. */
const amount = (value) => money.format(Math.abs(value) < 0.005 ? 0 : value).replace('-', '−');
const signed = (value) => (value >= 0.005 ? `+${amount(value)}` : amount(value));
const share = (value, start) => `${signed((value / start) * 100)}%`;

function held(hours) {
  if (hours < 1) return `${Math.max(0, Math.round(hours * 60))} min`;
  return hours < 48 ? `${Math.round(hours)} h` : `${(hours / 24).toFixed(1)} days`;
}

// -- Drawing ------------------------------------------------------------

/** `label` is the column's name; a phone shows it beside the value. */
function cell(row, className, label, ...content) {
  const td = make('td', className);
  td.setAttribute('role', 'cell');
  if (label) td.dataset.label = label;
  td.append(...content);
  row.append(td);
  return td;
}

function startRow(name, note) {
  const row = make('tr');
  row.setAttribute('role', 'row');
  const head = make('th', 'coin');
  head.scope = 'row';
  head.setAttribute('role', 'rowheader');
  const label = make('span', 'name', name);
  label.translate = false;
  head.append(label, make('small', '', note));
  row.append(head);
  return row;
}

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
  return row;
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
  cell(row, 'why', 'Closed because', WHY[trade.close_reason] ?? trade.close_reason.replaceAll('_', ' '));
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
  const line = (label, value, className) => {
    const row = make('tr', className);
    const head = make('th', '', label);
    head.scope = 'row';
    row.append(head, make('td', 'num', signed(value)), make('td', 'num', share(value, start)));
    return row;
  };
  $('booked').replaceChildren(
    line('Price move, closed positions', Number(capital.price_usd)),
    line('Funding, open and closed positions', Number(capital.funding_usd)),
    line('Trading fees', -Number(capital.fees_usd)),
    line('Fees of transfers between venues', -Number(capital.transfer_cost_usd)),
    line('Booked', Number(capital.result_usd), 'sum'),
  );
  const missing = positions.unpriced ? `, ${positions.unpriced} without a price left out` : '';
  $('unbooked').replaceChildren(line(`Price move, open positions${missing}`, positions.open_price_pnl_usd));
  const moving = Number(capital.in_transit_usd);
  $('result-lead').textContent =
    `Started with ${whole.format(start)} USD on ${date.format(new Date(capital.epoch))}. ` +
    `Now ${whole.format(Number(capital.total_equity_usd) + moving)} USD` +
    (moving > 0 ? `, of which ${whole.format(moving)} is on its way between venues.` : '.');
}

function drawVenues(capital) {
  const venues = [...capital.venues].sort((a, b) => Number(b.equity_usd) - Number(a.equity_usd));
  const idle = (v) => [v.seed_usd, v.equity_usd, v.used_margin_usd].every((value) => Number(value) === 0);
  $('venue-rows').replaceChildren(...venues.filter((v) => !idle(v)).map(drawVenue));
  const names = venues.filter(idle).map((v) => venueName(v.venue)).sort();
  $('venues-idle').hidden = names.length === 0;
  $('venues-idle').textContent = `No capital on ${names.join(', ')}.`;
}

/** What the engine says about itself, and what to do when it says nothing. */
function engineState(health) {
  const at = health.ts === null ? null : new Date(health.ts);
  const detail = health.detail ? `: ${health.detail}` : '';
  if (health.state === 'running') return `The engine is running, last report ${ago(at)}.`;
  if (health.state === 'starting') return 'The engine is starting.';
  if (health.state === 'unknown') {
    return at === null
      ? 'The engine has not reported yet.'
      : `The engine stopped reporting ${ago(at)}. Its log says why.`;
  }
  return `The engine is ${health.state === 'error' ? 'in an error state' : health.state}${detail}.`;
}

function draw({ capital, positions, trades, health, config }) {
  const start = capital ? Number(capital.start_usd) : positions.equity_usd;
  $('message').hidden = true;
  $('book').hidden = false;

  const limit = config.knobs.max_positions;
  $('open-title').textContent = limit
    ? `Open positions: ${positions.total} of ${limit}`
    : `Open positions: ${positions.total}`;
  $('open').hidden = positions.total === 0;
  $('open-empty').hidden = positions.total > 0;
  $('open-rows').replaceChildren(...positions.items.map((p) => drawOpen(p, start)));

  $('closed-title').textContent = `Closed positions: ${count.format(trades.total)}`;
  $('closed').hidden = trades.total === 0;
  $('closed-empty').hidden = trades.total > 0;
  $('closed-rows').replaceChildren(...trades.items.map((t) => drawClosed(t, start)));
  const left = Math.min(trades.total, MAX_TRADES) - trades.items.length;
  $('more').hidden = left <= 0;
  $('more').textContent = `Show ${Math.min(PAGE, left)} more of ${count.format(left)}`;

  $('result').hidden = $('capital').hidden = capital === null;
  if (capital) {
    drawStatement(capital, positions, start);
    drawVenues(capital);
  }

  state.updated = new Date();
  say('status', engineState(health));
  say('freshness', `Read at ${time.format(state.updated)} your time. The page updates itself every minute.`);
}

// -- Loading ------------------------------------------------------------

class ApiFailure extends Error {
  constructor(status, body) {
    super(body.error ?? `HTTP ${status}`);
    this.status = status;
    this.code = body.code;
  }
}

async function read(path) {
  const response = await fetch(`/api/v1/${path}`);
  const body = await response.json().catch(() => ({}));
  if (!response.ok) throw new ApiFailure(response.status, body);
  return body;
}

async function readBook() {
  const { modes } = await read('bots');
  if (modes.length === 0) return null;
  const bot = `bots/${modes[0]}`;
  // An engine without simulated balances keeps no capital per venue.
  const capital = await read(`${bot}/capital`).catch((error) => {
    if (error.status === 404) return null;
    throw error;
  });
  const query = new URLSearchParams({ limit: state.shown, since: capital?.epoch ?? '2000-01-01T00:00:00Z' });
  const [positions, trades, health, config] = await Promise.all([
    read(`${bot}/positions/open`), read(`${bot}/trades?${query}`), read(`${bot}/health`), read(`${bot}/config`),
  ]);
  return { capital, positions, trades, health, config };
}

function replaceBook(status, title, text) {
  $('book').hidden = true;
  say('status', status);
  say('freshness', '');
  showMessage(title, text);
}

function explain(error) {
  if (error.code === 'real_orders') {
    replaceBook('Not shown.', 'This database holds real orders',
      'The page has no login, so it shows a dry-run book only. Point DATABASE_URL at the database of a dry-run engine.');
  } else if (state.updated) {
    say('status', 'The dashboard is not answering.');
    say('freshness', `This is the book as of ${time.format(state.updated)} your time. Trying again every 10 seconds.`);
  } else if (error instanceof ApiFailure) {
    replaceBook('No book yet.', 'Cannot read the engine\'s database',
      'Check that PostgreSQL is running and that its schema is in place (alembic upgrade head). Trying again every 10 seconds.');
  } else {
    replaceBook('The dashboard is not answering.', 'Cannot load the book',
      `Check that the dashboard is running. ${error.message}. Trying again every 10 seconds.`);
  }
}

async function load() {
  clearTimeout(state.timer);
  const request = ++state.request;
  let delay = REFRESH_MS;
  try {
    const book = await readBook();
    if (request !== state.request) return;
    if (book) draw(book);
    else {
      replaceBook('No engine to show.', 'The dashboard is not connected to a dry-run engine',
        'Set DATABASE_URL to the engine\'s database and FUNDING_API_ENGINE_CONFIG_PATH to its config, then restart the dashboard. The config must have trading_mode set to dry_run.');
    }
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
