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
