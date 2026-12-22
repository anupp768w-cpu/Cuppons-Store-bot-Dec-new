import {
  $,
  esc,
  icon,
  state,
  actions,
  dialog,
  api,
  panel,
  close,
  empty,
  toast,
  setUser,
  read,
  save,
  fly,
  price,
  usd,
  rupees,
  logo,
  hasLocalLogo,
  product,
} from './ui.js';
import { cartControl, cartBadge } from './cart.js';
import './account.js';
import { behavior, observeProducts, scrollToTop, showCatalog } from './motion.js';

const systemTheme = matchMedia('(prefers-color-scheme: light)');
function applyAppearance(light) {
  document.documentElement.dataset.theme = light ? 'light' : 'dark';
  $('.appearance')?.setAttribute('aria-pressed', String(light));
  $('meta[name="theme-color"]').content = light ? '#f6f7fc' : '#0d0e17';
}
actions.appearance = () => {
  const light = document.documentElement.dataset.theme !== 'light';
  save('cupponsLightMode', light);
  applyAppearance(light);
};
function syncAppearance() {
  applyAppearance(read('cupponsLightMode') ?? systemTheme.matches);
}
syncAppearance();
systemTheme.addEventListener('change', syncAppearance);

const categories = new Map([
  ['', 'layout-grid'],
  ['Streaming', 'tv-minimal-play'],
  ['AI Tools', 'sparkles'],
  ['Music', 'headphones'],
  ['Software', 'blocks'],
  ['Gaming', 'gamepad-2'],
  ['Social', 'users-round'],
  ['VPN', 'shield-check'],
  ['Design', 'pen-tool'],
  ['Education', 'graduation-cap'],
  ['Other', 'shapes'],
]);
const featured = [
  'netflix',
  'spotify',
  'openai',
  'youtube',
  'canva',
  'googlegemini',
  'telegram',
  'crunchyroll',
  'nordvpn',
  'discord',
  'claude',
  'applemusic',
];
const saved = new Set(Array.isArray(read('cupponsSaved')) ? read('cupponsSaved') : []);
let active = '',
  onlySaved = false,
  limit = 20,
  ready = false;
const query = $('#query'),
  sort = $('#sort'),
  available = $('#in-stock'),
  grid = $('#products');
const inStock = (p) => p.max > 0 && p.stock > 0 && p.usd > 0;
const status = (p) =>
  inStock(p) ? `<span class="stock">${esc(p.stock)} in stock</span>` : '<span class="stock out">Unavailable</span>';
const strip = $('#categories');
function categoryArrows() {
  $('.back').hidden = strip.scrollLeft <= 1;
  $('.forward').hidden = strip.scrollWidth - strip.clientWidth - strip.scrollLeft <= 1;
}
strip.addEventListener('scroll', categoryArrows);
new ResizeObserver(categoryArrows).observe(strip);
document.fonts.ready.then(categoryArrows);
actions.scrollRight = () => strip.scrollBy({ left: strip.clientWidth * 0.65, behavior: behavior() });
actions.scrollLeft = () => strip.scrollBy({ left: -strip.clientWidth * 0.65, behavior: behavior() });
function drawCategories() {
  const names = [...new Set(state.products.map((p) => p.category))];
  const order = [...categories.keys()];
  const rank = (n) => (order.includes(n) ? order.indexOf(n) : order.length - 1);
  if (!names.includes(active)) active = '';
  names.sort((a, b) => rank(a) - rank(b));
  $('#categories').innerHTML = ['', ...names]
    .map(
      (name) =>
        `<button class="chip" data-act="category" data-name="${esc(name)}" aria-pressed="${active === name}">${icon(categories.get(name) || 'shapes')}${esc(name || 'All')}</button>`,
    )
    .join('');
  categoryArrows();
}
function planName(p) {
  // Only split an unambiguous duration at the end of a supplier title.
  const duration = p.name.match(
    /\b(\d+\s*(?:days?|months?|years?|weeks?|hrs?|mos?|yrs?)|lifetime)\s*\)?$/i,
  );
  const title = duration ? p.name.slice(0, duration.index).replace(/[\s|·,(:–—-]+$/, '') : p.name;
  const subtitle = duration ? duration[1] : p.category;
  return { title: title || p.name, term: subtitle, timed: !!duration };
}
const covers = new Map([
  ['Streaming', 'theater'],
  ['Social', 'studio'],
  ['Music', 'live'],
  ['AI Tools', 'aurora'],
  ['Design', 'paint'],
  ['Gaming', 'gaming'],
  ['VPN', 'digital'],
  ['Education', 'mac'],
  ['Software', 'mac'],
]);
function spotlightPlans(bestsellers = []) {
  const byKey = new Map(state.products.map(p => [p.key, p]));
  const sold = bestsellers.map(key => byKey.get(key)).filter(p => p && inStock(p));
  const seen = new Set();
  const plans = [];
  const fallbackCovers = ['digital', 'aurora', 'studio', 'paint', 'live'];
  let fallbackIndex = 0;
  for (const p of sold.length ? sold : state.products) {
    if (!inStock(p)) continue;
    const name = planName(p);
    const group = p.brand || name.title.toLowerCase();
    if (!sold.length && (seen.has(group) || name.title.length > 40)) continue;
    seen.add(group);
    const cover = covers.get(p.category) || fallbackCovers[fallbackIndex++ % fallbackCovers.length];
    plans.push({
      ...name,
      bestseller: sold.length > 0,
      key: p.key,
      brand: p.brand,
      symbol: hasLocalLogo(p.brand) ? p.brand : null,
      photo: p.custom_logo || !hasLocalLogo(p.brand) ? '/w/logo/' + p.id : null,
      cover: '/w/assets/features/' + cover + '.webp',
      price: usd(p.usd),
      local: rupees(p.inr),
    });
    if (plans.length === 5) break;
  }
  return plans;
}
function card(p) {
  const kept = saved.has(p.key);
  const { title, term: subtitle, timed: duration } = planName(p);
  return `<article class="card" data-key="${esc(p.key)}">
    ${logo(p)}
    <button class="square save" data-act="save" aria-pressed="${kept}" aria-label="Save ${esc(p.name)}">${icon('heart')}</button>
    <div class="product-copy"><h3><button class="open-product" data-act="detail">${esc(title || p.name)}</button></h3>
      <div class="meta">${icon(duration ? 'clock-3' : 'tag')}${esc(subtitle)} <span class="dot"></span> ${status(p)}</div>
    </div>
    <div class="price-row">${price(p.usd, p.inr)}${cartControl(p)}</div>
  </article>`;
}
function render(reset = false) {
  if (!ready) return;
  if (reset) limit = 20;
  const text = query.value.trim().toLowerCase();
  $('.hero').hidden = !!text || onlySaved;
  document.body.classList.toggle('showing-saved', onlySaved);
  let results = state.products.filter(
    (p) =>
      (!active || p.category === active) &&
      (!onlySaved || saved.has(p.key)) &&
      (!available.checked || inStock(p)) &&
      text
        .split(/\s+/)
        .every((w) => (p.name + ' ' + p.category + ' ' + (p.brand || '')).toLowerCase().includes(w)),
  );
  // When the full selection is shown, give the first row to other available plans.
  if (
    !text &&
    !onlySaved &&
    !active &&
    sort.value === 'featured' &&
    results.filter(inStock).length >= 7
  ) {
    const featuredKeys = new Set(featuredPlans.slice(0, 3).map((p) => p.key));
    const top = results.filter((p) => inStock(p) && !featuredKeys.has(p.key)).slice(0, 4);
    results = [...top, ...results.filter((p) => !top.includes(p))];
  }
  if (sort.value === 'low') results.sort((a, b) => a.usd - b.usd);
  if (sort.value === 'high') results.sort((a, b) => b.usd - a.usd);
  if (sort.value === 'name') results.sort((a, b) => a.name.localeCompare(b.name));
  $('#sort-label').textContent = sort.selectedOptions[0].text;
  $('#catalog-title').textContent = onlySaved ? 'Saved' : text ? 'Results' : active || 'All products';
  $('#total').textContent = '(' + results.length + ')';
  document.querySelectorAll('[data-saved]').forEach((b) => {
    b.textContent = saved.size;
    b.hidden = !saved.size;
  });
  document
    .querySelectorAll('[data-act=saved]')
    .forEach((b) => b.setAttribute('aria-pressed', onlySaved));
  $('[data-act=more]').hidden = results.length <= limit;
  grid.innerHTML =
    results.slice(0, limit).map(card).join('') ||
    (onlySaved && !saved.size
      ? empty(
          'heart',
          'No saved products',
          'Tap the heart on any product to save it on this device.',
          'reset',
          'Show all products',
        )
      : !state.products.length
        ? empty(
            'package-open',
            'No products yet',
            'Check back for new stock.',
            'reload',
            'Refresh catalog',
          )
        : empty(
            'search',
            'No matching products',
            'Try a different search or remove your filters.',
            'reset',
            'Clear filters',
          ));
  observeProducts();
}
function reset() {
  query.value = '';
  available.checked = false;
  sort.value = 'featured';
  onlySaved = false;
  active = '';
  drawCategories();
  render(true);
  $('#categories').scrollLeft = 0;
}
function view(mode) {
  grid.classList.toggle('list', mode === 'list');
  for (const node of document.querySelectorAll('.views button'))
    node.setAttribute('aria-pressed', node.dataset.act === mode);
  save('cupponsView', mode);
}
let lastLoad = 0;
function refreshVisibleCatalog() {
  if (ready && !document.hidden && !document.querySelector('dialog[open]') &&
      !query.value && !onlySaved && !document.querySelector('[data-act=reload]').disabled &&
      Date.now() - lastLoad >= 60000) load(false, true);
}
setInterval(refreshVisibleCatalog, 10000);
document.addEventListener('visibilitychange', refreshVisibleCatalog);
async function load(refresh = false, background = false) {
  lastLoad = Date.now();
  if (!ready) {
    grid.innerHTML = '<div class="skeleton"></div>'.repeat(8);
    $('.hero').hidden = false;
  }
  const btn = $('[data-act=reload]');
  btn.disabled = true;
  try {
    const { products, rate, bestsellers } = await api(refresh ? '/products?refresh=1' : '/products');
    if (background && (document.querySelector('dialog[open]') || query.value || onlySaved)) return;
    // Show one plan per featured brand before repeated variants.
    const seen = new Set();
    function rank(p) {
      const idx = featured.indexOf(p.brand);
      if (!inStock(p)) return 999;
      if (idx < 0 || seen.has(p.brand)) return 99;
      seen.add(p.brand);
      return idx;
    }
    products.sort((a, b) => Number(!/premium/i.test(a.name)) - Number(!/premium/i.test(b.name)));
    state.products = products.map((p) => ({ ...p, rank: rank(p) })).sort((a, b) => a.rank - b.rank);
    state.rate = rate;
    $('#rate').textContent = 'Wallet rate · 1 USDT = ' + rupees(rate);
    $('#updated').textContent =
      'Refresh catalog · ' + new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
    featuredPlans = spotlightPlans(bestsellers);
    ready = true;
    showPlans?.(featuredPlans);
    drawCategories();
    render();
    cartBadge();
  } catch (e) {
    if (!ready) {
      grid.innerHTML = empty('cloud', 'Catalog unavailable', e.message, 'reload', 'Try again');
      $('.hero').hidden = true;
    } else if (!background) toast(e.message);
  } finally {
    btn.disabled = false;
  }
}
Object.assign(actions, {
  render: () => render(),
  reload: () => load(true),
  reset,
  top: scrollToTop,
  home() {
    close();
    reset();
    scrollToTop();
  },
  browse() {
    close();
    reset();
    showCatalog();
  },
  saved() {
    const show = !onlySaved;
    close();
    reset();
    onlySaved = show;
    render(true);
    if (show) scrollToTop();
    else showCatalog();
  },
  save(btn) {
    const key = btn.closest('[data-key]').dataset.key;
    if (saved.has(key)) saved.delete(key);
    else {
      saved.add(key);
      fly(btn, 'saved');
    }
    save('cupponsSaved', [...saved]);
    render();
    if (saved.has(key)) {
      const selected = [...grid.children].find((card) => card.dataset.key === key);
      selected?.querySelector('.save').classList.add('just-saved');
    }
    toast(saved.has(key) ? 'Saved on this device' : 'Removed from saved products');
  },
  category(btn) {
    active = btn.dataset.name;
    for (const el of $('#categories').children) el.setAttribute('aria-pressed', el === btn);
    if (!active && onlySaved) {
      onlySaved = false;
      query.value = '';
    }
    const docked = document.documentElement.classList.contains('docked');
    render(true);
    strip.scrollTo({
      left: btn.offsetLeft - (strip.clientWidth - btn.offsetWidth) / 2,
      behavior: behavior(),
    });
    if (docked) showCatalog();
  },
  grid: () => view('grid'),
  list: () => view('list'),
  more() {
    limit += 20;
    render();
  },
  feature(btn) {
    return actions.detail(btn);
  },
  detail(btn) {
    const p = product(btn.closest('[data-key]').dataset.key);
    panel(
      'Product details',
      `<div class="flex plan-detail">${logo(p)}<div><h3>${esc(p.name)}</h3><span class="muted">${esc(p.category)}</span></div></div>
      <div class="between">${status(p)} <span class="muted">Max ${p.max} per order</span></div>
      <div class="between"><span>Unit price</span>${price(p.usd, p.inr)}</div>
      ${p.desc ? `<div class="info">${esc(p.desc)}</div>` : ''}
      <p class="note">Review the plan duration and region before buying. Find your delivery in My orders after checkout.</p>
      <button class="primary wide" data-key="${esc(p.key)}" data-act="detailAdd" ${inStock(p) ? '' : 'disabled'}>${icon('shopping-cart')} ${inStock(p) ? 'Add to cart' : 'Unavailable'}</button>`,
    );
  },
  how() {
    panel(
      'How it works',
      [
        [
          'user-round',
          'Sign in',
          'Use Telegram to access your existing bot wallet, or create an account with email.',
        ],
        [
          'wallet',
          'Top up your wallet',
          state.cfg.topup
            ? 'Choose Add funds in Wallet. Select an available payment method and enter the amount.'
            : 'Use the Telegram bot to fund a linked wallet or contact support.',
        ],
        [
          'package-check',
          'Find your delivery',
          'Review your cart and confirm payment. Completed orders are saved in My orders. Linked accounts also get Telegram delivery.',
        ],
      ]
        .map(
          ([i, t, d]) =>
            `<div class="flex"><div class="well">${icon(i)}</div><div><strong>${t}</strong><p class="note">${d}</p></div></div>`,
        )
        .join('') +
        '<button class="primary wide" data-act="browse">Browse products</button><button class="text" data-act="support">Contact support</button>',
    );
  },
});
query.oninput = () => {
  if (query.value) window.scrollTo(0, 0);
  render(true);
};
sort.onchange = available.onchange = () => render(true);
document.addEventListener('keydown', (e) => {
  if (!dialog.open && e.key === '/' && e.target !== query && !e.ctrlKey && !e.metaKey) {
    e.preventDefault();
    query.focus();
  }
});
view(read('cupponsView') === 'list' && innerWidth > 760 ? 'list' : 'grid');
let showPlans;
let featuredPlans = [];
load();
import('./bits.js')
  .then((ui) => {
    showPlans = ui.startStorefront();
    if (ready) showPlans(featuredPlans);
  })
  .catch(() => {
    $('#spotlight .rail')?.remove();
    $('#headline').textContent = 'Digital subscriptions';
  });
state.configReady = api('/config')
  .then((cfg) => {
    state.cfg = cfg;
    setUser(cfg.me);
    if (cfg.maintenance) render();
    if (cfg.maintenance || cfg.demo) {
      $('#notice').hidden = false;
      if (cfg.demo) $('.wrap.bar .brand').after($('#notice'));
      $('#notice').textContent = cfg.demo
        ? 'Demo store'
        : 'Maintenance in progress. Checkout and top-ups are paused.';
    }
  })
  .catch(() => toast('Account service unavailable. Reload to reconnect.'));
