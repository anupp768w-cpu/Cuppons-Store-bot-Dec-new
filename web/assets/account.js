import {
  $,
  state,
  actions,
  esc,
  icon,
  panel,
  onPanelExit,
  dialog,
  current,
  close,
  toast,
  error,
  empty,
  api,
  setUser,
  usd,
  rupees,
  date,
  price,
} from './ui.js';

const action = (name, text, symbol, cls = 'outline') =>
  `<button class="${cls} wide" data-act="${name}">${symbol ? icon(symbol) : ''}${esc(text)}</button>`;
const form = (content, submit) =>
  `<form>${content}<button class="primary wide">${submit}</button></form>`;
const botLink = () =>
  state.cfg.bot
    ? `<a class="telegram wide" target="_blank" rel="noopener" href="https://t.me/${encodeURIComponent(state.cfg.bot)}">${icon('send')} Open Telegram bot</a>`
    : '';
function submit(fn) {
  const version = current();
  $('dialog form').onsubmit = async (e) => {
    e.preventDefault();
    const node = e.currentTarget,
      button = node.querySelector('button');
    if (button.disabled) return;
    button.disabled = true;
    $('.error').textContent = '';
    try {
      await fn(Object.fromEntries(new FormData(node)), version);
    } catch (err) {
      if (current() === version) error(err.message);
    } finally {
      button.disabled = false;
    }
  };
}
async function requireUser(next) {
  await state.configReady;
  if (state.me) return next();
  signIn(next);
}
async function signedIn(next, version) {
  const { me } = await api('/me');
  setUser(me);
  if (version !== current()) return;
  close();
  toast('Signed in');
  if (next) {
    try {
      await next();
    } catch (e) {
      error(e.message);
    }
  }
}
function signIn(next, email = '') {
  panel(
    'Sign in',
    `<p class="muted">Access your wallet, orders and deliveries.</p>
    ${state.cfg.demo ? '<p class="info">Demo only. Use a made-up email and a test password.</p>' : ''}
    ${state.cfg.bot ? action('telegram', 'Continue with Telegram', 'send', 'telegram') + '<div class="split">or</div>' : ''}
    ${form(`<label>Email address<input type="email" name="email" autocomplete="email" value="${esc(email)}" placeholder="you@example.com" required maxlength="150"></label>`, 'Continue with email')}
    <p class="note">New here? Enter your email to create an account.</p>`,
  );
  actions.telegram = () => telegram('login', next);
  submit(async ({ email }, version) => {
    email = email.trim();
    const { exists, otp } = await api('/auth/check', { email });
    if (current() !== version) return;
    panel(
      exists ? 'Welcome back' : 'Create account',
      `
      <div class="between"><span>${esc(email)}</span><button class="text" data-act="editEmail">Change</button></div>
      ${form(
        `${exists ? '' : '<label>Name<input name="name" required autocomplete="name" maxlength="40"></label>'}
      <label>Password<input type="password" name="password" autocomplete="${exists ? 'current' : 'new'}-password" required minlength="8" maxlength="72"></label>
      <p class="note">${exists ? 'Use your store password.' : 'Choose 8 to 72 characters.'}</p>`,
        exists ? 'Sign in' : otp ? 'Send verification code' : 'Create account',
      )}
      ${exists && otp ? '<button class="text" data-act="resetPassword">Forgot password?</button>' : ''}`,
    );
    actions.editEmail = () => signIn(next, email);
    actions.resetPassword = () => {
      panel('Reset password', `<p>Send a reset code to ${esc(email)}?</p>
        ${form('', 'Send code')}<button class="text" data-act="editEmail">Back</button>`);
      submit(async (_, v) => {
        await api('/reset', { email });
        if (current() !== v) return;
        panel('Choose a new password', `<p>Enter the code sent to ${esc(email)} within 10 minutes.</p>
          ${form(`<label>Reset code<input name="code" autocomplete="one-time-code" inputmode="numeric" pattern="[0-9]{6}" required></label>
          <label>New password<input name="password" type="password" minlength="8" maxlength="72" autocomplete="new-password" required></label>`, 'Save password')}
          <button class="text" data-act="editEmail">Back to sign in</button>`);
        submit(async (fields, version) => {
          await api('/reset', { email, ...fields });
          if (current() === version) {
            signIn(next, email);
            toast('Password updated. Sign in again.');
          }
        });
      });
    };
    submit(async (fields, v) => {
      const result = await api(exists ? '/login' : '/signup', { email, ...fields });
      if (!result.verify) return signedIn(next, v);
      if (current() !== v) return;
      panel(
        'Verify your email',
        `<p>Enter the 6-digit code sent to ${esc(email)}. It expires in 10 minutes.</p>
        ${form('<label>Verification code<input name="code" inputmode="numeric" pattern="[0-9]{6}" autocomplete="one-time-code" required></label>', 'Verify email')}
        <button class="text" data-act="editEmail">Start again</button>`,
      );
      submit(async ({ code }, ver) => {
        await api('/verify', { email, code });
        await signedIn(next, ver);
      });
    });
  });
}
async function telegram(mode, next) {
  const version = current();
  const result = await api('/tg/start', { mode });
  if (version !== current()) return;
  const check = panel(
    mode === 'link' ? 'Link Telegram' : 'Sign in with Telegram',
    `
    <p>Open the bot, tap Start and confirm this request. Then return here.</p>
    ${mode === 'link' ? '<div class="info">Your email wallet, orders and payments will move to this Telegram account. Link only your own account.</div>' : ''}
    <a class="telegram wide" href="${esc(result.url)}" target="_blank" rel="noopener">${icon('send')}Open Telegram</a>
    <p class="note">Waiting for confirmation · Link expires in 5 minutes</p>`,
  );
  const until = Date.now() + result.expires_in * 1000;
  async function poll() {
    if (check !== current()) return;
    try {
      if (Date.now() > until) throw new Error('Link expired. Close and start again.');
      const r = await api('/tg/poll', { token: result.token });
      if (r.status === 'done') return await signedIn(next, check);
      if (r.status !== 'pending') throw new Error('Request cancelled or expired. Please start again.');
      setTimeout(poll, 2500);
    } catch (e) {
      if (check === current()) error(e.message);
    }
  }
  setTimeout(poll, 1800);
}
function account() {
  const me = state.me;
  panel(
    'Your account',
    `<div class="flex"><div class="well">${icon('user-round')}</div>
    <div class="grow"><strong>${esc(me.name)}</strong><small>${esc(me.email || me.username || me.id)}</small></div></div>
    ${action('wallet', usd(me.balance_usd) + ' USDT · Wallet', 'wallet', 'soft')}
    ${action('orders', 'My orders', 'package')}
    ${me.telegram ? '<p class="note">Telegram connected</p>' : state.cfg.bot ? action('link', 'Link Telegram', 'send', 'telegram') : ''}
    ${action('support', 'Support', 'headset')}
    <button class="text" data-act="logout">${icon('log-out')}Sign out</button>`,
  );
}
async function orders(offset = 0) {
  const version = current();
  const data = await api('/orders?offset=' + offset);
  if (version !== current()) return;
  panel(
    'My orders',
    `<div class="between"><span class="muted">Most recent first</span>
    <button class="text" data-act="refreshOrders">${icon('refresh-cw')}Refresh</button></div>
    <div>${
      data.orders
        .map(
          (o) => `<button class="line flex" data-act="order" data-id="${esc(o.order_id)}">
      <div class="grow"><strong>${esc(o.name)} × ${o.quantity}</strong><small>${date(o.created_at)} · ${esc(o.order_id)}</small></div>
      <div>${usd(o.usd)} USDT<br><span class="${o.status === 'completed' ? 'success' : 'muted'}">${esc(o.status)}</span></div>${icon('chevron-right')}</button>`,
        )
        .join('') || empty('package-open', 'No orders yet', 'Your purchases will appear here.')
    }</div>
    <div class="between">${offset ? '<button class="text" data-act="newer">Newer</button>' : '<span></span>'}
    ${data.more ? '<button class="text" data-act="older">Older</button>' : ''}</div>`,
    true,
  );
  actions.newer = () => orders(Math.max(0, offset - 20));
  actions.older = () => orders(offset + 20);
  actions.refreshOrders = () => orders(offset);
}
async function order(btn) {
  const version = current();
  const { order: o } = await api('/orders/' + encodeURIComponent(btn.dataset.id));
  if (version !== current()) return;
  panel(
    'Order details',
    `<h3>${esc(o.name)} × ${o.quantity}</h3>
    <p class="muted">${esc(o.order_id)} · ${date(o.created_at)}</p>
    <div class="between"><strong>${esc(o.status.toUpperCase())}</strong>${price(o.usd, o.inr)}</div>
    ${
      o.items?.length
        ? o.items
            .map(
              (item, i) => `<div class="delivery"><pre>${esc(item)}</pre>
      <button class="text" data-act="copy" data-index="${i}">${icon('copy')}Copy delivery</button></div>`,
            )
            .join('')
        : `<div class="info">${o.status === 'failed' ? 'This purchase was unsuccessful.' : o.status === 'completed' ? 'Contact support with your order ID for delivery.' : 'Your payment is reserved. Check back later, or contact support with your order ID.'}</div>`
    }
    ${action('refreshOrders', 'Back to orders', 'arrow-left')}
    <button class="text" data-act="support">Get help</button>`,
  );
  actions.copy = async (b) => {
    try {
      await navigator.clipboard.writeText(o.items[b.dataset.index]);
      b.textContent = 'Copied';
    } catch {
      error('Select the delivery text and copy it manually.');
    }
  };
}
async function wallet() {
  const version = current();
  const [{ me }, history] = await Promise.all([api('/me'), api('/deposits').catch(() => null)]);
  if (version !== current()) return;
  setUser(me);
  panel(
    'Wallet',
    `<div class="balance">Available balance<h3>${usd(me.balance_usd)} USDT</h3><small>≈ ${rupees(me.balance_inr)}</small></div>
    ${action('topUp', 'Add funds', 'plus', 'primary')}
    <div class="between"><strong>Recent top-ups</strong><button class="text" aria-label="Refresh wallet" data-act="wallet">${icon('refresh-cw')}</button></div>
    <div>${
      history?.deposits
        .map(
          (d, i) => `<div class="between line">
      <div class="grow"><strong>${usd(d.usd)} USDT</strong><small>${date(d.created_at)} · ${esc({ razorpay: 'UPI', binancepay: 'Binance Pay', cryptobot: 'CryptoBot' }[d.method] || d.method)}</small></div>
      ${d.has_qr || d.url ? `<button data-act="resume" class="text" data-index="${i}">${d.url ? 'View invoice' : 'View QR'}</button>` : `<span class="muted">${esc(d.status)}</span>`}</div>`,
        )
        .join('') ||
      `<p class="muted">${history ? 'No top-ups yet.' : 'Could not load history. Refresh to retry.'}</p>`
    }</div>`,
  );
  actions.resume = async (b) => {
    const v = current();
    const row = history.deposits[b.dataset.index];
    if (row.method === 'cryptobot' && row.url) return cryptoInvoice(row, wallet);
    const qr = await api('/deposit/' + encodeURIComponent(row.ref) + '/qr');
    if (v === current()) await fund(0, wallet, qr);
  };
}
function cryptoAmount(short, back) {
  const { crypto_min: min, crypto_max: max } = state.cfg;
  const suggested = Math.max(min, Math.min(max, Number(short) || min));
  panel('CryptoBot', form(
    `<label for="crypto-amount">Amount in USDT</label>
    <input id="crypto-amount" name="amount" type="number" inputmode="decimal"
      min="${min}" max="${max}" step="0.000001" value="${suggested}" required>
    <small class="muted">${usd(min)} – ${usd(max)} USDT · Payment verified automatically</small>`,
    'Create invoice',
  ));
  submit(async ({ amount }, v) => {
    const invoice = await api('/cryptobot', { amount });
    if (v === current()) cryptoInvoice(invoice, back);
  });
}

function cryptoInvoice(invoice, back) {
  const v = panel('CryptoBot', `
    <div class="balance">Wallet top-up<h3>${usd(invoice.usd)} USDT</h3>
      <small>Expires ${esc(date(invoice.expires_at))}</small></div>
    <a class="telegram wide" id="crypto-pay" target="_blank" rel="noopener noreferrer" href="${esc(invoice.url)}">
      ${icon('send')} Pay with CryptoBot</a>
    <p class="muted" role="status" id="crypto-status">Waiting for payment. You can close this window and check your wallet later.</p>
    ${action('wallet', 'View wallet', 'wallet')}`);
  const link = $('#crypto-pay');
  const status = $('#crypto-status');
  let timer;
  async function poll() {
    if (v !== current()) return;
    if (Date.now() >= Date.parse(invoice.expires_at)) {
      link.remove();
      status.textContent = 'Checking final status. If you paid, check your wallet before paying again.';
    }
    try {
      const result = await api('/deposit/' + encodeURIComponent(invoice.ref));
      if (v !== current()) return;
      if (result.status === 'paid') {
        setUser(result.me);
        actions.afterFunds = back;
        panel('Payment received', `<p>${usd(invoice.usd)} USDT credited to your wallet.</p>
          ${action('afterFunds', 'Continue', 'check', 'primary')}`);
        return;
      }
      if (result.status === 'closed') {
        link.remove();
        status.textContent = 'This invoice has expired. Check your wallet before trying again.';
        return;
      }
    } catch (err) {
      if (v !== current()) return;
      status.textContent = 'Unable to check payment. Check your wallet before paying again.';
      if (err.status === 401 || err.status === 404) return;
    }
    timer = setTimeout(poll, 5000);
  }
  onPanelExit(() => clearTimeout(timer));
  poll();
}

async function fund(short = 0, back = wallet, initialQR = null, method = null) {
  const version = current();
  const { topup, maintenance } = state.cfg;
  if ((!topup || maintenance) && !initialQR) {
    return panel(
      'Add funds',
      `<p>${maintenance ? 'Payments are paused for maintenance.' : 'Website top-ups are currently unavailable.'}</p>
      ${state.me.telegram ? botLink() : state.cfg.bot ? action('link', 'Link Telegram', 'send', 'telegram') : ''}
      ${action('support', 'Contact support', 'headset')}`,
    );
  }
  if (!initialQR && !method) {
    actions.upiAmount = () => fund(short, back, null, 'upi');
    actions.binanceAmount = () => fund(short, back, null, 'binance');
    actions.cryptoAmount = () => cryptoAmount(short, back);
    return panel('Add funds',
      (state.cfg.upi ? action('upiAmount', 'UPI', 'qr-code', 'primary') : '') +
      (state.cfg.binance ? action('binanceAmount', 'Binance Pay', 'wallet') : '') +
      (state.cfg.cryptobot ? action('cryptoAmount', 'CryptoBot · USDT', 'send', 'telegram') : ''));
  }
  const { mountFunding } = await import('./interactive.js');
  if (version !== current()) return;
  const v = panel('Add funds', '<div id="funding"></div>');
  actions.afterFunds = back;
  onPanelExit(
    mountFunding($('#funding'), {
      cfg: { ...state.cfg, upi: !!initialQR || method === 'upi', binance: method === 'binance' },
      rate: state.rate || state.cfg.rate,
      short,
      api,
      usd,
      rupees,
      initialQR,
      setUser,
      active: () => v === current(),
      dialog,
    }),
  );
}
Object.assign(actions, {
  requireUser,
  account: () => requireUser(account),
  wallet: () => requireUser(wallet),
  orders: () => requireUser(orders),
  order,
  link: () => telegram('link', account),
  topUp: () => fund(),
  fund,
  async logout() {
    await api('/logout', {});
    setUser(null);
    close();
    toast('Signed out');
  },
  support() {
    const support = state.cfg.support;
    panel(
      'Support',
      `<p>For help with a purchase, include the order ID from My orders. Keep passwords and verification codes private.</p>
      ${
        support
          ? `<a class="telegram wide" target="_blank" rel="noopener" href="https://t.me/${encodeURIComponent(support)}">${icon('send')}Contact @${esc(support)}</a>`
          : botLink() || '<p class="note">No support contact is configured.</p>'
      }
      ${action('orders', 'My orders', 'package')}`,
    );
  },
});
