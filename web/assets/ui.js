export const $ = (selector) => document.querySelector(selector);
export const esc = (value) =>
  String(value ?? '').replace(
    /[&<>"']/g,
    (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c],
  );
export const icon = (name) =>
  `<svg class="i" aria-hidden="true"><use href="/w/assets/icons.svg#${name}"/></svg>`;
export const state = { cfg: {}, me: null, products: [], rate: 0 };
export const usd = (value) =>
  Number(value).toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 6 });
export const rupees = (value) =>
  '₹' +
  Number(value).toLocaleString('en-IN', {
    minimumFractionDigits: Number.isInteger(+value) ? 0 : 2,
    maximumFractionDigits: 2,
  });
export const price = (value, inr = value * state.rate) =>
  `<div class="price">${usd(value)}<small>USDT</small><span>≈ ${rupees(inr)}</span></div>`;
export const date = (value) =>
  new Date(value).toLocaleDateString('en-IN', { day: 'numeric', month: 'short', year: 'numeric' });
export const product = (key) => state.products.find((p) => p.key === key);
export const read = (key) => {
  try {
    return JSON.parse(localStorage.getItem(key));
  } catch {
    return null;
  }
};
export const save = (key, val) => {
  try {
    localStorage.setItem(key, JSON.stringify(val));
  } catch {
    /* Private browsing */
  }
};
export const actions = {};
export const dialog = $('dialog');
let timer,
  generation = 0;
export const current = () => generation;
let cleanup;
export function onPanelExit(fn) {
  cleanup = fn;
}
function disposePanel() {
  cleanup?.();
  cleanup = undefined;
}
export function fly(button, target) {
  const rect = button.getBoundingClientRect();
  window.dispatchEvent(
    new CustomEvent('store-flight', {
      detail: { x: rect.x + rect.width / 2, y: rect.y + rect.height / 2, target },
    }),
  );
}
export function close() {
  if (dialog.dataset.busy) return;
  ++generation;
  disposePanel();
  dialog.close();
  $('#panel').replaceChildren();
}
dialog.addEventListener('cancel', (event) => {
  event.preventDefault();
  close();
});
dialog.addEventListener('click', (event) => {
  if (
    event.target === dialog &&
    (event.clientX < dialog.offsetLeft ||
      event.clientX > dialog.offsetLeft + dialog.offsetWidth ||
      event.clientY < dialog.offsetTop ||
      event.clientY > dialog.offsetTop + dialog.offsetHeight)
  )
    close();
});
actions.close = close;
export function panel(title, html, drawer = false) {
  ++generation;
  disposePanel();
  dialog.classList.toggle('drawer', drawer);
  $('#panel').innerHTML = `<div class="panel-top"><h2 id="dialog-title" tabindex="-1">${esc(title)}</h2>
    <button class="square" data-act="close" aria-label="Close">${icon('x')}</button></div>
    <div class="stack">${html}</div><div class="error" role="alert"></div>`;
  if (!dialog.open) dialog.showModal();
  dialog.scrollTop = 0;
  $('#dialog-title').focus({ preventScroll: true });
  return generation;
}
export function toast(message, cart = false) {
  clearTimeout(timer);
  $('#toast').hidden = false;
  $('#toast').innerHTML = esc(message) + (cart ? '<button data-act="cart">View cart</button>' : '');
  timer = setTimeout(() => ($('#toast').hidden = true), 3200);
}
export function error(message) {
  if (!dialog.open) return toast(message);
  $('.error').textContent = message;
  $('.error').scrollIntoView({ block: 'nearest' });
}
export function empty(symbol, title, msg, action = 'browse', label = 'Browse products') {
  return `<div class="empty"><div class="well">${icon(symbol)}</div><h3>${esc(title)}</h3><p>${esc(msg)}</p>
    <button class="soft" data-act="${action}">${esc(label)}</button></div>`;
}
export async function api(path, body) {
  const init = { credentials: 'same-origin', cache: 'no-store' };
  if (body !== undefined)
    Object.assign(init, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-W': '1' },
      body: JSON.stringify(body),
    });
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), path === '/buy' ? 180000 : 35000);
  let response, data;
  try {
    response = await fetch('/w/api' + path, { ...init, signal: controller.signal });
    data = await response.json();
  } catch {
    throw new Error(
      path === '/buy'
        ? 'Order status unknown. Check My orders before retrying.'
        : 'Connection interrupted. Please try again.',
    );
  } finally {
    clearTimeout(timeout);
  }
  if (!response.ok || !data.ok) {
    if (data.login) setUser(null);
    throw Object.assign(new Error(data.error || 'Please try again.'), { data, status: response.status });
  }
  return data;
}
export function setUser(me) {
  state.me = me;
  $('#user-label').textContent = me ? me.name : 'Sign in';
  $('#wallet-label').textContent = me ? usd(me.balance_usd) + ' USDT' : 'Wallet';
}
export function hasLocalLogo(brand) {
  return (
    brand &&
    !/^(adobereader|amazonprimevideo|capcut|deezer|gaana|microsoft|microsoftcopilot|microsoftoffice|midjourney|windows|xbox)$/.test(
      brand,
    )
  );
}
export function logo(p) {
  const brand = p.brand;
  const local = hasLocalLogo(brand);
  const photo = p.custom_logo || !local;
  return `<span class="logo ${esc(brand)}" aria-hidden="true">
    ${local ? `<svg><use href="/w/assets/brands.svg#${esc(brand)}"/></svg>` : esc(p.name.trim().slice(0, 1).toUpperCase())}
    ${photo ? `<img src="/w/logo/${esc(p.id)}" loading="lazy" alt="">` : ''}</span>`;
}
document.addEventListener(
  'error',
  (event) => {
    if (event.target.matches?.('.logo img')) event.target.remove();
  },
  true,
);
document.querySelectorAll('i[data-icon]').forEach((i) => (i.outerHTML = icon(i.dataset.icon)));
document.addEventListener('click', async (event) => {
  const button = event.target.closest('button[data-act]');
  if (!button || button.disabled || dialog.dataset.busy) return;
  $('#toast').hidden = true;
  const before = current();
  if (button.hasAttribute('aria-busy')) return;
  button.setAttribute('aria-busy', 'true');
  try {
    await actions[button.dataset.act]?.(button);
  } catch (e) {
    if (before === current()) error(e.message);
  } finally {
    button.removeAttribute('aria-busy');
  }
});
