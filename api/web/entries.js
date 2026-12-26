// The last scan for new positions, from /entry-scan, with the closed venues
// from /gates and the week's refusals from /entry-rejections. This file puts the engine's reasons into words and draws.

import {
  $, addHints, ago, cell, chosenEngine, coinName, count, engineState, engineTrouble, make, number, percent, read, say, showMessage,
  startRow, time, venueName,
} from './common.js';

const REFRESH_MS = 60_000;
const RETRY_MS = 10_000;
const PAGE = 20;
const day = new Intl.DateTimeFormat('en-GB', { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' });
const state = { updated: null, timer: 0, request: 0, shown: PAGE, refused: null };

/** In the order the engine runs them. */
const CHECKS = {
  vol_blocking: () => 'The price of the coin moves too much',
  gateway_missing: () => 'A venue is not connected',
  market_list_unstable: () => 'A venue has just dropped many of its markets',
  pending_delisting: () => 'A venue has announced that it will remove the coin',
  tradability: () => 'The coin is not traded on both venues',
  filters_not_tradable: () => 'Trading in the coin is paused on a venue',
  no_rate_stats: () => 'No funding history on one of the venues',
  low_avg_spread: (scan) => `Average spread under ${percent(scan.min_spread_8h, 3)}% per 8 h`,
  low_stability: () => 'The spread has not kept its direction',
  low_history: (scan) => `Less than ${scan.min_history_hours} h of funding history`,
  no_quote: () => 'A venue did not give a price',
  leg_price_mismatch: () => 'The two prices are too far apart to be the same coin',
  high_avg_spread: (scan) => `Average spread over ${percent(scan.max_spread_8h, 3)}% per 8 h`,
  high_spread_decay: () => 'The spread has shrunk in the last 4 h',
  low_current_vs_avg: () => 'The spread now is far below its average',
  funding_asymmetry: () => 'Nearly all of the spread comes from one venue',
  quantized_funding_baseline: () => 'A venue shows its default rate, so the spread may not be real',
  entry_basis_too_wide: () => 'The price to buy at is too far above the price to sell at',
};

const names = (venues) => venues.map(venueName).join(' and ');
const OUTCOMES = {
  opened: () => 'Opened',
  already_held: () => 'The coin is already in the book',
  duplicate_symbol: () => 'The coin is already in the book',
  max_positions_reached: (_, scan) => `All ${scan.max_positions} slots are taken`,
  score_too_low: (_, scan) => `The score is under ${scan.min_score}`,
  expected_net_too_low: (c) => `Expected to end at ${number(c.expected_net_usd, 2)} USD after costs, which is too little`,
  venue_refused_recently: () => 'A venue refused this pair a short while ago',
  quantity_too_small: () => 'The smallest amount the venues accept is larger than one position',
  notional_too_small: () => 'The position is smaller than a venue accepts',
  unsafe_margin: (c) => `Not enough free margin on ${names(c.venues)}`,
  margin_insufficient: () => 'Not enough free margin',
  closed_recently: () => 'The engine closed this coin a short while ago',
  max_per_exchange: (c) => `${names(c.venues)} already has as many positions as one venue may have`,
  price_gap_unstable: () => 'The price gap between the venues moves too much',
  spread_too_shallow: () => 'The spread now is too small',
  liquidity_too_low: () => 'The order book is too thin',
  entry_basis_worse_than_expected: () => 'The prices moved against the pair before the order',
  volatility_too_high: () => 'The price of the coin moves too much',
  exchange_unavailable: () => 'A venue is not available for new positions',
  leverage_setup_failed: () => 'A venue did not accept the leverage setting',
  symbol_not_tradable: () => 'Trading in the coin is paused on a venue',
  leg_open_rejected: () => 'A venue refused the order',
  failed: () => 'The order failed. The engine\'s log says why',
  not_reached: () => 'The engine did not get to it in this scan',
};
/** The same for a refusal of last week: the limits may have been others then. */
const PAST = {
  max_positions_reached: () => 'All slots were taken',
  score_too_low: () => 'The score was under the minimum',
  spread_too_shallow: () => 'The spread had become too small',
  duplicate_symbol: () => 'The coin was already in the book',
  unsafe_margin: (refusal) => `Not enough free margin on ${names(refusal.venues)}`,
};
/** A newer engine may know a reason this page does not. */
const words = (table, reason, ...rest) => table[reason]?.(...rest) ?? reason.replaceAll('_', ' ');

// -- Drawing ------------------------------------------------------------

function drawLeg(row, side, id) {
  const name = make('span', 'venue-name', venueName(id));
  name.translate = false;
  cell(row, `leg ${side}`, side === 'long' ? 'Long on' : 'Short on', name);
}

function drawCandidate(candidate, scan) {
  const row = startRow(coinName(candidate.symbol), '');
  drawLeg(row, 'long', candidate.long_exchange);
  drawLeg(row, 'short', candidate.short_exchange);
  cell(row, 'num', 'Score', number(candidate.score, 2));
  const reason = words(OUTCOMES, candidate.outcome, candidate, scan);
  cell(row, 'reason', '', candidate.outcome === 'opened' ? make('strong', '', reason) : reason);
  return row;
}

function drawDropped(scan, combinations) {
  const known = Object.keys(CHECKS);
  const place = (reason) => (known.includes(reason) ? known.indexOf(reason) : known.length);
  let left = combinations;
  return Object.entries(scan.dropped).sort(([a], [b]) => place(a) - place(b)).map(([reason, dropped]) => {
    left -= dropped;
    const row = make('tr');
    row.setAttribute('role', 'row');
    const head = make('th', 'rule', words(CHECKS, reason, scan));
    head.scope = 'row';
    head.setAttribute('role', 'rowheader');
    row.append(head);
    cell(row, 'num', 'Left out', count.format(dropped));
    cell(row, 'num', 'Still in', count.format(left));
    return row;
  });
}

/** The engine writes "okx: free_margin=1.50 < min 450"; anything else is shown as it is. */
function closedBecause(line) {
  const at = line.indexOf(': ');
  const [venue, text] = at > 0 ? [line.slice(0, at), line.slice(at + 2)] : ['', line];
  const free = text.match(/^free_margin=(-?[\d.]+) < min ([\d.]+)$/);
  const used = text.match(/^margin_ratio=([\d.]+) > ([\d.]+)$/);
  if (free) return [venue, `${number(Number(free[1]), 2)} USD free, a new position needs ${number(Number(free[2]), 0)}`];
  if (used) return [venue, `${number(used[1] * 100, 0)}% of the capital there is in use, the limit is ${number(used[2] * 100, 0)}%`];
  return [venue, text];
}

function drawClosed(gates) {
  const lines = gates.kill_switch?.active ? gates.kill_switch.reasons : [];
  $('closed-venues').hidden = !gates.available;
  $('closed-title').textContent = lines.length ? `Venues closed for new positions: ${lines.length}` : 'Venues closed for new positions';
  $('closed-empty').hidden = lines.length > 0;
  $('closed-table').hidden = lines.length === 0;
  $('closed-rows').replaceChildren(...lines.map((line) => {
    const [venue, why] = closedBecause(line);
    const row = startRow(venue ? venueName(venue) : 'All venues', '');
    cell(row, 'reason', '', why);
    return row;
  }));
}

function drawRefused() {
  const { refused } = state;
  $('journal').hidden = !refused.available;
  if (!refused.available) return;
  $('journal-lead').textContent = refused.total
    ? `Pairs that passed a scan and still did not open. ${count.format(refused.records)} records, one line per pair and reason.`
    : 'None.';
  $('refused').hidden = refused.total === 0;
  $('refused-rows').replaceChildren(...refused.items.slice(0, state.shown).map((refusal) => {
    const row = startRow(coinName(refusal.symbol), '');
    drawLeg(row, 'long', refusal.long_exchange);
    drawLeg(row, 'short', refusal.short_exchange);
    cell(row, 'num', 'Last time', day.format(new Date(refusal.last_at)));
    cell(row, 'num', 'Records', count.format(refusal.times));
    cell(row, 'reason', '', words({ ...OUTCOMES, ...PAST }, refusal.reason, refusal));
    return row;
  }));
  const left = refused.items.length - state.shown;
  $('more').hidden = left <= 0;
  $('more').textContent = `Show ${Math.min(PAGE, left)} more of ${count.format(left)}`;
}

function drawHistory(scan, collected) {
  const waiting = collected < scan.min_history_hours;
  $('history').hidden = !waiting;
  if (!waiting) return;
  $('history-bar').value = collected / scan.min_history_hours;
  $('history-text').textContent =
    `${collected.toFixed(1)} h of rate history collected. The engine opens nothing until it has ${scan.min_history_hours} h.`;
}

function draw({ scan, gates, health, refused, collected }) {
  state.updated = new Date();
  state.refused = refused;
  drawRefused();
  const halted = gates.halt_switch?.halted;
  say('status', engineState(health));
  if (!scan.available) {
    $('entries').hidden = true;
    $('history').hidden = true;
    say('freshness', '');
    showMessage('No scan yet',
      'The engine writes the result of each scan. The first one is ready a few minutes after it starts. This page checks every 10 seconds.');
    return false;
  }
  const at = new Date(scan.ts);
  say('freshness', `The last scan began at ${time.format(at)} your time, ${ago(at)}. The page updates itself every minute.`);
  $('message').hidden = true;
  $('entries').hidden = false;
  drawHistory(scan, collected);

  const combinations = scan.coins * scan.venue_pairs;
  const opened = scan.candidates.filter((c) => c.outcome === 'opened').length;
  const kept = scan.candidates.length;
  $('kept-title').textContent = `Candidates: ${kept}`;
  $('kept-lead').textContent =
    (halted ? 'New positions are stopped by the operator. ' : '') +
    (kept ? `The scan opened ${opened || 'none'} of them. ` : 'No pair passed the scan. ') +
    `${scan.holding} of ${scan.max_positions} slots are taken.`;
  $('min-score').textContent = `at least ${scan.min_score}`;
  $('kept').hidden = kept === 0;
  $('kept-rows').replaceChildren(...scan.candidates.map((c) => drawCandidate(c, scan)));

  $('dropped-lead').textContent =
    `${count.format(scan.coins)} coins and ${count.format(scan.venue_pairs)} pairs of venues make ${count.format(combinations)} combinations.`;
  $('dropped-rows').replaceChildren(...drawDropped(scan, combinations));
  drawClosed(gates);
  return true;
}

// -- Loading ------------------------------------------------------------

async function readAll() {
  const { modes } = await read('bots');
  if (modes.length === 0) return null;
  const bot = `bots/${chosenEngine(modes)}`;
  const [scan, gates, health, refused, venues] = await Promise.all([
    read(`${bot}/entry-scan`), read(`${bot}/gates`), read(`${bot}/health`), read(`${bot}/entry-rejections?days=7`),
    read('funding/venues').catch((error) => {
      if (error.status === 503) return { items: [] };
      throw error;
    }),
  ]);
  return { scan, gates, health, refused, collected: Math.max(0, ...venues.items.map((v) => v.history_hours)) };
}

function replacePage([status, title, text]) {
  $('entries').hidden = true;
  $('journal').hidden = true;
  $('history').hidden = true;
  say('status', status);
  say('freshness', '');
  showMessage(title, text);
}

async function load() {
  clearTimeout(state.timer);
  const request = ++state.request;
  let delay = RETRY_MS;
  try {
    const answer = await readAll();
    if (request !== state.request) return;
    if (answer === null) {
      replacePage(engineTrouble(null));
      delay = REFRESH_MS;
    } else if (draw(answer)) delay = REFRESH_MS;
  } catch (error) {
    if (request !== state.request) return;
    if (state.updated && error.code !== 'real_orders') {
      say('status', 'The dashboard is not answering.');
      say('freshness', `This is the scan as of ${time.format(state.updated)} your time. Trying again every 10 seconds.`);
    } else replacePage(engineTrouble(error));
  }
  state.timer = setTimeout(load, delay);
}

$('more').addEventListener('click', () => { state.shown += PAGE; drawRefused(); });
document.addEventListener('visibilitychange', () => { if (!document.hidden) load(); });
addHints();
load();
