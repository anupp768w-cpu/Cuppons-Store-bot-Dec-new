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
