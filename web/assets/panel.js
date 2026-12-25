'use strict';
const $ = id => document.getElementById(id);
const modal = document.querySelector('dialog');
const icon = name => `<svg class="i" aria-hidden="true"><use href="/reseller/assets/icons.svg#${name}"/></svg>`;
document.querySelectorAll('[data-icon]').forEach(el => el.outerHTML = icon(el.dataset.icon));
const escapeHTML = value => String(value).replace(/[&<>"']/g, c =>
  ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'})[c]);
const money = value => {
  const [whole, decimal = ''] = String(value).split('.');
  return whole + '.' + decimal.padEnd(2, '0');
};
const date = time => time ? new Date(time).toLocaleString([], {dateStyle:'medium',timeStyle:'short'}) : '';
let products = [], tab = 'products', offset = 0, limit = 20, shown = 24;
let expiry, toast, revision = 0, paying = false;

function notify(message) {
  if (modal.open) {
    $('error').textContent = message;
    return;
  }
  clearTimeout(toast);
  $('notice').textContent = message;
  $('notice').hidden = false;
  toast = setTimeout(() => $('notice').hidden = true, 5500);
}

function signedOut() {
  revision++;
  clearTimeout(expiry);
  modal.close();
  $('content').replaceChildren();
  $('panel').hidden = $('exit').hidden = $('loading').hidden = true;
  $('signin').hidden = false;
  $('key').type = 'password';
  $('key').value = '';
  $('show-key').innerHTML = icon('eye');
  $('show-key').setAttribute('aria-label', 'Show API key');
  products = [];
  offset = 0;
  for (const id of ['grid','history','balance','uid','masked','category']) $(id).replaceChildren();
  $('search').value = '';
  $('available').checked = true;
}

async function request(path, data) {
  let res, body;
  try {
    res = await fetch('/reseller/panel/' + path, {
      method: data ? 'POST' : 'GET', cache: 'no-store', credentials: 'same-origin',
      headers: data ? {'X-Panel':'1','Content-Type':'application/json'} : {},
      body: data && JSON.stringify(data),
    });
    body = await res.json();
  } catch {
    throw new Error('Connection interrupted. Check Purchases before retrying an order.');
  }
  if (!res.ok) {
    if ((res.status === 401 && path !== 'login' && path !== 'rotate') || body.error?.code === 'account_blocked') signedOut();
    throw Object.assign(new Error(body.error?.message || 'Please try again.'), {code:body.error?.code});
  }
  return body;
}

async function run(button, action) {
  if (button?.disabled) return;
  if (button) button.disabled = true;
  $('error').textContent = '';
  try { await action(); }
  catch (err) { notify(err.message); }
  finally { if (button) button.disabled = false; }
}

function openDialog(title, content) {
  $('modal-title').textContent = title;
  $('error').textContent = '';
  $('content').innerHTML = content;
  if (!modal.open) modal.showModal();
  modal.scrollTop = 0;
}
$('close').onclick = () => modal.close();
modal.oncancel = event => { if (paying) event.preventDefault(); };
modal.onclose = () => { if (!modal.open) $('content').replaceChildren(); };

function profile(account) {
  clearTimeout(expiry);
  expiry = setTimeout(() => { signedOut(); notify('Session ended. Sign in again.'); }, account.expires_in * 1000);
  $('uid').textContent = 'Telegram ID ' + account.uid;
  $('masked').textContent = account.key;
  $('balance').textContent = money(account.balance);
  $('signin').hidden = $('loading').hidden = true;
  $('panel').hidden = $('exit').hidden = false;
}

$('show-key').onclick = () => {
  const show = $('key').type === 'password';
  $('key').type = show ? 'text' : 'password';
  $('show-key').innerHTML = icon(show ? 'eye-off' : 'eye');
  $('show-key').setAttribute('aria-label', show ? 'Hide API key' : 'Show API key');
};
$('login').onsubmit = event => {
  event.preventDefault();
  run($('login').querySelector('.primary'), async () => {
    const login = request('login', {key:$('key').value.trim()});
    $('key').value = '';
    await login;
    profile(await request('account'));
    await navigate('products');
  });
};
async function logout() {
  await request('logout', {});
  signedOut();
}
for (const id of ['exit','logout']) $(id).onclick = () => run($(id), logout);
$('revoke').onclick = () => run($('revoke'), async () => {
  await request('revoke', {});
  notify('Signed out on other devices.');
});
$('rotate').onclick = () => {
  openDialog('Rotate API key?', `<p>Your old key will stop working immediately. All sessions will end. Update your connected apps with the new key.</p>
    <form id="rotate-form" autocomplete="off"><label for="current">Confirm your current key</label>
      <div class="field"><input id="current" type="password" autocomplete="off" required maxlength="256"></div>
      <button class="wide danger">Rotate key and sign out</button></form>`);
  $('rotate-form').onsubmit = event => {
    event.preventDefault();
    run($('rotate-form').querySelector('button'), async () => {
      const rotation = request('rotate', {key:$('current').value});
      $('current').value = '';
      const result = await rotation;
      signedOut();
      openDialog('Save your new key', '<p>This key is shown only once. Copy it before closing this window.</p><pre id="new-key"></pre><button id="copy">Copy API key</button>');
      $('new-key').textContent = result.key;
      copyButton('new-key');
    });
  };
};

function copyButton(id) {
  $('copy').onclick = () => run($('copy'), async () => {
    try {
      await navigator.clipboard.writeText($(id).textContent);
      $('copy').textContent = 'Copied';
    } catch { notify('Select the text above and copy it manually.'); }
  });
}

async function navigate(next, refreshAccount = false) {
  const current = ++revision;
  tab = next;
  document.querySelectorAll('[data-tab]').forEach(btn => {
    btn.setAttribute('aria-current', btn.dataset.tab === tab ? 'page' : 'false');
    $(btn.dataset.tab).hidden = btn.dataset.tab !== tab;
  });
  const dest = tab === 'products' ? $('grid') : $('history');
  if (tab !== 'security') dest.innerHTML = '<div class="empty">Loading…</div>';
  $('more').hidden = true;
  try {
    if (refreshAccount) {
      const account = await request('account');
      if (current !== revision) return;
      profile(account);
    }
    if (tab === 'security') return;
    const data = await request(tab === 'products' ? 'products' : 'orders?offset=' + offset);
    if (current !== revision) return;
    if (tab === 'products') {
      products = data.products;
      const selected = $('category').value;
      $('category').replaceChildren(new Option('All categories',''));
      const categories = [...new Set(products.map(p => p.category))].sort();
      categories.forEach(name => $('category').add(new Option(name, name)));
      if (categories.includes(selected)) $('category').value = selected;
      drawProducts();
    } else drawOrders(data);
  } catch (error) {
    if (current === revision && tab !== 'security') dest.innerHTML = '<div class="empty">Could not load this page. Tap refresh to retry.</div>';
    throw error;
  }
}

document.querySelectorAll('[data-tab]').forEach(btn => btn.onclick = () => run(btn, async () => {
  offset = 0;
  await navigate(btn.dataset.tab, true);
}));
$('refresh').onclick = () => run($('refresh'), () => navigate(tab, true));

function drawProducts() {
  const term = $('search').value.trim().toLowerCase(), category = $('category').value;
  const results = products.filter(p => (!$('available').checked || p.in_stock) &&
    (!category || p.category === category) && [p.key,p.name,p.category].join(' ').toLowerCase().includes(term));
  $('count').textContent = results.length;
  $('grid').innerHTML = results.slice(0, shown).map(p => {
    const logo = p.brand ? `<svg><use href="/reseller/assets/brands.svg#${escapeHTML(p.brand)}"/></svg>` : escapeHTML(p.name.charAt(0));
    const disabled = p.max_quantity < 1 ? 'disabled' : '';
    return `<article>
      <div class="info"><span class="logo ${escapeHTML(p.brand || '')}" aria-hidden="true">${logo}</span>
        <div><h3>${escapeHTML(p.name)}</h3><p>${escapeHTML(p.category)} · #${escapeHTML(p.key)}</p></div></div>
      <div class="price"><div><strong>${money(p.price_usd)}</strong> USDT / unit</div>
        <span class="stock ${disabled ? 'out' : ''}">${disabled ? 'Sold out' : p.stock.toLocaleString() + ' in stock'}</span></div>
      <form class="actions" data-product="${escapeHTML(p.key)}">
        <div class="step"><button type="button" class="plain" aria-label="Decrease quantity" data-step="-1" ${disabled}>${icon('minus')}</button>
          <input type="number" aria-label="Quantity" inputmode="numeric" min="1" max="${p.max_quantity}" value="1" required ${disabled}>
          <button type="button" class="plain" aria-label="Increase quantity" data-step="1" ${disabled}>${icon('plus')}</button></div>
        <button class="primary" ${disabled}>Buy with wallet</button>
      </form></article>`;
  }).join('') || '<div class="empty">No products match your filters.</div>';
  $('more').hidden = results.length <= shown;
}
for (const id of ['available','search','category']) $(id).oninput = () => { shown = 24; drawProducts(); };
$('more').onclick = () => { shown += 24; drawProducts(); };
$('grid').onclick = event => {
  const step = event.target.closest('[data-step]');
  if (step) step.form.querySelector('input').stepUp(Number(step.dataset.step));
};
$('grid').onsubmit = event => {
  event.preventDefault();
  const form = event.target, current = revision;
  run(form.querySelector('.primary'), async () => {
    const quote = await request('quote', {product:form.dataset.product, quantity:form.querySelector('input').valueAsNumber});
    if (current !== revision || modal.open) return;
    openDialog('Review purchase', `<h3>${escapeHTML(quote.name)}</h3>
      <div class="row">Quantity<strong>${quote.quantity}</strong></div>
      <div class="row">Wallet balance<strong>${$('balance').textContent} USDT</strong></div>
      <div class="row">Reseller total<strong>${money(quote.total)} USDT</strong></div>
      <button id="pay" class="primary wide">Pay ${money(quote.total)} USDT</button>
      <small>${icon('shield-check')}Price and stock are checked again before payment.</small>`);
    $('pay').onclick = () => run($('pay'), () => pay(quote.ref));
  });
};
async function pay(ref) {
  paying = $('close').disabled = true;
  $('pay').textContent = 'Processing…';
  try {
    const result = await request('purchase', {ref});
    if ($('panel').hidden) return;
    receipt(result.order);
    if (result.balance_usd != null) $('balance').textContent = money(result.balance_usd);
    run(null, () => navigate('products', true));
  } catch (err) {
    if (!modal.open) return;
    if (['price_changed','product_changed','out_of_stock','insufficient_stock','quote_expired','insufficient_balance'].includes(err.code)) {
      openDialog('Order not placed', `<p>${escapeHTML(err.message)}</p><button id="back" class="wide">Back to products</button>`);
      $('back').onclick = () => modal.close();
      run(null, () => navigate('products', true));
    } else {
      $('pay').textContent = 'Retry same order';
      throw err;
    }
  } finally { paying = $('close').disabled = false; }
}

function drawOrders(data) {
  limit = data.limit;
  $('history').innerHTML = data.orders.map(o => `<button class="order" data-id="${escapeHTML(o.order_id)}">
    <span><strong>${escapeHTML(o.product_name)}</strong><p>Qty ${o.quantity} · ${date(o.created_at)}</p></span>
    <span>${escapeHTML(o.order_id)}</span>
    <span>${money(o.total_usd)} USDT<p class="${o.status}">${o.status}</p></span>${icon('chevron-right')}</button>`).join('') ||
    '<div class="empty">No reseller orders on this page.</div>';
  $('prev').disabled = !offset;
  $('next').disabled = !data.more;
  $('page').textContent = 'Page ' + (1 + offset / limit);
}
$('prev').onclick = () => { offset = Math.max(0,offset-limit); run(null, () => navigate('orders')); };
$('next').onclick = () => { offset += limit; run(null, () => navigate('orders')); };
$('history').onclick = event => {
  const btn = event.target.closest('[data-id]');
  if (btn) run(btn, () => loadOrder(btn.dataset.id));
};
async function loadOrder(id) {
  const current = revision;
  const result = await request('orders/' + encodeURIComponent(id));
  if (revision === current) receipt(result.order);
}
function receipt(o) {
  const titles = {completed:'Order complete', processing:'Order processing', failed:'Order failed'};
  openDialog(titles[o.status], `<h3>${escapeHTML(o.product_name)}</h3><p>${escapeHTML(o.order_id)}</p>
    <div class="row">Quantity<strong>${o.quantity}</strong></div>
    <div class="row">${o.status === 'completed' ? 'Paid' : 'Order value'}<strong>${money(o.total_usd)} USDT</strong></div>
    ${o.items?.length ? '<h3>Delivery</h3><pre id="delivery"></pre><button id="copy">Copy delivery</button>' : ''}
    ${o.status === 'processing' ? '<p>Check back in Purchases. Please do not place this order again.</p><button id="status">Check status</button>' : ''}
    ${o.status === 'failed' ? '<p>This purchase was unsuccessful. Check your wallet before trying again.</p>' : ''}`);
  if ($('delivery')) {
    $('delivery').textContent = o.items.join('\n\n');
    copyButton('delivery');
  }
  if ($('status')) $('status').onclick = () => run($('status'), () => loadOrder(o.order_id));
}

async function start() {
  try { profile(await request('account')); }
  catch (err) {
    signedOut();
    if (err.code !== 'session_expired') notify(err.message);
    return;
  }
  await run(null, () => navigate('products'));
}
window.addEventListener('pageshow', event => { if (event.persisted) location.reload(); });
start();
