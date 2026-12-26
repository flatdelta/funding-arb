// What the pages share: names, number formats, small DOM helpers, hints.
// Text from the API goes in as textContent, never as markup.

const NAMES = {
  apex: 'ApeX', bingx: 'BingX', coinw: 'CoinW', dydx: 'dYdX', edgex: 'edgeX',
  htx: 'HTX', kucoin: 'KuCoin', mexc: 'MEXC', okx: 'OKX',
};

export const $ = (id) => document.getElementById(id);
export const venueName = (id) => NAMES[id] ?? id.charAt(0).toUpperCase() + id.slice(1);
export const coinName = (symbol) => symbol.replace(/USDT$/, '') || symbol;
export const count = new Intl.NumberFormat('en');
export const time = new Intl.DateTimeFormat('en', { hour: '2-digit', minute: '2-digit', hourCycle: 'h23' });

/** A signed number with a real minus sign. */
export function number(value, digits) {
  const text = Math.abs(value).toFixed(digits);
  return value < 0 && Number(text) !== 0 ? `−${text}` : text;
}
export const percent = (fraction, digits = 4) => number(fraction * 100, digits);

export function price(value) {
  return new Intl.NumberFormat('en', { maximumSignificantDigits: 6 }).format(value);
}

export function ago(date) {
  const minutes = Math.max(0, Math.round((Date.now() - date) / 60_000));
  if (minutes < 1) return 'just now';
  if (minutes < 90) return `${minutes} min ago`;
  const hours = Math.round(minutes / 60);
  return hours < 48 ? `${hours} h ago` : `${Math.round(hours / 24)} days ago`;
}

export function make(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

/** A value that is not there, said in words: a dash reads as a zero. */
export const absent = (words) => make('span', 'absent', words);
export const orAbsent = (value, words, show) => (value === null ? absent(words) : show(value));

/** `label` is the column's name; a phone shows it beside the value. */
export function cell(row, className, label, ...content) {
  const td = make('td', className);
  td.setAttribute('role', 'cell');
  if (label) td.dataset.label = label;
  td.append(...content);
  row.append(td);
  return td;
}

/** A table row that starts with a name and a small note under it. */
export function startRow(name, note) {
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

/** Let the name of a `startRow` open and close a row of details. `open` holds the ids of the open ones. */
export function expandable(row, id, open, details) {
  const head = row.querySelector('.coin');
  const toggle = make('button', 'toggle');
  toggle.type = 'button';
  toggle.dataset.id = id;
  toggle.setAttribute('aria-expanded', String(open.has(id)));
  toggle.append(...head.childNodes);
  head.append(toggle);
  toggle.addEventListener('click', () => {
    if (open.delete(id)) row.nextElementSibling.remove();
    else {
      open.add(id);
      row.after(details());
    }
    toggle.setAttribute('aria-expanded', String(open.has(id)));
  });
  return open.has(id) ? [row, details()] : [row];
}

/** Replace the rows and leave the keyboard on the button it was on. */
export function redraw(body, rows) {
  const id = body.contains(document.activeElement) ? document.activeElement.dataset.id : undefined;
  body.replaceChildren(...rows);
  if (id === undefined) return;
  for (const button of body.querySelectorAll('.toggle')) {
    if (button.dataset.id === id) button.focus({ preventScroll: true });
  }
}

/** Set only what changed, so that a screen reader is not told the same twice. */
export function say(id, text) {
  if ($(id).textContent !== text) $(id).textContent = text;
}

/** Say what is wrong and what to do about it, in place of the table. */
export function showMessage(title, text, action) {
  $('message').hidden = false;
  $('message-title').textContent = title;
  $('message-text').textContent = text;
  $('message-action').hidden = !action;
  if (action) {
    $('message-action').textContent = action.label;
    $('message-action').onclick = action.run;
  }
}

export class ApiFailure extends Error {
  constructor(status, body) {
    super(body.error ?? `HTTP ${status}`);
    this.status = status;
    this.code = body.code;
  }
}

/** One answer of the API, or an ApiFailure with its status and code. */
export async function read(path) {
  const response = await fetch(`/api/v1/${path}`);
  const body = await response.json().catch(() => ({}));
  if (!response.ok) throw new ApiFailure(response.status, body);
  return body;
}

/** The engine a page is about: `?bot=` in the address, or the first one there is. */
export function chosenEngine(modes) {
  const wanted = new URLSearchParams(location.search).get('bot');
  return modes.includes(wanted) ? wanted : modes[0];
}

const usd = new Intl.NumberFormat('en', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
/** USD with cents. A cent-sized zero has no sign, and a minus is a real minus. */
export const amount = (value) => usd.format(Math.abs(value) < 0.005 ? 0 : value).replace('-', '−');
export const signed = (value) => (value >= 0.005 ? `+${amount(value)}` : amount(value));
export const share = (value, start) => `${signed((value / start) * 100)}%`;

/** A line of a statement: what, USD, and its share of the capital when that is known. */
export function statementLine(label, value, start, className) {
  const row = make('tr', className);
  const head = make('th', '', label);
  head.scope = 'row';
  row.append(head, make('td', 'num', signed(value)));
  if (start) row.append(make('td', 'num', share(value, start)));
  return row;
}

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
/** A newer engine may know a reason this page does not. */
export const closedBecause = (reason) => WHY[reason] ?? reason.replaceAll('_', ' ');

/** What the engine says about itself, and what to do when it says nothing. */
export function engineState(health) {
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

/** Why a page about the engine is empty: status, title and text. `null` means no engine is configured. */
export function engineTrouble(error) {
  if (error === null) {
    return ['No engine to show.', 'The dashboard is not connected to a dry-run engine',
      'Set DATABASE_URL to the engine\'s database and FUNDING_API_ENGINE_CONFIG_PATH to its config, then restart the dashboard. The config must have trading_mode set to dry_run.'];
  }
  if (error.code === 'real_orders') {
    return ['Not shown.', 'This database holds real orders',
      'The page has no login, so it shows a dry-run engine only. Point DATABASE_URL at the database of a dry-run engine.'];
  }
  if (error instanceof ApiFailure) {
    return ['Nothing to show yet.', 'Cannot read the engine\'s database',
      'Check that PostgreSQL is running and that its schema is in place (alembic upgrade head). Trying again every 10 seconds.'];
  }
  return ['The dashboard is not answering.', 'Cannot load the page',
    `Check that the dashboard is running. ${error.message}. Trying again every 10 seconds.`];
}

/** Each column header gets the text of its entry in "How to read this". */
export function addHints() {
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
