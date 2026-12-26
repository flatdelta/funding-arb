// The state of the data daemon, from /health/daemon, /health/freshness and
// /funding/venues. This file joins the three by venue and draws.

import {
  $, absent, addHints, ago, cell, count, make, orAbsent, read, say, showMessage, startRow, time, venueName,
} from './common.js';

const REFRESH_MS = 60_000;
const RETRY_MS = 10_000;
const DATA = { funding: 'Funding rates', prices: 'Prices', liquidity: 'Order books' };
const PHASE = {
  funding: 'reading funding rates', prices: 'reading prices', liquidity: 'reading order books', latest_prices: 'reading the latest prices',
};
const ERROR = { rate_limit: 'over the limit', timeout: 'timeouts', validation: 'bad answers', generic: 'other errors' };
const STATE = { answering: 'answering', silent: 'silent', missing: 'nothing yet' };
const state = { updated: null, timer: 0, request: 0 };

const markets = (venue) => venue.coverage?.markets ?? 0;
const answers = (venue) => markets(venue) > 0;
const minutes = (seconds) => `${count.format(Math.round(seconds / 60))} min`;

// -- Drawing ------------------------------------------------------------

function stateCell(row, words, late) {
  cell(row, 'state', 'State', late ? make('span', 'late', words) : words);
}

function drawErrors(row, errors) {
  if (!errors) {
    cell(row, 'num', 'Errors, 24 h', absent('unknown'));
    return;
  }
  const kinds = Object.entries(errors).filter(([, n]) => n > 0).sort((a, b) => b[1] - a[1]);
  const td = cell(row, 'num', 'Errors, 24 h', count.format(kinds.reduce((sum, [, n]) => sum + n, 0)));
  if (kinds.length) td.append(make('small', '', ERROR[kinds[0][0]] ?? kinds[0][0]));
}

function drawVenue(venue) {
  const { id, isDex, coverage, errors, budget } = venue;
  const row = startRow(venueName(id), isDex ? 'DEX' : 'CEX');
  stateCell(row, STATE[answers(venue) ? 'answering' : coverage ? 'silent' : 'missing'], !answers(venue));
  cell(row, 'num', 'Coins', count.format(markets(venue)));
  cell(row, 'num', 'With a price', count.format(coverage?.priced ?? 0));
  cell(row, 'num', 'Stopped', count.format(coverage?.stopped ?? 0));
  const last = cell(row, 'num', 'Last rate', orAbsent(coverage ?? null, 'none', (c) => time.format(new Date(c.last_sample))));
  if (coverage) last.append(make('small', '', ago(new Date(coverage.last_sample))));
  cell(row, 'num', 'History, hours', orAbsent(coverage ?? null, 'none', (c) => c.history_hours.toFixed(c.history_hours < 10 ? 1 : 0)));
  drawErrors(row, errors);
  cell(row, 'num', 'Limit used, %', orAbsent(budget ?? null, 'not reported', (b) => b.pct.toFixed(1)));
  return row;
}

/** Every venue the daemon is told to read, and every one it has read. */
function joinVenues(daemon, coverage) {
  const collected = new Map(coverage.map((v) => [v.exchange, v]));
  const budgets = new Map((daemon.rate_budget ?? []).map((b) => [b.venue, b]));
  const dex = new Set(daemon.dex);
  const ids = new Set([...daemon.cex, ...daemon.dex, ...collected.keys()]);
  return [...ids].map((id) => ({
    id,
    isDex: collected.get(id)?.is_dex ?? dex.has(id),
    coverage: collected.get(id),
    errors: daemon.errors_in_window?.[id],
    budget: budgets.get(id),
  })).sort((a, b) => answers(a) - answers(b) || markets(b) - markets(a) || a.id.localeCompare(b.id));
}

function drawData(item) {
  const row = startRow(DATA[item.source] ?? item.source, '');
  stateCell(row, { ok: 'up to date', degraded: 'late', missing: 'nothing yet' }[item.status] ?? item.status, item.status !== 'ok');
  cell(row, 'num', 'Last written', orAbsent(item.age_seconds, 'never', (age) => `${minutes(age)} ago`));
  cell(row, 'num', 'Late after', minutes(item.threshold_seconds));
  return row;
}

function daemonState(daemon) {
  if (daemon.ts === null) return 'The daemon has not reported yet.';
  const at = new Date(daemon.ts);
  if (daemon.stale) return `The daemon stopped reporting ${ago(at)}. The log of its container says why.`;
  const doing = PHASE[daemon.phase];
  if (!doing) return `The daemon is running, last report ${ago(at)}.`;
  const since = daemon.phase_elapsed_seconds >= 60 ? ` for ${minutes(daemon.phase_elapsed_seconds)}` : '';
  return `The daemon is running and has been ${doing}${since || ' for less than a minute'}.`;
}

function draw({ daemon, freshness, coverage }) {
  state.updated = new Date();
  say('status', daemonState(daemon));
  say('freshness', `Read at ${time.format(state.updated)} your time. The page updates itself every minute.`);
  const venues = joinVenues(daemon, coverage);
  $('collector').hidden = venues.length === 0;
  $('message').hidden = venues.length > 0;
  if (venues.length === 0) {
    showMessage('Nothing collected yet',
      'The daemon reports for the first time a minute or two after it starts. This page checks every 10 seconds.');
    return false;
  }
  const answering = venues.filter(answers).length;
  $('venues-title').textContent = `Venues: ${answering} of ${venues.length} answering`;
  $('venue-rows').replaceChildren(...venues.map(drawVenue));
  $('data-rows').replaceChildren(...freshness.items.map(drawData));
  return true;
}

// -- Loading ------------------------------------------------------------

async function readAll() {
  const [daemon, freshness, venues] = await Promise.all([
    read('health/daemon?errors_window=24h'),
    read('health/freshness'),
    // No data set yet is an answer here, not a failure.
    read('funding/venues').catch((error) => {
      if (error.status === 503) return { items: [] };
      throw error;
    }),
  ]);
  return { daemon, freshness, coverage: venues.items };
}

async function load() {
  clearTimeout(state.timer);
  const request = ++state.request;
  let delay = RETRY_MS;
  try {
    const answer = await readAll();
    if (request !== state.request) return;
    if (draw(answer)) delay = REFRESH_MS;
  } catch (error) {
    if (request !== state.request) return;
    say('status', 'The dashboard is not answering.');
    if (state.updated) {
      say('freshness', `This is the state at ${time.format(state.updated)} your time. Trying again every 10 seconds.`);
    } else {
      say('freshness', '');
      showMessage('Cannot load the state of the collector',
        `Check that the dashboard is running. ${error.message}. Trying again every 10 seconds.`);
    }
  }
  state.timer = setTimeout(load, delay);
}

document.addEventListener('visibilitychange', () => { if (!document.hidden) load(); });
addHints();
load();
