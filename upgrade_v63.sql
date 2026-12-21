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
