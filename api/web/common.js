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
  return minutes < 90 ? `${minutes} min ago` : `${Math.round(minutes / 60)} h ago`;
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
