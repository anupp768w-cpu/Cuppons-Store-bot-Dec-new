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
