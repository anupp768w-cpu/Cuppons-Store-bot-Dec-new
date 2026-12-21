// Keep wheel, touch and keyboard scrolling native. Only explicit navigation smooth-scrolls.
const root = document.documentElement;
const hero = document.querySelector('.hero');
const header = document.querySelector('header');
const catalog = document.querySelector('#catalog');
const grid = document.querySelector('#products');
const ring = document.querySelector('.track');
const reduced = matchMedia('(prefers-reduced-motion: reduce)');
const mobile = matchMedia('(max-width: 760px)');
export const behavior = () => (reduced.matches ? 'instant' : 'smooth');

export function scrollToTop() {
  if (document.activeElement.matches('.to-top')) {
    header.querySelector('.brand').focus({ preventScroll: true });
  }
  window.scrollTo({ top: 0, behavior: behavior() });
}

export function showCatalog() {
  const target = catalog.getBoundingClientRect().top + window.scrollY - header.offsetHeight;
  // Land just below the header in the state it will have at the destination.
  const willCollapse =
    !reduced.matches &&
    target > 86 &&
    (!mobile.matches ||
      window.scrollY < target ||
      (compact && window.scrollY < target + compactLift + 30));
  const top = Math.max(0, target + (willCollapse ? compactLift : 0));
  window.scrollTo({ top, behavior: behavior() });
}

const clamp = (n) => Math.min(1, Math.max(0, n));
let frame = 0;
let extent = 0;
let heroStart = 0;
let heroHeight = 0;
let catalogTop = 0;
let headerHeight = 0;
let compactLift = 0;
let lastY = 0;
let travel = 0;
let compact = false;
let heroProgress = -1;

function measure() {
  if (headerHeight !== header.offsetHeight) {
    headerHeight = header.offsetHeight;
    root.style.setProperty('--head-height', headerHeight + 'px');
  }
  compactLift = parseFloat(getComputedStyle(root).getPropertyValue('--compact-lift')) || 0;
  heroStart = hero.offsetTop - headerHeight;
  heroHeight = hero.offsetHeight;
  catalogTop = catalog.offsetTop + parseFloat(getComputedStyle(catalog).paddingTop);
  extent = Math.max(0, root.scrollHeight - window.innerHeight);
  schedule();
}
function schedule() {
  if (!frame) frame = requestAnimationFrame(paint);
}
function paint() {
  frame = 0;
  const y = Math.min(extent, Math.max(0, window.scrollY));
  const dy = y - lastY;
  // A short dead zone avoids toggling the mobile header during small finger corrections.
  if (dy) travel = dy * travel > 0 ? travel + dy : dy;
  lastY = y;
  if (reduced.matches || y < 44 || header.querySelector('.brand:focus-visible, .sign:focus-visible')) {
    compact = false;
  } else if (mobile.matches) {
    if (travel < -30) compact = false;
    else if (y > 86 && travel > 22) compact = true;
  } else if (y > 76) compact = true;

  const lift = compact ? compactLift : 0;
  root.classList.toggle('compact', compact);
  root.classList.toggle('raised', y > 6);
  root.classList.toggle('docked', y + headerHeight - lift + 10 >= catalogTop);
  const deep = y > Math.min(420, window.innerHeight * 0.5);
  root.classList.toggle('deep', deep);
  if (deep) ring.style.strokeDashoffset = (1 - clamp(y / extent)).toFixed(4);

  const progress = reduced.matches || !heroHeight ? 0 : clamp((y - heroStart) / heroHeight);
  if (progress !== heroProgress) {
    heroProgress = progress;
    hero.style.setProperty('--exit', progress.toFixed(4));
  }
}

// Only observe new products. Render replaces card elements on save and cart changes.
const seen = new Set();
const active = new Set();
function enter(entries, observer) {
  let stagger = 0;
  let row = null;
  for (const entry of entries) {
    const node = entry.target;
    if (!entry.isIntersecting || !node.isConnected) continue;
    observer.unobserve(node);
    const key = node.dataset.key;
    if (seen.has(key)) continue;
    seen.add(key);
    const { top, height } = entry.boundingClientRect;
    if (reduced.matches || node.contains(document.activeElement) || top < headerHeight) continue;
    // After a large scroll jump, keep content under the pointer immediately readable.
    if (window.scrollY > 0 && top + height < (entry.rootBounds?.bottom ?? window.innerHeight) - 25)
      continue;
    if (row !== top) {
      row = top;
      stagger = 0;
    }
    const delay = Math.min(3, stagger++) * 48;
    const shift = Math.min(34, height * 0.15);
    const anim = node.animate(
      [
        { opacity: 0.16, transform: 'translateY(' + shift + 'px) scale(.975)' },
        { opacity: 1, transform: 'translateY(0) scale(1)' },
      ],
      { duration: 540, delay, fill: 'backwards', easing: 'cubic-bezier(.2,.85,.22,1)' },
    );
    active.add(anim);
    anim.onfinish = anim.oncancel = () => active.delete(anim);
  }
}
let reveal;
function initializeReveal() {
  reveal?.disconnect();
  // Start the motion at the visible edge above the mobile tab bar.
  const covered = document.querySelector('#mobile').offsetHeight;
  if ('IntersectionObserver' in window && Element.prototype.animate) {
    reveal = new IntersectionObserver(enter, {
      rootMargin: '0px 0px -' + covered + 'px 0px',
      threshold: 0.01,
    });
  }
  observeProducts();
}

export function observeProducts() {
  reveal?.disconnect();
  if (reveal) {
    for (const card of grid.querySelectorAll('.card')) {
      if (!seen.has(card.dataset.key)) reveal.observe(card);
    }
  }
  measure();
}
grid.addEventListener('focusin', (event) => {
  const card = event.target.closest('.card');
  for (const anim of active) if (anim.effect.target === card) anim.cancel();
});
reduced.addEventListener('change', () => {
  if (reduced.matches) for (const anim of active) anim.cancel();
  schedule();
});
window.addEventListener('scroll', schedule, { passive: true });
window.addEventListener('resize', measure);
window.addEventListener('pageshow', measure);
header.addEventListener('focusin', schedule);
header.addEventListener('focusout', schedule);
const sizes = new ResizeObserver(measure);
for (const element of [header, hero, document.body]) sizes.observe(element);
mobile.addEventListener('change', initializeReveal);
initializeReveal();
