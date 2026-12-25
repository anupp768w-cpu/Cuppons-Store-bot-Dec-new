-- Run this once in Supabase → SQL Editor

create table if not exists public.users (
  tg_id        bigint primary key,
  username     text,
  first_name   text,
  balance      numeric(18,6) not null default 0 check (balance >= 0),
  total_spent  numeric(18,6) not null default 0,
  is_banned    boolean not null default false,
  created_at   timestamptz not null default now(),
  last_seen    timestamptz not null default now()
);

create table if not exists public.orders (
  id            bigint generated always as identity primary key,
  order_id      text unique not null,
  tg_id         bigint not null references public.users(tg_id),
  product_key   text not null,
  product_name  text,
  quantity      int not null,
  held          numeric(18,6) not null default 0,   -- amount reserved from user wallet
  cost_usdt     numeric(18,6),                       -- what CupponHub charged you
  charged       numeric(18,6),                       -- what the user finally paid
  api_order_id  text,
  idem_key      text unique not null,
  status        text not null default 'pending',     -- pending | completed | failed | review
  items         jsonb,
  error         text,
  created_at    timestamptz not null default now(),
  completed_at  timestamptz
);

create index if not exists orders_user_idx on public.orders (tg_id, created_at desc);
create index if not exists orders_status_idx on public.orders (status);

-- Lock tables from the public/anon key. The bot uses the service_role key (bypasses RLS).
alter table public.users  enable row level security;
alter table public.orders enable row level security;

-- Atomic wallet change. Raises 'insufficient_balance' if balance would go below zero.
create or replace function public.adjust_balance(
  p_tg_id bigint, p_amount numeric, p_spent numeric default 0
) returns numeric
language plpgsql security definer set search_path = public as $$
declare nb numeric;
begin
  update users
     set balance = balance + p_amount,
         total_spent = total_spent + p_spent
   where tg_id = p_tg_id
   returning balance into nb;
  if nb is null then raise exception 'user_not_found'; end if;
  return nb;
exception when check_violation then
  raise exception 'insufficient_balance';
end $$;

create or replace function public.bot_stats() returns json
language sql security definer set search_path = public as $$
  select json_build_object(
    'users',    (select count(*) from users),
    'orders',   (select count(*) from orders where status = 'completed'),
    'review',   (select count(*) from orders where status = 'review'),
    'revenue',  (select coalesce(sum(charged),0)  from orders where status = 'completed'),
    'cost',     (select coalesce(sum(cost_usdt),0) from orders where status = 'completed'),
    'balances', (select coalesce(sum(balance),0) from users)
  );
$$;

revoke all on function public.adjust_balance(bigint, numeric, numeric) from public, anon, authenticated;
revoke all on function public.bot_stats() from public, anon, authenticated;


-- ═══════════ v2: referrals, deposits, per-product markup ═══════════
alter table public.users add column if not exists referred_by bigint;
alter table public.users add column if not exists referral_earned numeric(18,6) not null default 0;
create index if not exists users_ref_idx on public.users (referred_by);

create table if not exists public.deposits (
  payment_ref  text primary key,                 -- our order id sent to the crypto gateway
  tg_id        bigint not null references public.users(tg_id),
  amount       numeric(18,6) not null,
  status       text not null default 'creating', -- creating|waiting|confirming|finished|partially_paid|failed|expired|refunded
  invoice_id   text,
  invoice_url  text,
  credited     boolean not null default false,
  created_at   timestamptz not null default now(),
  credited_at  timestamptz
);
create index if not exists deposits_user_idx on public.deposits (tg_id, created_at desc);

create table if not exists public.product_markups (
  product_key    text primary key,
  markup_percent numeric(8,2) not null check (markup_percent >= 0)
);

alter table public.deposits        enable row level security;
alter table public.product_markups enable row level security;

create or replace function public.bot_stats() returns json
language sql security definer set search_path = public as $$
  select json_build_object(
    'users',    (select count(*) from users),
    'orders',   (select count(*) from orders where status = 'completed'),
    'review',   (select count(*) from orders where status = 'review'),
    'revenue',  (select coalesce(sum(charged),0)  from orders where status = 'completed'),
    'cost',     (select coalesce(sum(cost_usdt),0) from orders where status = 'completed'),
    'balances', (select coalesce(sum(balance),0) from users),
    'deposits', (select coalesce(sum(amount),0) from deposits where credited),
    'referrals',(select coalesce(sum(referral_earned),0) from users)
  );
$$;
revoke all on function public.bot_stats() from public, anon, authenticated;


-- ═══════════ v3: self-hosted UPI gateway ═══════════
alter table public.deposits add column if not exists method     text not null default 'crypto';
alter table public.deposits add column if not exists inr_amount numeric(12,2);
alter table public.deposits add column if not exists expires_at timestamptz;
alter table public.deposits add column if not exists utr        text;

-- one UTR can only ever credit once
create unique index if not exists deposits_utr_uq on public.deposits (utr) where utr is not null;
-- two pending UPI payments can never share the same exact amount (that's how we match them)
create unique index if not exists deposits_upi_pending_uq on public.deposits (inr_amount)
  where method = 'upi' and status = 'waiting';

create table if not exists public.settings (key text primary key, value text not null);
alter table public.settings enable row level security;


-- ═══════════ v13: audit log, promo codes ═══════════
create table if not exists public.audit_log (
  id     bigint generated always as identity primary key,
  at     timestamptz not null default now(),
  actor  text not null,            -- 'bot:<tg_id>' or 'web'
  action text not null,
  target text,
  detail text
);
create index if not exists audit_log_at_idx on public.audit_log (at desc);

create table if not exists public.promo_codes (
  code        text primary key,
  amount_usd  numeric(18,6) not null check (amount_usd > 0),
  max_uses    int not null default 1 check (max_uses > 0),
  used        int not null default 0,
  expires_at  timestamptz,
  active      boolean not null default true,
  created_at  timestamptz not null default now()
);
create table if not exists public.promo_redemptions (
  code    text not null references public.promo_codes(code) on delete cascade,
  tg_id   bigint not null references public.users(tg_id),
  amount  numeric(18,6) not null,
  at      timestamptz not null default now(),
  primary key (code, tg_id)
);
alter table public.audit_log         enable row level security;
alter table public.promo_codes       enable row level security;
alter table public.promo_redemptions enable row level security;

-- Atomic, once-per-user redemption. Raises: code_invalid | code_inactive | code_expired | code_used_up | code_already_used
create or replace function public.redeem_promo(p_code text, p_tg_id bigint)
returns json language plpgsql security definer set search_path = public as $$
declare pc promo_codes%rowtype; nb numeric;
begin
  select * into pc from promo_codes where code = upper(trim(p_code)) for update;
  if not found then raise exception 'code_invalid'; end if;
  if not pc.active then raise exception 'code_inactive'; end if;
  if pc.expires_at is not null and pc.expires_at < now() then raise exception 'code_expired'; end if;
  if pc.used >= pc.max_uses then raise exception 'code_used_up'; end if;
  begin
    insert into promo_redemptions(code, tg_id, amount) values (pc.code, p_tg_id, pc.amount_usd);
  exception when unique_violation then raise exception 'code_already_used';
  end;
  update promo_codes set used = used + 1 where code = pc.code;
  update users set balance = balance + pc.amount_usd where tg_id = p_tg_id returning balance into nb;
  if nb is null then raise exception 'user_not_found'; end if;
  return json_build_object('amount', pc.amount_usd, 'balance', nb);
end $$;
revoke all on function public.redeem_promo(text, bigint) from public, anon, authenticated;


-- ═══════════ v19: Binance Pay deposits (user submits the Order ID) ═══════════
-- no special amount is needed any more. The Binance transactionId is stored in deposits.utr, whose unique index
-- (deposits_utr_uq, from v3) makes every Binance payment credit only once.
-- If you ran an earlier v19 draft that created this index, drop it:
drop index if exists public.deposits_bp_pending_uq;


-- ═══════════ v27: Stop Alerts + join-group reminders (safe to re-run) ═══════════
alter table public.users add column if not exists alerts_off boolean not null default false;      -- user pressed "Stop Alerts"
alter table public.users add column if not exists join_nudged_at timestamptz;                      -- join-group message sent / already a member
-- Optional: do NOT send the join reminder to users who exist today (only to users who start the bot from now on):
-- update public.users set join_nudged_at = now() where join_nudged_at is null;


-- ═══════════ v28: promo codes only for users who have deposited ═══════════
-- (deposit bonus needs no schema change: it is stored in `settings`)
create or replace function public.redeem_promo(p_code text, p_tg_id bigint)
returns json language plpgsql security definer set search_path = public as $$
declare pc promo_codes%rowtype; nb numeric;
begin
  if not exists (select 1 from deposits where tg_id = p_tg_id and credited) then raise exception 'deposit_required'; end if;
  select * into pc from promo_codes where code = upper(trim(p_code)) for update;
  if not found then raise exception 'code_invalid'; end if;
  if not pc.active then raise exception 'code_inactive'; end if;
  if pc.expires_at is not null and pc.expires_at < now() then raise exception 'code_expired'; end if;
  if pc.used >= pc.max_uses then raise exception 'code_used_up'; end if;
  begin
    insert into promo_redemptions(code, tg_id, amount) values (pc.code, p_tg_id, pc.amount_usd);
  exception when unique_violation then raise exception 'code_already_used';
  end;
  update promo_codes set used = used + 1 where code = pc.code;
  update users set balance = balance + pc.amount_usd where tg_id = p_tg_id returning balance into nb;
  if nb is null then raise exception 'user_not_found'; end if;
  return json_build_object('amount', pc.amount_usd, 'balance', nb);
end $$;
revoke all on function public.redeem_promo(text, bigint) from public, anon, authenticated;


-- ═══════════ v32 (removed): the unique-amount index is not used any more. If you already ran it, you may drop it (optional):
-- drop index if exists public.deposits_bp_wait_uq;


-- v41: per-user language (Language button)
alter table public.users add column if not exists lang text;


-- ═══════════ v47: website accounts (email + password) — safe to re-run ═══════════
-- An e-mail account gets its own wallet row in public.users with a NEGATIVE tg_id (= -web_accounts.id).
-- When the customer connects Telegram, the wallet / orders / deposits move to the real Telegram id.
create table if not exists public.web_accounts (
  id         bigint generated always as identity primary key,
  email      text not null unique,
  name       text,
  pass_hash  text not null,
  tg_id      bigint,
  created_at timestamptz not null default now()
);
create index if not exists web_accounts_tg_idx on public.web_accounts (tg_id);
alter table public.web_accounts enable row level security;

-- ═══════════ v53: source tracking, funnel events, pending purchase (safe to re-run) ═══════════
alter table public.users add column if not exists source text;               -- first-touch traffic source (start=src_<code>)
alter table public.users add column if not exists source_at timestamptz;
alter table public.users add column if not exists pending_product_key text;  -- product the user tried to buy with low balance
alter table public.users add column if not exists pending_qty int;
alter table public.users add column if not exists pending_at timestamptz;
create index if not exists users_source_idx on public.users (source);

create table if not exists public.funnel_events (
  id          bigint generated always as identity primary key,
  tg_id       bigint not null,
  event       text not null,          -- start | product_view | deposit_started | deposit_credited | order_completed
  source      text,
  product_key text,
  amount      numeric(18,6),
  meta        jsonb,
  created_at  timestamptz not null default now()
);
create index if not exists funnel_events_user_idx on public.funnel_events (tg_id, created_at desc);
create index if not exists funnel_events_event_idx on public.funnel_events (event, created_at desc);
alter table public.funnel_events enable row level security;

-- ═══ v56 storefront upgrade (existing v55 databases run from here to EOF) ═══
begin;

-- Email account and initial wallet are a single unit.
create or replace function public.web_create_account(p_email text, p_name text, p_hash text)
returns bigint language plpgsql security invoker set search_path = public as $$
declare aid bigint;
begin
  insert into web_accounts(email,name,pass_hash)
    values(p_email,p_name,p_hash) returning id into aid;
  insert into users(tg_id,first_name) values(-aid,p_name);
  update web_accounts set tg_id=-aid where id=aid;
  return aid;
end $$;

-- Serialize links on both wallets. Do not move a live reservation.
create or replace function public.web_link_wallet(p_account bigint, p_telegram bigint)
returns void language plpgsql security invoker set search_path = public as $$
declare old_id bigint; w users%rowtype;
begin
  select tg_id into old_id from web_accounts where id=p_account for update;
  if old_id is distinct from -p_account or p_telegram <= 0 then
    raise exception 'link_conflict';
  end if;
  select * into strict w from users where tg_id=old_id and not is_banned for update;
  perform 1 from users where tg_id=p_telegram and not is_banned for update;
  if not found or exists(select from web_accounts where tg_id=p_telegram) then
    raise exception 'link_conflict';
  end if;
  if exists(select from orders where tg_id=old_id and status in ('pending','review')) then
    raise exception 'order_in_progress';
  end if;
  update users set balance=balance+w.balance, total_spent=total_spent+w.total_spent
    where tg_id=p_telegram;
  update users set balance=0,total_spent=0 where tg_id=old_id;
  update orders set tg_id=p_telegram where tg_id=old_id;
  update deposits set tg_id=p_telegram where tg_id=old_id;
  update web_accounts set tg_id=p_telegram where id=p_account;
end $$;

-- Also used when opening a top-up. Protects in-flight requests during account linking.
create or replace function public.web_lock_wallet(p_uid bigint)
returns void language plpgsql security invoker set search_path = public as $$
begin
  perform 1 from users where tg_id=p_uid and not is_banned for update;
  if not found or (p_uid < 0 and not exists
    (select from web_accounts where id=-p_uid and tg_id=p_uid)) then
    raise exception 'wallet_changed';
  end if;
end $$;

create or replace function public.web_reserve_order(
  p_uid bigint, p_id text, p_idem text, p_key text, p_name text, p_qty int, p_held numeric
) returns jsonb language plpgsql security invoker set search_path = public as $$
declare o orders%rowtype;
begin
  perform web_lock_wallet(p_uid);
  select * into o from orders where idem_key=p_idem;
  if found then
    if o.tg_id<>p_uid or o.product_key<>p_key or o.quantity<>p_qty then
      raise exception 'ref_conflict';
    end if;
    return jsonb_build_object('created',false,'order',to_jsonb(o));
  end if;
  if p_qty<1 or p_held<=0 or p_held='NaN'::numeric then raise exception 'invalid_amount'; end if;
  insert into orders(tg_id,order_id,idem_key,product_key,product_name,quantity,held)
    values(p_uid,p_id,p_idem,p_key,p_name,p_qty,p_held) returning * into o;
  perform adjust_balance(p_uid,-o.held,0);
  return jsonb_build_object('created',true,'order',to_jsonb(o));
end $$;

-- The supplier is called outside SQL. Replaying settlement can never refund or charge twice.
create or replace function public.web_finish_order(
  p_id text, p_status text, p_error text default null, p_items jsonb default null,
  p_cost numeric default null, p_charge numeric default null, p_supplier text default null
) returns jsonb language plpgsql security invoker set search_path = public as $$
declare o orders%rowtype; nb numeric;
begin
  select * into strict o from orders where order_id=p_id and order_id like 'WB%' for update;
  if o.status <> 'pending' then
    return jsonb_build_object('changed',false,'order',to_jsonb(o));
  end if;
  if p_status='completed' then
    if p_charge is null or p_charge<0 or p_charge>o.held or p_cost is null or p_cost<0
        or jsonb_typeof(p_items) is distinct from 'array' then raise exception 'invalid_settlement'; end if;
    nb := adjust_balance(o.tg_id,o.held-p_charge,p_charge);
    update orders set status=p_status,items=p_items,cost_usdt=p_cost,charged=p_charge,
      api_order_id=p_supplier,completed_at=now() where id=o.id returning * into o;
  elsif p_status in ('failed','review') then
    if p_status='failed' then nb := adjust_balance(o.tg_id,o.held,0); end if;
    update orders set status=p_status,error=p_error where id=o.id returning * into o;
  else raise exception 'invalid_status';
  end if;
  return jsonb_build_object('changed',true,'order',to_jsonb(o),'balance',nb);
end $$;

create or replace function public.web_open_deposit(
  p_uid bigint,p_ref text,p_inr numeric,p_usd numeric,p_exp timestamptz
) returns void language plpgsql security invoker set search_path = public as $$
begin
  perform web_lock_wallet(p_uid);
  if p_inr<=0 or p_usd<=0 then raise exception 'invalid_amount'; end if;
  insert into deposits(payment_ref,tg_id,method,status,inr_amount,amount,expires_at)
    values(p_ref,p_uid,'razorpay','creating',p_inr,p_usd,p_exp);
end $$;

-- Only after a server-side Razorpay check for a captured payment of the exact amount.
create or replace function public.web_credit_deposit(p_ref text,p_utr text,p_bonus numeric,p_uid bigint)
returns jsonb language plpgsql security invoker set search_path = public as $$
declare d deposits%rowtype; nb numeric;
begin
  perform 1 from users where tg_id=p_uid for update;
  select * into strict d from deposits where payment_ref=p_ref and method='razorpay' for update;
  if d.credited then return null; end if;
  if d.tg_id<>p_uid then raise exception 'wallet_changed'; end if;
  if p_bonus<0 or coalesce(p_utr,'')='' then raise exception 'invalid_credit'; end if;
  update deposits set credited=true,credited_at=now(),status='finished',utr=p_utr
    where payment_ref=p_ref returning * into d;
  nb := adjust_balance(d.tg_id,d.amount+p_bonus,0);
  return jsonb_build_object('deposit',to_jsonb(d),'balance',nb);
end $$;

revoke all on function web_create_account(text,text,text), web_link_wallet(bigint,bigint),
  web_lock_wallet(bigint), web_reserve_order(bigint,text,text,text,text,int,numeric),
  web_finish_order(text,text,text,jsonb,numeric,numeric,text),
  web_open_deposit(bigint,text,numeric,numeric,timestamptz),
  web_credit_deposit(text,text,numeric,bigint) from public,anon,authenticated;
grant execute on function web_create_account(text,text,text), web_link_wallet(bigint,bigint),
  web_lock_wallet(bigint), web_reserve_order(bigint,text,text,text,text,int,numeric),
  web_finish_order(text,text,text,jsonb,numeric,numeric,text),
  web_open_deposit(bigint,text,numeric,numeric,timestamptz),
  web_credit_deposit(text,text,numeric,bigint) to service_role;
grant execute on function public.adjust_balance(bigint,numeric,numeric) to service_role;
notify pgrst, 'reload schema';
commit;
-- Run after v56. Only the server may submit a verified incoming Binance Pay transfer.
begin;
create or replace function public.web_credit_binance(
  p_uid bigint, p_ref text default null, p_utr text default null,
  p_usd numeric default null, p_bonus numeric default 0
) returns jsonb language plpgsql security invoker set search_path = public as $$
declare d deposits%rowtype; nb numeric;
begin
  perform web_lock_wallet(p_uid);
  -- Check wallet eligibility and migration availability before displaying a Pay ID.
  if p_ref is null and p_utr is null and p_usd is null then
    return jsonb_build_object('ready',true);
  end if;
  if coalesce(p_ref,'')='' or coalesce(p_utr,'')='' or p_usd is null or p_usd<=0
     or p_bonus is null or p_bonus<0 or p_usd<>round(p_usd,6) then
    raise exception 'invalid_credit';
  end if;
  -- The existing deposits_utr_uq index covers both Telegram and web transfers.
  insert into deposits(payment_ref,tg_id,method,status,amount,utr,credited,credited_at)
    values(p_ref,p_uid,'binancepay','finished',p_usd,p_utr,true,now()) returning * into d;
  nb := adjust_balance(p_uid,p_usd+p_bonus,0);
  return jsonb_build_object('deposit',to_jsonb(d),'balance',nb);
end $$;
revoke all on function web_credit_binance(bigint,text,text,numeric,numeric) from public,anon,authenticated;
grant execute on function web_credit_binance(bigint,text,text,numeric,numeric) to service_role;
commit;

-- V60. Run after the existing V59 schema, before switching application workers.
begin;
create or replace function public.store_consume_bonus(p_uid bigint,p_bonus numeric)
returns numeric language plpgsql security invoker set search_path = public as $$
declare ids jsonb;
begin
  if p_bonus is null or p_bonus<=0 then return 0; end if;
  select value::jsonb into ids from settings where key='deposit_bonus_elig' for update;
  if ids is null or not ids @> jsonb_build_array(p_uid) then return 0; end if;
  update settings set value=coalesce((select jsonb_agg(x) from jsonb_array_elements(ids) as a(x)
    where x<>to_jsonb(p_uid)), '[]'::jsonb)::text where key='deposit_bonus_elig';
  return p_bonus;
end $$;

create or replace function public.store_offer_bonus(p_uid bigint)
returns void language plpgsql security invoker set search_path = public as $$
begin
  insert into settings(key,value) values('deposit_bonus_elig',jsonb_build_array(p_uid)::text)
    on conflict(key) do update set value=(settings.value::jsonb || excluded.value::jsonb)::text
    where not settings.value::jsonb @> excluded.value::jsonb;
end $$;

create or replace function public.store_finish_order(
  p_id text, p_status text, p_error text default null, p_items jsonb default null,
  p_cost numeric default null, p_charge numeric default null, p_supplier text default null
) returns jsonb language plpgsql security invoker set search_path = public as $$
declare o orders%rowtype; nb numeric;
begin
  select * into strict o from orders where order_id=p_id and left(order_id,2) in ('AP','CH') for update;
  if o.status <> 'pending' then
    return jsonb_build_object('changed',false,'order',to_jsonb(o));
  end if;
  if p_status='completed' then
    if p_charge is null or p_charge<0 or p_charge>o.held or p_cost is null or p_cost<0
        or jsonb_typeof(p_items) is distinct from 'array' or jsonb_array_length(p_items)<>o.quantity then raise exception 'invalid_settlement'; end if;
    nb := adjust_balance(o.tg_id,o.held-p_charge,p_charge);
    update orders set status=p_status,items=p_items,cost_usdt=p_cost,charged=p_charge,
      api_order_id=p_supplier,completed_at=now() where id=o.id returning * into o;
  elsif p_status in ('failed','review') then
    if p_status='failed' then nb := adjust_balance(o.tg_id,o.held,0); end if;
    update orders set status=p_status,error=p_error where id=o.id returning * into o;
  else raise exception 'invalid_status';
  end if;
  return jsonb_build_object('changed',true,'order',to_jsonb(o),'balance',nb);
end $$;

create or replace function public.store_credit_deposit(p_ref text,p_utr text,p_bonus numeric,p_uid bigint)
returns jsonb language plpgsql security invoker set search_path = public as $$
declare d deposits%rowtype; nb numeric;
begin
  perform 1 from users where tg_id=p_uid for update;
  select * into strict d from deposits where payment_ref=p_ref for update;
  if d.credited then return null; end if;
  if d.tg_id<>p_uid then raise exception 'wallet_changed'; end if;
  if p_bonus<0 or coalesce(p_utr,'')='' then raise exception 'invalid_credit'; end if;
  p_bonus := store_consume_bonus(p_uid,p_bonus);
  update deposits set credited=true,credited_at=now(),status='finished',utr=p_utr
    where payment_ref=p_ref returning * into d;
  nb := adjust_balance(d.tg_id,d.amount+p_bonus,0);
  return jsonb_build_object('deposit',to_jsonb(d),'balance',nb,'bonus',p_bonus);
end $$;

create or replace function public.web_credit_binance(
  p_uid bigint, p_ref text default null, p_utr text default null,
  p_usd numeric default null, p_bonus numeric default 0
) returns jsonb language plpgsql security invoker set search_path = public as $$
declare d deposits%rowtype; nb numeric;
begin
  perform web_lock_wallet(p_uid);
  -- Check wallet eligibility and migration availability before displaying a Pay ID.
  if p_ref is null and p_utr is null and p_usd is null then
    return jsonb_build_object('ready',true);
  end if;
  if coalesce(p_ref,'')='' or coalesce(p_utr,'')='' or p_usd is null or p_usd<=0
     or p_bonus is null or p_bonus<0 or p_usd<>round(p_usd,6) then
    raise exception 'invalid_credit';
  end if;
  -- The existing deposits_utr_uq index covers both Telegram and web transfers.
  insert into deposits(payment_ref,tg_id,method,status,amount,utr,credited,credited_at)
    values(p_ref,p_uid,'binancepay','finished',p_usd,p_utr,true,now()) returning * into d;
  p_bonus := store_consume_bonus(p_uid,p_bonus);
  nb := adjust_balance(p_uid,p_usd+p_bonus,0);
  return jsonb_build_object('deposit',to_jsonb(d),'balance',nb,'bonus',p_bonus);
end $$;

revoke all on function store_finish_order(text,text,text,jsonb,numeric,numeric,text),
 store_credit_deposit(text,text,numeric,bigint), store_consume_bonus(bigint,numeric),
 store_offer_bonus(bigint),web_credit_binance(bigint,text,text,numeric,numeric) from public,anon,authenticated;
grant execute on function store_finish_order(text,text,text,jsonb,numeric,numeric,text),
 store_credit_deposit(text,text,numeric,bigint), store_consume_bonus(bigint,numeric),
 store_offer_bonus(bigint),web_credit_binance(bigint,text,text,numeric,numeric) to service_role;
create or replace function public.web_reset_password(p_id bigint,p_old text,p_new text)
returns boolean language plpgsql security invoker set search_path = public as $$
begin
  update web_accounts set pass_hash=p_new where id=p_id and pass_hash=p_old;
  return found;
end $$;
revoke all on function web_reset_password(bigint,text,text) from public,anon,authenticated;
grant execute on function web_reset_password(bigint,text,text) to service_role;
-- Startup guard: never accept a payment with only the old settlement functions installed.
create or replace function public.store_ready_v60()
returns boolean language sql security invoker set search_path=public as $$
 select to_regprocedure('public.web_reserve_order(bigint,text,text,text,text,integer,numeric)') is not null
    and to_regprocedure('public.store_credit_deposit(text,text,numeric,bigint)') is not null
    and to_regprocedure('public.store_finish_order(text,text,text,jsonb,numeric,numeric,text)') is not null;
$$;
revoke all on function store_ready_v60() from public,anon,authenticated;
grant execute on function store_ready_v60() to service_role;
notify pgrst, 'reload schema';
commit;

-- V61. For existing V60 stores, run once in the Supabase SQL Editor.
-- Keep store_inventory out of the Data API's exposed schemas.
begin;
create schema if not exists store_inventory;
revoke all on schema store_inventory from public, anon, authenticated;
grant usage on schema store_inventory to service_role;

create table if not exists store_inventory.products (
  key text primary key default ('own_' || left(replace(gen_random_uuid()::text,'-',''),16)),
  name text not null check (length(btrim(name)) between 1 and 80),
  category text not null check (length(btrim(category)) between 1 and 28),
  description text not null default '' check (length(description)<=400),
  price numeric(14,6) not null check (price>0 and price<=99999999),
  cost numeric(14,6) not null check (cost>=0 and cost<=99999999),
  max_qty integer not null check (max_qty between 1 and 100),
  low_at integer not null check (low_at between 0 and 100000),
  active boolean not null default false,
  reseller boolean not null default false,
  launched boolean not null default false,
  available integer not null default 0 check (available>=0),
  sold integer not null default 0 check (sold>=0),
  paused_count integer not null default 0,
  revision bigint not null default 1,
  created_at timestamptz not null default now()
);

create table if not exists store_inventory.units (
  id bigint generated always as identity primary key,
  key text not null references store_inventory.products(key),
  batch text not null,
  body text,
  fingerprint bytea not null unique,
  created_at timestamptz not null default now(),
  order_id text references public.orders(order_id),
  withdrawn boolean not null default false,
  check ((body is null) = (order_id is not null or withdrawn)),
  check (not withdrawn or order_id is null)
);
create index if not exists units_ready on store_inventory.units(key,id) where body is not null;
create index if not exists units_batch on store_inventory.units(key,batch);

-- Coalesce changes while a notification is pending. No fulfillment content here.
create table if not exists store_inventory.alerts (
  key text not null references store_inventory.products(key),
  topic text not null check (topic in ('admin','supply','price')),
  kind text not null,
  added int not null default 0,
  old_price numeric,
  pending boolean not null default true,
  changed_at timestamptz not null default now(),
  last_sent timestamptz,
  lease uuid,
  leased_until timestamptz,
  primary key(key,topic)
);
alter table store_inventory.products enable row level security;
alter table store_inventory.units enable row level security;
alter table store_inventory.alerts enable row level security;
revoke all on all tables in schema store_inventory from public,anon,authenticated;
grant select,insert,update on all tables in schema store_inventory to service_role;
grant usage on all sequences in schema store_inventory to service_role;
grant insert on public.audit_log, public.orders to service_role;

create or replace function store_inventory.queue_changes()
returns trigger language plpgsql security invoker set search_path=store_inventory,pg_catalog as $$
declare gain int := new.available-case when old.active then old.available else old.paused_count end;
begin
  if not new.active then
    update alerts set pending=false, lease=null where key=new.key and pending;
    return new;
  end if;
  if new.available=0 then
    update alerts set pending=false, lease=null where key=new.key and topic<>'admin' and pending;
  elsif gain>0 then
    insert into alerts as a(key,topic,kind,added)
      values(new.key,'supply',case when not old.launched then 'new'
        when new.available=gain then 'restock' else 'stock' end,
        gain)
    on conflict(key,topic) do update set
      kind=case when a.pending and a.lease is null then a.kind else excluded.kind end,
      added=least(new.available,excluded.added+case when a.pending and a.lease is null then a.added else 0 end),
      pending=true,changed_at=now(),lease=null,leased_until=null;
  end if;
  if new.available>new.low_at then
    update alerts set pending=false, lease=null where key=new.key and topic='admin' and pending;
  elsif not old.active or old.available>old.low_at or (new.available=0)<>(old.available=0) then
    insert into alerts(key,topic,kind)
      values(new.key,'admin',case when new.available=0 then 'out' else 'low' end)
    on conflict(key,topic) do update set kind=excluded.kind,pending=true,changed_at=now(),lease=null,leased_until=null;
  end if;
  if old.active and new.available>0 and new.price<old.price then
    insert into alerts as a(key,topic,kind,old_price) values(new.key,'price','price',old.price)
    on conflict(key,topic) do update set
      old_price=case when a.pending and a.lease is null then a.old_price else old.price end,
      pending=true,changed_at=now(),lease=null,leased_until=null;
  elsif new.price>old.price then
    update alerts set pending=false, lease=null where key=new.key and topic='price' and pending;
  end if;
  return new;
end $$;
drop trigger if exists queue_changes on store_inventory.products;
create trigger queue_changes after update on store_inventory.products
  for each row execute function store_inventory.queue_changes();

create or replace function public.stock_list(p_key text default null, p_admin boolean default false)
returns jsonb language sql stable security invoker set search_path=store_inventory,pg_catalog as $$
  select coalesce(jsonb_agg(case when p_admin then to_jsonb(p)
    else to_jsonb(p)-array['cost','low_at','sold','revision','created_at','launched','paused_count'] end
    order by p.created_at desc,p.key),'[]'::jsonb)
  from products p where (p_admin or p.active) and (p_key is null or p.key=p_key)
$$;

create or replace function public.stock_batches(p_key text)
returns jsonb language sql stable security invoker set search_path=store_inventory,pg_catalog as $$
  select coalesce(jsonb_agg(to_jsonb(b) order by b.created_at desc),'[]'::jsonb) from (
    select batch,min(created_at) created_at,count(body) ready,count(order_id) sold,
           count(*) filter(where withdrawn) withdrawn
      from units where key=p_key group by batch
  ) b
$$;

create or replace function public.stock_manage(p_action text,p_key text,p_data jsonb,p_actor text)
returns jsonb language plpgsql security invoker set search_path=store_inventory,pg_catalog as $$
declare p products%rowtype; n int:=0; total int:=0; b text;
begin
  if p_action='create' then
    insert into products(name,category,description,price,cost,max_qty,low_at)
    values(p_data->>'name',p_data->>'category',coalesce(p_data->>'description',''),
      (p_data->>'price')::numeric,(p_data->>'cost')::numeric,
      (p_data->>'max_qty')::int,(p_data->>'low_at')::int) returning * into p;
  else
    select * into p from products where key=p_key for update;
    if not found then raise exception 'unknown_product'; end if;
    if p_action='edit' then
      if p.revision is distinct from (p_data->>'revision')::bigint then raise exception 'stale_edit'; end if;
      update products set name=p_data->>'name',category=p_data->>'category',
        description=coalesce(p_data->>'description',''),price=(p_data->>'price')::numeric,
        cost=(p_data->>'cost')::numeric,max_qty=(p_data->>'max_qty')::int,
        low_at=(p_data->>'low_at')::int, revision=revision+1 where key=p_key;
    elsif p_action in ('publish','pause') then
      if p_action='publish' and p.available=0 then raise exception 'empty_stock'; end if;
      update products set active=(p_action='publish'),launched=(launched or p_action='publish'),
        paused_count=case when p_action='pause' then available else paused_count end
        where key=p_key and active<>(p_action='publish');
    elsif p_action in ('api_on','api_off') then
      update products set reseller=(p_action='api_on') where key=p_key;
    elsif p_action='import' then
      total:=jsonb_array_length(p_data->'items');
      if total is null or total not between 1 and 500 or exists (
          select from jsonb_array_elements(p_data->'items') elem where jsonb_typeof(elem)<>'string'
          or length(btrim(elem#>>'{}', E' \r\n\t')) not between 1 and 2000
      ) then raise exception 'bad_batch'; end if;
      b:=left(replace(gen_random_uuid()::text,'-',''),16);
      insert into units(key,batch,body,fingerprint)
        select p_key,b,val,sha256(convert_to(val,'UTF8')) from (
          select btrim(item,E' \r\n\t') val,pos
          from jsonb_array_elements_text(p_data->'items') with ordinality as t(item,pos)
        ) s order by pos on conflict(fingerprint) do nothing;
      get diagnostics n=row_count;
      if n>0 then update products set available=available+n where key=p_key; end if;
    elsif p_action='withdraw' then
      b:=p_data->>'batch';
      update units set withdrawn=true,body=null where key=p_key and batch=b and body is not null;
      get diagnostics n=row_count;
      if n=0 then raise exception 'empty_batch'; end if;
      update products set available=available-n,paused_count=least(paused_count,available-n) where key=p_key;
    else
      raise exception 'bad_action';
    end if;
  end if;
  insert into public.audit_log(actor,action,target,detail)
    values(p_actor,'stock_'||p_action,p.key,concat('count=',n,' batch=',b));
  return jsonb_build_object('key',p.key,'count',n,'duplicates',greatest(0,total-n),'batch',b);
end $$;

-- The order, wallet, FIFO allocation, inventory count and notifications commit together.
create or replace function public.stock_buy(p_uid bigint,p_key text,p_qty integer,p_price numeric,
  p_id text,p_idem text,p_api boolean)
returns jsonb language plpgsql security invoker set search_path=store_inventory,pg_catalog as $$
declare p products%rowtype; o public.orders%rowtype; ids bigint[]; goods jsonb; nb numeric; due numeric;
begin
  perform public.web_lock_wallet(p_uid);
  select * into o from public.orders where idem_key=p_idem;
  if found then
    if o.tg_id<>p_uid or o.product_key<>p_key or o.quantity<>p_qty then raise exception 'ref_conflict'; end if;
    return jsonb_build_object('changed',false,'order',to_jsonb(o));
  end if;
  select * into p from products where key=p_key for update;
  if not found or not p.active or (coalesce(p_api,true) and not p.reseller) or p_qty is null
      or p_qty not between 1 and least(p.max_qty,p.available) then raise exception 'stock_changed'; end if;
  if p.price is distinct from p_price then raise exception 'price_changed'; end if;
  select array_agg(id order by id),jsonb_agg(body order by id) into ids,goods from (
    select id,body from units where key=p_key and body is not null order by id limit p_qty for update
  ) chosen;
  if cardinality(ids) is distinct from p_qty then raise exception 'stock_changed'; end if;
  due:=p.price*p_qty;
  nb:=public.adjust_balance(p_uid,-due,due);
  insert into public.orders(order_id,tg_id,product_key,product_name,quantity,held,cost_usdt,
    charged,idem_key,status,items,completed_at)
  values(p_id,p_uid,p_key,p.name,p_qty,due,p.cost*p_qty,due,p_idem,'completed',goods,now())
  returning * into o;
  update units set body=null,order_id=p_id where id=any(ids);
  update products set available=available-p_qty,sold=sold+p_qty where key=p_key;
  return jsonb_build_object('changed',true,'order',to_jsonb(o),'balance',nb);
end $$;

create or replace function public.stock_next_alert(p_min int,p_cooldown int,p_price_cooldown int,p_drop numeric)
returns jsonb language plpgsql security invoker set search_path=store_inventory,pg_catalog as $$
declare a alerts%rowtype;
begin
  select e.* into a from alerts e join products p using(key)
  where e.pending and p.active and (e.lease is null or e.leased_until<now())
    and (e.kind<>'stock' or (e.added>=p_min and
      (e.last_sent is null or e.last_sent<=now()-make_interval(secs=>p_cooldown))))
    and (e.kind<>'price' or (p.price<=e.old_price*(1-p_drop/100) and
      (e.last_sent is null or e.last_sent<=now()-make_interval(secs=>p_price_cooldown))))
  order by (topic='admin') desc, changed_at limit 1 for update of e skip locked;
  if not found then return null; end if;
  update alerts set lease=gen_random_uuid(),leased_until=now()+interval '1 hour'
    where key=a.key and topic=a.topic returning * into a;
  return to_jsonb(a);
end $$;
create or replace function public.stock_ack(p_lease uuid)
returns void language sql security invoker set search_path=store_inventory,pg_catalog as $$
  update alerts set pending=false,last_sent=case when kind='new' then null else now() end,
    lease=null,leased_until=null where lease=p_lease
$$;

revoke all on function store_inventory.queue_changes(),public.stock_list(text,boolean),
  public.stock_batches(text),public.stock_manage(text,text,jsonb,text),
  public.stock_buy(bigint,text,int,numeric,text,text,boolean),
  public.stock_next_alert(int,int,int,numeric),public.stock_ack(uuid)
  from public,anon,authenticated;
grant execute on function store_inventory.queue_changes(),public.stock_list(text,boolean),
  public.stock_batches(text),public.stock_manage(text,text,jsonb,text),
  public.stock_buy(bigint,text,int,numeric,text,text,boolean),
  public.stock_next_alert(int,int,int,numeric),public.stock_ack(uuid)
  to service_role;
notify pgrst, 'reload schema';
commit;

-- Verified invites. Run once after v61.
begin;
alter table public.users
 add column if not exists invite_code text not null default ('c'||replace(gen_random_uuid()::text,'-','')),
 add column if not exists invite_owner bigint,
 add column if not exists verified_at timestamptz,
 add column if not exists invite_reward numeric(18,6),
 add column if not exists bonus_credit numeric(18,6) not null default 0 check (bonus_credit>=0),
 add column if not exists captcha_hash text,
 add column if not exists captcha_sent timestamptz,
 add column if not exists captcha_ok boolean not null default false;
create unique index if not exists invite_codes on public.users(invite_code);
create index if not exists verified_invites on public.users(invite_owner,verified_at);
create or replace function public.invite_stats(p_owner bigint)
returns jsonb language sql stable security invoker set search_path=public as $$
 select jsonb_build_object('verified',count(verified_at),'pending',count(*)-count(verified_at),
   'earned',coalesce(sum(invite_reward) filter(where verified_at is not null),0))
 from users where invite_owner=p_owner;
$$;
revoke all on function invite_stats(bigint) from public,anon,authenticated;
grant execute on function invite_stats(bigint) to service_role;
alter table public.orders add column if not exists bonus_used numeric(18,6) not null default 0;

create or replace function public.verify_invite(p_uid bigint,p_owner bigint)
returns numeric language plpgsql security invoker set search_path=public as $$
declare reward numeric;
begin
  if p_uid=p_owner or p_owner<=0 or p_uid<=0 then return 0; end if;
  perform 1 from users where tg_id in (p_uid,p_owner) order by tg_id for update;
  if not exists(select from users where tg_id=p_owner and not is_banned) then return 0; end if;
  update users set verified_at=now()
    where tg_id=p_uid and invite_owner=p_owner and verified_at is null and captcha_ok
      and not is_banned and referred_by is null and invite_reward>0
    returning invite_reward into reward;
  if not found then return 0; end if;
  update users set bonus_credit=bonus_credit+reward where tg_id=p_owner;
  return reward;
end $$;

-- Spend only against a known positive cost. Always round down.
create or replace function public.use_invite_credit(p_uid bigint,p_charge numeric,p_cost numeric)
returns numeric language plpgsql security invoker set search_path=public as $$
declare discount numeric;
begin
  if p_cost is null or p_cost<=0 or p_cost>=p_charge or p_charge is null then return 0; end if;
  select trunc(least(bonus_credit,p_charge*.05,(p_charge-p_cost)*.20),6)
    into discount from users where tg_id=p_uid for update;
  if discount>0 then update users set bonus_credit=bonus_credit-discount where tg_id=p_uid; end if;
  return coalesce(discount,0);
end $$;
revoke all on function verify_invite(bigint,bigint),use_invite_credit(bigint,numeric,numeric) from public,anon,authenticated;
grant execute on function verify_invite(bigint,bigint),use_invite_credit(bigint,numeric,numeric) to service_role;

create or replace function public.store_finish_order(
  p_id text, p_status text, p_error text default null, p_items jsonb default null,
  p_cost numeric default null, p_charge numeric default null, p_supplier text default null
) returns jsonb language plpgsql security invoker set search_path = public as $$
declare o orders%rowtype; nb numeric; discount numeric:=0;
begin
  select * into strict o from orders where order_id=p_id and left(order_id,2) in ('AP','CH') for update;
  if o.status <> 'pending' then
    return jsonb_build_object('changed',false,'order',to_jsonb(o));
  end if;
  if p_status='completed' then
    if p_charge is null or p_charge<0 or p_charge>o.held or p_cost is null or p_cost<0
        or jsonb_typeof(p_items) is distinct from 'array' or jsonb_array_length(p_items)<>o.quantity then raise exception 'invalid_settlement'; end if;
    if left(p_id,2) in ('CH','WB') then
      discount := use_invite_credit(o.tg_id,p_charge,p_cost);
    end if;
    p_charge := p_charge-discount;
    nb := adjust_balance(o.tg_id,o.held-p_charge,p_charge);
    update orders set status=p_status,items=p_items,cost_usdt=p_cost,charged=p_charge,bonus_used=discount,
      api_order_id=p_supplier,completed_at=now() where id=o.id returning * into o;
  elsif p_status in ('failed','review') then
    if p_status='failed' then nb := adjust_balance(o.tg_id,o.held,0); end if;
    update orders set status=p_status,error=p_error where id=o.id returning * into o;
  else raise exception 'invalid_status';
  end if;
  return jsonb_build_object('changed',true,'order',to_jsonb(o),'balance',nb);
end $$;

create or replace function public.web_finish_order(
  p_id text, p_status text, p_error text default null, p_items jsonb default null,
  p_cost numeric default null, p_charge numeric default null, p_supplier text default null
) returns jsonb language plpgsql security invoker set search_path = public as $$
declare o orders%rowtype; nb numeric; discount numeric:=0;
begin
  select * into strict o from orders where order_id=p_id and order_id like 'WB%' for update;
  if o.status <> 'pending' then
    return jsonb_build_object('changed',false,'order',to_jsonb(o));
  end if;
  if p_status='completed' then
    if p_charge is null or p_charge<0 or p_charge>o.held or p_cost is null or p_cost<0
        or jsonb_typeof(p_items) is distinct from 'array' then raise exception 'invalid_settlement'; end if;
    if left(p_id,2) in ('CH','WB') then
      discount := use_invite_credit(o.tg_id,p_charge,p_cost);
    end if;
    p_charge := p_charge-discount;
    nb := adjust_balance(o.tg_id,o.held-p_charge,p_charge);
    update orders set status=p_status,items=p_items,cost_usdt=p_cost,charged=p_charge,bonus_used=discount,
      api_order_id=p_supplier,completed_at=now() where id=o.id returning * into o;
  elsif p_status in ('failed','review') then
    if p_status='failed' then nb := adjust_balance(o.tg_id,o.held,0); end if;
    update orders set status=p_status,error=p_error where id=o.id returning * into o;
  else raise exception 'invalid_status';
  end if;
  return jsonb_build_object('changed',true,'order',to_jsonb(o),'balance',nb);
end $$;

create or replace function public.stock_buy(p_uid bigint,p_key text,p_qty integer,p_price numeric,
  p_id text,p_idem text,p_api boolean)
returns jsonb language plpgsql security invoker set search_path=store_inventory,pg_catalog as $$
declare p products%rowtype; o public.orders%rowtype; ids bigint[]; goods jsonb; nb numeric; discount numeric:=0; due numeric;
begin
  perform public.web_lock_wallet(p_uid);
  select * into o from public.orders where idem_key=p_idem;
  if found then
    if o.tg_id<>p_uid or o.product_key<>p_key or o.quantity<>p_qty then raise exception 'ref_conflict'; end if;
    return jsonb_build_object('changed',false,'order',to_jsonb(o));
  end if;
  select * into p from products where key=p_key for update;
  if not found or not p.active or (coalesce(p_api,true) and not p.reseller) or p_qty is null
      or p_qty not between 1 and least(p.max_qty,p.available) then raise exception 'stock_changed'; end if;
  if p.price is distinct from p_price then raise exception 'price_changed'; end if;
  select array_agg(id order by id),jsonb_agg(body order by id) into ids,goods from (
    select id,body from units where key=p_key and body is not null order by id limit p_qty for update
  ) chosen;
  if cardinality(ids) is distinct from p_qty then raise exception 'stock_changed'; end if;
  due:=p.price*p_qty;
  if not p_api then
    discount:=public.use_invite_credit(p_uid,due,p.cost*p_qty);
  end if;
  nb:=public.adjust_balance(p_uid,discount-due,due-discount);
  insert into public.orders(order_id,tg_id,product_key,product_name,quantity,held,cost_usdt,
    charged,bonus_used,idem_key,status,items,completed_at)
  values(p_id,p_uid,p_key,p.name,p_qty,due,p.cost*p_qty,due-discount,discount,p_idem,'completed',goods,now())
  returning * into o;
  update units set body=null,order_id=p_id where id=any(ids);
  update products set available=available-p_qty,sold=sold+p_qty where key=p_key;
  return jsonb_build_object('changed',true,'order',to_jsonb(o),'balance',nb);
end $$;
notify pgrst, 'reload schema';
commit;

-- Apply after V62. The shop keeps cash, earned credit and unspent invite amounts separate.
begin;
alter table public.users
 add column if not exists invite_alias text not null default upper(left(replace(gen_random_uuid()::text,'-',''),12)),
 add column if not exists invite_device text,
 add column if not exists invite_network text,
 add column if not exists invite_risk text;
create unique index if not exists invite_alias_unique on public.users(invite_alias);
create unique index if not exists invite_device_used on public.users(invite_device)
 where verified_at is not null and invite_device is not null;
create index if not exists invite_network_time on public.users(invite_network,verified_at)
 where verified_at is not null and invite_network is not null;

-- One entry per paid invite. Keep it even after spending or revocation to stop reclaims.
create table if not exists public.invite_awards(
 guest bigint primary key references public.users(tg_id),
 owner_id bigint not null references public.users(tg_id),
 granted_at timestamptz not null,
 amount numeric(18,6) not null check(amount>0),
 remaining numeric(18,6) not null check(remaining>=0 and remaining<=amount),
 revoked_at timestamptz,
 required_chats text[],
 check (guest<>owner_id),
 check (revoked_at is null or remaining=0)
);
alter table public.invite_awards enable row level security;
revoke all on public.invite_awards from public,anon,authenticated;
grant select,insert,update on public.invite_awards to service_role;
create index if not exists invite_awards_owner on public.invite_awards(owner_id,granted_at,guest);
create index if not exists invite_active_guests on public.invite_awards(guest) where revoked_at is null;

-- V62 stored one balance per owner. Assign earlier spending to the oldest rewards first.
-- Re-running the migration never tops up a spent or revoked award.
with prior as (
 select g.tg_id guest,g.invite_owner owner_id,g.verified_at,g.invite_reward,
        o.bonus_credit - coalesce(sum(g.invite_reward) over (
          partition by g.invite_owner order by g.verified_at desc,g.tg_id desc
          rows between unbounded preceding and 1 preceding),0) left_to_assign
 from public.users g join public.users o on o.tg_id=g.invite_owner
 where g.verified_at is not null and g.invite_reward>0 and g.tg_id<>g.invite_owner
)
insert into public.invite_awards(guest,owner_id,granted_at,amount,remaining)
 select guest,owner_id,verified_at,invite_reward,greatest(0,least(invite_reward,left_to_assign))
 from prior on conflict(guest) do nothing;

-- A pending V62 CAPTCHA has no browser check. Ask once again before issuing a reward.
update public.users set captcha_ok=false,captcha_hash=null
 where invite_owner is not null and verified_at is null and captcha_ok
   and invite_device is null and invite_risk is null;

create or replace function public.invite_stats(p_owner bigint)
returns jsonb language sql stable security invoker set search_path=public as $$
 select jsonb_build_object(
   'version',63,
   'verified',count(*) filter(where revoked_at is null),
   'earned',coalesce(sum(amount),0),
   'available',coalesce(sum(remaining),0),
   'pending',(select count(*) from users where invite_owner=p_owner and verified_at is null),
   'product',(select value::jsonb from settings where key='invite_product'))
 from invite_awards where owner_id=p_owner;
$$;

drop function if exists public.verify_invite(bigint,bigint);
create or replace function public.verify_invite(p_uid bigint,p_owner bigint,p_chats text[] default null)
returns numeric language plpgsql security invoker set search_path=public as $$
declare g users%rowtype; reason text;
begin
 if p_uid=p_owner or p_owner<=0 or p_uid<=0 then return 0; end if;
 perform 1 from users where tg_id in (p_uid,p_owner) order by tg_id for update;
 select * into g from users where tg_id=p_uid and invite_owner=p_owner and verified_at is null
     and captcha_ok and not is_banned and referred_by is null and invite_reward>0;
 if not found then return 0; end if;
 reason:=g.invite_risk;
 if not exists(select from users where tg_id=p_owner and not is_banned) then
    reason:='sponsor_unavailable';
 elsif reason is null and g.invite_device is null then
    reason:='missing_client';
 end if;
 -- Serialize matching browsers and networks even across different referrers.
 if reason is null then
   perform pg_advisory_xact_lock(6301,hashtext(g.invite_device));
   if exists(select from users where verified_at is not null and invite_device=g.invite_device) then
     reason:='repeat_browser';
   end if;
 end if;
 if reason is null and g.invite_network is not null then
   perform pg_advisory_xact_lock(6302,hashtext(g.invite_network));
   if (select count(*) from users where invite_network=g.invite_network
       and verified_at>now()-interval '24 hours')>=3 then
      reason:='network_limit';
   end if;
 end if;
 if reason is not null then
    update users set invite_risk=reason,invite_owner=null,invite_reward=null,
                     invite_device=null,invite_network=null where tg_id=p_uid;
    return 0;
 end if;
 update users set verified_at=now() where tg_id=p_uid;
 insert into invite_awards(guest,owner_id,granted_at,amount,remaining,required_chats)
 values(p_uid,p_owner,now(),g.invite_reward,g.invite_reward,p_chats);
 update users set bonus_credit=bonus_credit+g.invite_reward where tg_id=p_owner;
 return g.invite_reward;
end $$;

-- All spend and revoke paths take the owner lock before locking any award.
create or replace function public.revoke_invite(p_guest bigint, p_left_at timestamptz, p_chat text default null)
returns jsonb language plpgsql security invoker set search_path=public as $$
declare sponsor bigint; unused numeric;
begin
 select owner_id into sponsor from invite_awards where guest=p_guest and revoked_at is null
   and (required_chats is null or p_chat=any(required_chats))
   and date_trunc('second',granted_at)<=p_left_at;
 if not found then return null; end if;
 perform 1 from users where tg_id=sponsor for update;
 select remaining into unused from invite_awards where guest=p_guest and revoked_at is null for update;
 if not found then return null; end if;
 update invite_awards set remaining=0,revoked_at=now() where guest=p_guest;
 update users set bonus_credit=bonus_credit-unused where tg_id=sponsor;
 return jsonb_build_object('owner',sponsor,'unused',unused);
end $$;

create or replace function public.use_invite_credit(p_uid bigint,p_charge numeric,p_cost numeric,p_key text)
returns numeric language plpgsql security invoker set search_path=public as $$
declare limit_amount numeric; used numeric:=0; part numeric; a record;
begin
 if p_cost is null or p_cost<=0 or p_charge is null or p_cost>=p_charge or p_key is null
    or (select value from settings where key='invite_product')::jsonb->>'key' is distinct from p_key
    then return 0; end if;
 select trunc(least(bonus_credit,p_charge*.05,(p_charge-p_cost)*.20),6)
   into limit_amount from users where tg_id=p_uid for update;
 if coalesce(limit_amount,0)<=0 then return 0; end if;
 for a in select guest,remaining from invite_awards where owner_id=p_uid and revoked_at is null
       and remaining>0 order by granted_at,guest for update loop
   part:=least(a.remaining,limit_amount-used);
   update invite_awards set remaining=remaining-part where guest=a.guest;
   used:=used+part;
   exit when used=limit_amount;
 end loop;
 if used>0 then update users set bonus_credit=bonus_credit-used where tg_id=p_uid; end if;
 return used;
end $$;
revoke all on function public.revoke_invite(bigint,timestamptz,text),
 public.use_invite_credit(bigint,numeric,numeric,text),public.verify_invite(bigint,bigint,text[]),
 public.invite_stats(bigint) from public,anon,authenticated;
grant execute on function public.revoke_invite(bigint,timestamptz,text),
 public.use_invite_credit(bigint,numeric,numeric,text),public.verify_invite(bigint,bigint,text[]),
 public.invite_stats(bigint) to service_role;

create or replace function public.store_finish_order(
  p_id text, p_status text, p_error text default null, p_items jsonb default null,
  p_cost numeric default null, p_charge numeric default null, p_supplier text default null
) returns jsonb language plpgsql security invoker set search_path = public as $$
declare o orders%rowtype; nb numeric; discount numeric:=0;
begin
  select * into strict o from orders where order_id=p_id and left(order_id,2) in ('AP','CH') for update;
  if o.status <> 'pending' then
    return jsonb_build_object('changed',false,'order',to_jsonb(o));
  end if;
  if p_status='completed' then
    if p_charge is null or p_charge<0 or p_charge>o.held or p_cost is null or p_cost<0
        or jsonb_typeof(p_items) is distinct from 'array' or jsonb_array_length(p_items)<>o.quantity then raise exception 'invalid_settlement'; end if;
    if left(p_id,2) in ('CH','WB') then
      discount := use_invite_credit(o.tg_id,p_charge,p_cost,o.product_key);
    end if;
    p_charge := p_charge-discount;
    nb := adjust_balance(o.tg_id,o.held-p_charge,p_charge);
    update orders set status=p_status,items=p_items,cost_usdt=p_cost,charged=p_charge,bonus_used=discount,
      api_order_id=p_supplier,completed_at=now() where id=o.id returning * into o;
  elsif p_status in ('failed','review') then
    if p_status='failed' then nb := adjust_balance(o.tg_id,o.held,0); end if;
    update orders set status=p_status,error=p_error where id=o.id returning * into o;
  else raise exception 'invalid_status';
  end if;
  return jsonb_build_object('changed',true,'order',to_jsonb(o),'balance',nb);
end $$;

create or replace function public.web_finish_order(
  p_id text, p_status text, p_error text default null, p_items jsonb default null,
  p_cost numeric default null, p_charge numeric default null, p_supplier text default null
) returns jsonb language plpgsql security invoker set search_path = public as $$
declare o orders%rowtype; nb numeric; discount numeric:=0;
begin
  select * into strict o from orders where order_id=p_id and order_id like 'WB%' for update;
  if o.status <> 'pending' then
    return jsonb_build_object('changed',false,'order',to_jsonb(o));
  end if;
  if p_status='completed' then
    if p_charge is null or p_charge<0 or p_charge>o.held or p_cost is null or p_cost<0
        or jsonb_typeof(p_items) is distinct from 'array' then raise exception 'invalid_settlement'; end if;
    if left(p_id,2) in ('CH','WB') then
      discount := use_invite_credit(o.tg_id,p_charge,p_cost,o.product_key);
    end if;
    p_charge := p_charge-discount;
    nb := adjust_balance(o.tg_id,o.held-p_charge,p_charge);
    update orders set status=p_status,items=p_items,cost_usdt=p_cost,charged=p_charge,bonus_used=discount,
      api_order_id=p_supplier,completed_at=now() where id=o.id returning * into o;
  elsif p_status in ('failed','review') then
    if p_status='failed' then nb := adjust_balance(o.tg_id,o.held,0); end if;
    update orders set status=p_status,error=p_error where id=o.id returning * into o;
  else raise exception 'invalid_status';
  end if;
  return jsonb_build_object('changed',true,'order',to_jsonb(o),'balance',nb);
end $$;

create or replace function public.stock_buy(p_uid bigint,p_key text,p_qty integer,p_price numeric,
  p_id text,p_idem text,p_api boolean)
returns jsonb language plpgsql security invoker set search_path=store_inventory,pg_catalog as $$
declare p products%rowtype; o public.orders%rowtype; ids bigint[]; goods jsonb; nb numeric; discount numeric:=0; due numeric;
begin
  perform public.web_lock_wallet(p_uid);
  select * into o from public.orders where idem_key=p_idem;
  if found then
    if o.tg_id<>p_uid or o.product_key<>p_key or o.quantity<>p_qty then raise exception 'ref_conflict'; end if;
    return jsonb_build_object('changed',false,'order',to_jsonb(o));
  end if;
  select * into p from products where key=p_key for update;
  if not found or not p.active or (coalesce(p_api,true) and not p.reseller) or p_qty is null
      or p_qty not between 1 and least(p.max_qty,p.available) then raise exception 'stock_changed'; end if;
  if p.price is distinct from p_price then raise exception 'price_changed'; end if;
  select array_agg(id order by id),jsonb_agg(body order by id) into ids,goods from (
    select id,body from units where key=p_key and body is not null order by id limit p_qty for update
  ) chosen;
  if cardinality(ids) is distinct from p_qty then raise exception 'stock_changed'; end if;
  due:=p.price*p_qty;
  if not p_api then
    discount:=public.use_invite_credit(p_uid,due,p.cost*p_qty,p_key);
  end if;
  nb:=public.adjust_balance(p_uid,discount-due,due-discount);
  insert into public.orders(order_id,tg_id,product_key,product_name,quantity,held,cost_usdt,
    charged,bonus_used,idem_key,status,items,completed_at)
  values(p_id,p_uid,p_key,p.name,p_qty,due,p.cost*p_qty,due-discount,discount,p_idem,'completed',goods,now())
  returning * into o;
  update units set body=null,order_id=p_id where id=any(ids);
  update products set available=available-p_qty,sold=sold+p_qty where key=p_key;
  return jsonb_build_object('changed',true,'order',to_jsonb(o),'balance',nb);
end $$;
drop function if exists public.use_invite_credit(bigint,numeric,numeric);
-- Empty selection keeps rewards banked until an admin chooses a product.
insert into public.settings(key,value) values('invite_product','{}') on conflict(key) do nothing;
notify pgrst, 'reload schema';
commit;

-- V64. Run after V63. Existing reward balances, old URLs and product selection stay intact.
begin;
alter table public.users add column if not exists invite_short text;
create unique index if not exists invite_short_unique on public.users(invite_short)
 where invite_short is not null;

-- Assign on first use. A unique constraint and retry handle collisions across owners.
create or replace function public.invite_stats(p_owner bigint)
returns jsonb language plpgsql volatile security invoker set search_path=public as $$
declare
 alphabet constant text:='ABCDEFGHJKLMNPQRSTUVWXYZ23456789';
 code text;
 entropy bytea;
begin
 select invite_short into code from users where tg_id=p_owner;
 if found and p_owner>0 and code is null then
   select invite_short into code from users where tg_id=p_owner for update;
   if code is null then
     for attempt in 1..16 loop
       entropy:=uuid_send(gen_random_uuid());
       code:=substr(alphabet,1+get_byte(entropy,0)%24,1);
       for i in 1..5 loop
         code:=code||substr(alphabet,1+get_byte(entropy,i)%32,1);
       end loop;
       begin
         update users set invite_short=code where tg_id=p_owner;
         exit;
       exception when unique_violation then
         code:=null;
       end;
     end loop;
     if code is null then raise exception 'invite_code_unavailable'; end if;
   end if;
 end if;
 return (select jsonb_build_object(
   'version',64,'short_code',code,
   'verified',count(*) filter(where revoked_at is null),
   'earned',coalesce(sum(amount),0),
   'available',coalesce(sum(remaining),0),
   'pending',(select count(*) from users where invite_owner=p_owner and verified_at is null),
   'product',(select value::jsonb from settings where key='invite_product'))
 from invite_awards where owner_id=p_owner);
end $$;

-- Compute from the selected product's gross order total, before applying any credit.
-- Both preview and settlement use this calculation. Values in the wallet are USDT.
create or replace function public.invite_credit_quote(p_uid bigint,p_charge numeric,p_key text)
returns jsonb language plpgsql stable security invoker set search_path=public as $$
declare product jsonb; rate numeric; pct int:=0; available numeric; credit numeric:=0;
begin
 select value::jsonb into product from settings where key='invite_product';
 if p_key is not null and product->>'key'=p_key and p_charge>0 and p_charge<'Infinity'::numeric then
   select coalesce((select value::numeric from settings where key='inr_per_usd'),
                   (select value::numeric from settings where key='invite_default_rate'),90) into rate;
   if rate>0 and rate<'Infinity'::numeric then
     pct:=case when p_charge*rate>300 then 3 when p_charge*rate>100 then 2 else 0 end;
   end if;
   if pct>0 then
     select bonus_credit into available from users where tg_id=p_uid;
     credit:=least(coalesce(available,0),trunc(p_charge*pct/100,6));
   end if;
 end if;
 return jsonb_build_object('product',product,'percent',pct,'credit',credit);
end $$;

-- Keep the V63 RPC signature for existing callers. Cost has no role in bonus eligibility.
create or replace function public.use_invite_credit(p_uid bigint,p_charge numeric,p_cost numeric,p_key text)
returns numeric language plpgsql security invoker set search_path=public as $$
declare limit_amount numeric; used numeric:=0; part numeric; a record;
begin
 perform 1 from users where tg_id=p_uid and bonus_credit>0 for update;
 if not found then return 0; end if;
 limit_amount:=(invite_credit_quote(p_uid,p_charge,p_key)->>'credit')::numeric;
 if coalesce(limit_amount,0)<=0 then return 0; end if;
 for a in select guest,remaining from invite_awards where owner_id=p_uid and revoked_at is null
       and remaining>0 order by granted_at,guest for update loop
   part:=least(a.remaining,limit_amount-used);
   update invite_awards set remaining=remaining-part where guest=a.guest;
   used:=used+part;
   exit when used=limit_amount;
 end loop;
 if used>0 then update users set bonus_credit=bonus_credit-used where tg_id=p_uid; end if;
 return used;
end $$;
revoke all on function public.invite_credit_quote(bigint,numeric,text),
 public.use_invite_credit(bigint,numeric,numeric,text),public.invite_stats(bigint) from public,anon,authenticated;
grant execute on function public.invite_credit_quote(bigint,numeric,text),
 public.use_invite_credit(bigint,numeric,numeric,text),public.invite_stats(bigint) to service_role;
insert into public.settings(key,value) values('invite_tiers_version','64')
 on conflict(key) do update set value=excluded.value;
notify pgrst, 'reload schema';
commit;

-- V65. Optional one-time Gemini Plus 12M milestone alongside ordinary invite credit.
begin;
insert into public.settings(key,value) values('gemini_reward','{"enabled":false}')
on conflict(key) do nothing;

-- Reconcile eligible owners after activation, restocks or a bot restart.
-- This is only a shortlist. The claim transaction checks everything again.
create or replace function public.gemini_candidates()
returns jsonb language sql stable security invoker set search_path=pg_catalog as $$
  select coalesce(jsonb_agg(owner_id),'[]'::jsonb) from (
    select a.owner_id from public.invite_awards a
    join public.users u on u.tg_id=a.owner_id
    where a.revoked_at is null and not u.is_banned and a.owner_id>0
      and exists (select from public.settings s join store_inventory.products p
        on p.key=s.value::jsonb->>'key' and p.name=s.value::jsonb->>'name'
        where s.key='gemini_reward' and s.value::jsonb->'enabled'='true'::jsonb
          and p.active and p.available>0)
      and not exists (select from public.orders o where o.idem_key='gemini-ref-'||a.owner_id)
    group by a.owner_id having count(*)>=15
    order by max(a.granted_at),a.owner_id limit 20
  ) eligible
$$;

create or replace function public.claim_gemini(p_owner bigint)
returns jsonb language plpgsql security invoker set search_path=pg_catalog as $$
declare cfg jsonb; p store_inventory.products%rowtype; item store_inventory.units%rowtype;
  oid text; ref text:='gemini-ref-'||p_owner; winner text; n bigint;
begin
  -- Hold the switch through commit. Serialize with verification, revocation and any
  -- concurrent claims for this account, then follow the normal stock_buy lock order.
  select value::jsonb into cfg from public.settings where key='gemini_reward' for share;
  if cfg->'enabled' is distinct from 'true'::jsonb or p_owner is null or p_owner<=0 then
    return jsonb_build_object('state','off');
  end if;
  select first_name into winner from public.users where tg_id=p_owner and not is_banned for update;
  if not found then return jsonb_build_object('state','off'); end if;
  select order_id into oid from public.orders where idem_key=ref and tg_id=p_owner;
  if found then return jsonb_build_object('state','claimed','order_id',oid); end if;
  select count(*) into n from public.invite_awards where owner_id=p_owner and revoked_at is null;
  if n<15 then return jsonb_build_object('state','progress','verified',n); end if;

  select * into p from store_inventory.products where key=cfg->>'key' and name=cfg->>'name'
    and name ilike '%gemini%' and active and available>0 for update;
  if not found then return jsonb_build_object('state','waiting'); end if;
  select * into item from store_inventory.units where key=p.key and body is not null
    order by id limit 1 for update;
  if not found then return jsonb_build_object('state','waiting'); end if;

  -- The unique order reference is independent of product, campaign toggles and
  -- subsequent departures. Never reserve cash or consume the user's shopping credit.
  oid:='GM'||upper(left(replace(gen_random_uuid()::text,'-',''),20));
  insert into public.orders(order_id,tg_id,product_key,product_name,quantity,held,cost_usdt,
    charged,bonus_used,idem_key,status,items,completed_at)
  values(oid,p_owner,p.key,p.name,1,0,p.cost,0,0,ref,'completed',jsonb_build_array(item.body),now());
  update store_inventory.units set body=null,order_id=oid where id=item.id;
  update store_inventory.products set available=available-1,sold=sold+1 where key=p.key;
  return jsonb_build_object('state','awarded','order_id',oid,'first_name',winner,
    'key',p.key,'name',p.name,'items',jsonb_build_array(item.body));
end $$;
revoke all on function public.gemini_candidates(),public.claim_gemini(bigint) from public,anon,authenticated;
grant execute on function public.gemini_candidates(),public.claim_gemini(bigint) to service_role;
notify pgrst, 'reload schema';
commit;
