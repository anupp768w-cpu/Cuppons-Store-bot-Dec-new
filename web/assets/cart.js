import {
  $,
  state,
  actions,
  dialog,
  esc,
  icon,
  panel,
  toast,
  error,
  empty,
  api,
  setUser,
  read,
  save,
  fly,
  logo,
  product,
  price,
  usd,
  rupees,
  current,
} from './ui.js';

// Keep v55 carts. One reference per unchanged line survives reloads and lost responses.
const cart = new Map(
  Object.entries(read('cupponsCart') || {}).filter(([, q]) => Number.isSafeInteger(q) && q > 0),
);
const refs = new Map(Object.entries(read('cupponsRefs') || {}));
const canBuy = (p) => p && p.max > 0 && p.usd > 0 && !state.cfg.maintenance;
const total = (lines) =>
  lines.reduce((n, [key, q]) => n + Math.round((product(key)?.usd || 0) * 1e6) * q, 0) / 1e6;
const invalid = (lines) => lines.some(([key, q]) => !canBuy(product(key)) || product(key).max < q);
function reference(key, q) {
  const other = read('cupponsRefs')?.[key];
  let record = refs.get(key) || other;
  if (!record || record.q !== q || record.uid !== state.me.id) {
    const bytes = crypto.getRandomValues(new Uint8Array(16));
    record = {
      q,
      uid: state.me.id,
      ref: Array.from(bytes, (x) => x.toString(16).padStart(2, '0')).join(''),
    };
  }
  refs.set(key, record);
  save('cupponsRefs', Object.fromEntries(refs));
  return record.ref;
}
export function cartBadge() {
  const count = [...cart.values()].reduce((n, q) => n + q, 0);
  for (const el of document.querySelectorAll('[data-count]')) {
    el.hidden = count === 0;
    el.textContent = count;
  }
}
function persist() {
  save('cupponsCart', Object.fromEntries(cart));
  save('cupponsRefs', Object.fromEntries(refs));
  cartBadge();
  actions.render();
}
function quantity(q, max) {
  return `<div class="qty"><button data-act="minus" aria-label="Decrease quantity">${icon('minus')}</button>
    <span>${q}</span><button data-act="plus" aria-label="Increase quantity" ${q >= max ? 'disabled' : ''}>${icon('plus')}</button></div>`;
}
export function cartControl(p) {
  if (cart.has(p.key)) return quantity(cart.get(p.key), p.max);
  return `<button class="soft add" data-act="plus" aria-label="Add ${esc(p.name)} to cart" ${canBuy(p) ? '' : 'disabled'}>${icon('shopping-cart')} Add</button>`;
}
function change(button, delta) {
  const key = button.closest('[data-key]').dataset.key;
  const p = product(key),
    q = cart.get(key) || 0;
  if (delta > 0 && (!canBuy(p) || q >= p.max)) return error('Maximum quantity reached.');
  if (delta > 0 && !dialog.open) fly(button, 'cart');
  if (q + delta > 0) cart.set(key, q + delta);
  else cart.delete(key);
  refs.delete(key);
  persist();
  if (dialog.open) openCart();
  else if (!q) toast('Added to cart', true);
}
function openCart() {
  const lines = [...cart],
    amount = total(lines);
  if (!lines.length)
    return panel(
      'Your cart',
      empty('shopping-cart', 'Your cart is empty', 'Add a plan to see it here.'),
      true,
    );
  const rows = lines
    .map(([key, q]) => {
      const p = product(key);
      return `<div class="line" data-key="${esc(key)}">
      <div class="flex">${p ? logo(p) : icon('package')}<div class="grow"><strong>${esc(p?.name || key)}</strong>
      <small>${p ? usd(p.usd) + ' USDT each' : 'No longer listed'}</small></div>
      <button class="square" data-act="remove" aria-label="Remove product">${icon('trash-2')}</button></div>
      ${p ? `<div class="between line-controls">${quantity(q, p.max)}${price(p.usd * q)}</div>` : ''}
      ${!p || p.max < q ? '<p class="warning">Stock changed. Reduce the quantity or remove this item.</p>' : ''}</div>`;
    })
    .join('');
  panel(
    'Your cart',
    `<div>${rows}</div>
    <div class="between"><strong>Subtotal</strong>${price(amount)}</div>
    <button class="primary wide" data-act="checkout" ${invalid(lines) ? 'disabled' : ''}>Checkout ${icon('arrow-right')}</button>
    <button class="text" data-act="close">Continue shopping</button>`,
    true,
  );
}
async function review() {
  const version = current();
  const { me } = await api('/me');
  if (version !== current()) return;
  setUser(me);
  for (const [key, q] of cart) {
    const record = refs.get(key);
    if (record?.uid !== me.id || record.q !== q) continue;
    const { order } = await api('/checkout/' + encodeURIComponent(record.ref));
    if (version !== current()) return;
    if (!order || order.product_key !== key || order.quantity !== q) continue;
    refs.delete(key);
    if (order.status === 'failed') {
      persist();
      continue;
    }
    cart.delete(key);
    persist();
    return panel(
      'Order already received',
      `<p>Order ${esc(order.order_id)} was submitted earlier. It has been removed from your cart.</p>
      <button class="primary wide" data-act="orders">View my orders</button>
      <button class="outline wide" data-act="cart">Review cart</button>`,
    );
  }
  const lines = [...cart];
  if (!lines.length || invalid(lines)) return openCart();
  const amount = total(lines),
    short = Math.round((amount - me.balance_usd) * 1e6) / 1e6;
  panel(
    'Review checkout',
    `<div>${lines
      .map(
        ([k, q]) => `<div class="between line">
    <span>${esc(product(k).name)} × ${q}</span><strong>${usd(product(k).usd * q)} USDT</strong></div>`,
      )
      .join('')}</div>
    <div class="summary"><div class="between"><span>Wallet balance</span><strong>${usd(me.balance_usd)} USDT</strong></div>
    <div class="between"><span>Total</span>${price(amount)}</div></div>
    ${
      short > 0
        ? `<div class="info">Add at least ${usd(short)} USDT (about ${rupees(Math.ceil(short * state.rate))}) to complete your purchase.</div>
    <button class="primary wide" data-act="fundShort">Add funds</button>`
        : `<p class="note">Stock and prices are checked before each purchase. ${lines.length > 1 ? 'Each product is ordered separately. Completed items stay purchased if another item fails.' : ''}</p>
      <button class="primary wide" data-act="pay">${icon('wallet')} Pay ${usd(amount)} USDT</button>`
    }
    <button class="text" data-act="cart">Back to cart</button>`,
  );
  actions.fundShort = () => actions.fund(short, review);
  actions.pay = () => pay(lines, me.id);
}
async function pay(lines, uid) {
  if (dialog.dataset.busy) return;
  const button = $('[data-act=pay]');
  dialog.dataset.busy = '1';
  button.disabled = true;
  $('.panel-top button').disabled = true;
  let completed = 0,
    pending = 0;
  try {
    for (const [key, q] of lines) {
      button.textContent = `Processing ${completed + pending + 1} of ${lines.length}…`;
      const response = await api('/buy', {
        product: key,
        quantity: q,
        unit_usd: product(key).usd.toFixed(6),
        wallet_id: uid,
        ref: reference(key, q),
      });
      if (response.order.status === 'completed') completed++;
      else pending++;
      setUser({ ...state.me, balance_usd: response.balance_usd, balance_inr: response.balance_inr });
      cart.delete(key);
      refs.delete(key);
      persist();
    }
    panel(
      pending ? 'Order received' : 'Purchase complete',
      `
      <div class="stack center"><div class="well">${icon(pending ? 'clock' : 'package-check')}</div>
      <p>${pending ? 'Some items are being checked. Follow their status in My orders and avoid placing them again.' : 'Your delivery is ready in My orders.'}</p></div>
      <button class="primary wide" data-act="orders">View my orders</button>
      <button class="text" data-act="close">Continue shopping</button>`,
    );
    actions.reload();
  } catch (e) {
    if (e.data?.refunded) {
      refs.delete(lines[completed + pending][0]);
      persist();
    }
    if (e.data?.refresh) await actions.reload();
    panel(
      'Checkout paused',
      `<p>${esc(e.message)}</p>
      <div class="info">${completed + pending ? 'Submitted items were removed from your cart. ' : ''}Check My orders before trying again.</div>
      <button class="primary wide" data-act="orders">My orders</button><button class="outline wide" data-act="cart">Review remaining cart</button>`,
    );
  } finally {
    delete dialog.dataset.busy;
  }
}
Object.assign(actions, {
  cart: openCart,
  plus: (b) => change(b, 1),
  minus: (b) => change(b, -1),
  remove: (b) => change(b, -Infinity),
  detailAdd(b) {
    if (cart.get(b.dataset.key) >= product(b.dataset.key).max) openCart();
    else change(b, 1);
  },
  checkout: () => actions.requireUser(review),
});
