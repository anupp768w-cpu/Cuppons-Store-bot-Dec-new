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
