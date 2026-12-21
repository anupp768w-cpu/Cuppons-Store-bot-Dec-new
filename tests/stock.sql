-- Run on an empty disposable Supabase project after schema.sql. All fixtures roll back.
begin;
set local plpgsql.check_asserts = on;
do $$
declare
  k text; batch_id text; r jsonb; a jsonb; u bigint:=717171; second_uid bigint:=717172;
  form jsonb:='{"name":"Demo","category":"Test","price":2.5,"cost":1,"max_qty":3,"low_at":1}';
begin
  assert not has_schema_privilege('anon','store_inventory','USAGE');
  assert not has_function_privilege('authenticated','public.stock_list(text,boolean)','EXECUTE');
  assert not has_function_privilege('anon','public.stock_buy(bigint,text,int,numeric,text,text,boolean)','EXECUTE');
  assert has_function_privilege('service_role','public.stock_manage(text,text,jsonb,text)','EXECUTE');
  insert into users(tg_id,balance) values(u,10),(second_uid,0);
  k:=stock_manage('create',null,form,'test')->>'key';
  assert k ~ '^own_[a-f0-9]{16}$';
  assert stock_list(k,false)='[]'::jsonb;
  begin
    perform stock_manage('publish',k,'{}','test');
    raise exception 'published without stock';
  exception when raise_exception then
    if sqlerrm<>'empty_stock' then raise; end if;
  end;
  r:=stock_manage('import',k,'{"items":["sample-1","sample-2","sample-3"," sample-1 "]}','test');
  batch_id:=r->>'batch';
  assert (r->>'count')::int=3 and (r->>'duplicates')::int=1;
  assert stock_next_alert(1,0,0,3) is null;
  perform stock_manage('publish',k,'{}','test');
  assert (stock_list(k,false)->0->>'available')::int=3;
  assert not ((stock_list(k,false)->0) ? 'cost');
  a:=stock_next_alert(1,0,0,3);
  assert a->>'kind'='new';
  assert stock_next_alert(1,0,0,3) is null;
  perform stock_ack((a->>'lease')::uuid);

  begin
    perform stock_buy(second_uid,k,1,2.5,'WB-funds','no-funds',false);
    raise exception 'allowed overdraft';
  exception when raise_exception then
    if sqlerrm<>'insufficient_balance' then raise; end if;
  end;
  begin
    perform stock_buy(u,k,1,2,'CH-stale','stale',false);
    raise exception 'used an outdated price';
  exception when raise_exception then
    if sqlerrm<>'price_changed' then raise; end if;
  end;
  begin
    perform stock_buy(u,k,1,2.5,'AP-hidden','reseller',true);
    raise exception 'allowed private listing on API';
  exception when raise_exception then
    if sqlerrm<>'stock_changed' then raise; end if;
  end;
  assert (select count(*)=3 from store_inventory.units where key=k and body is not null);
  r:=stock_buy(u,k,2,2.5,'CH-1','bot-test',false);
  assert r->'order'->'items'='["sample-1","sample-2"]'::jsonb;
  assert (r->'order'->>'charged')::numeric=5 and (r->'order'->>'cost_usdt')::numeric=2;
  assert (r->>'balance')::numeric=5;
  assert (stock_buy(u,k,2,2.5,'CH-2','bot-test',false)->>'changed')::boolean=false;
  assert (select total_spent=5 and balance=5 from users where tg_id=u);
  a:=stock_next_alert(1,0,0,3);
  assert a->>'kind'='low';
  perform stock_ack((a->>'lease')::uuid);
  begin
    perform stock_buy(second_uid,k,2,2.5,'CH-conflict','bot-test',false);
    raise exception 'shared another buyer order';
  exception when raise_exception then
    if sqlerrm<>'ref_conflict' then raise; end if;
  end;
  begin
    perform stock_buy(u,k,2,2.5,'WB-over','over',false);
    raise exception 'oversold';
  exception when raise_exception then
    if sqlerrm<>'stock_changed' then raise; end if;
  end;
  r:=stock_manage('withdraw',k,jsonb_build_object('batch',batch_id),'test');
  assert (r->>'count')::int=1;
  assert (stock_batches(k)->0->>'sold')::int=2;
  assert (select items='["sample-1","sample-2"]'::jsonb from orders where order_id='CH-1');
  assert not exists(select from store_inventory.units where key=k and body is not null);
  a:=stock_next_alert(1,0,0,3);
  assert a->>'kind'='out';
  perform stock_ack((a->>'lease')::uuid);
  r:=stock_manage('import',k,'{"items":["sample-1","sample-3","sample-4","sample-5"]}','test');
  assert (r->>'count')::int=2 and (r->>'duplicates')::int=2;
  a:=stock_next_alert(1,0,0,3);
  assert a->>'kind'='restock';
  perform stock_ack((a->>'lease')::uuid);
  perform stock_manage('pause',k,'{}','test');
  assert stock_list(k,false)='[]'::jsonb;
  begin
    perform stock_buy(u,k,1,2.5,'WB-paused','paused',false);
    raise exception 'sold paused product';
  exception when raise_exception then
    if sqlerrm<>'stock_changed' then raise; end if;
  end;
  perform stock_manage('publish',k,'{}','test');
  assert stock_next_alert(1,0,0,3) is null;
  perform stock_manage('edit',k,form || '{"price":2,"revision":1}'::jsonb,'test');
  a:=stock_next_alert(1,0,0,3);
  assert a->>'kind'='price' and (a->>'old_price')::numeric=2.5;
  perform stock_ack((a->>'lease')::uuid);
  perform stock_manage('import',k,'{"items":["sample-6"]}','test');
  a:=stock_next_alert(1,0,0,3);
  assert a->>'kind'='stock' and (a->>'added')::int=1;
  perform stock_ack((a->>'lease')::uuid);
  perform stock_manage('api_on',k,'{}','test');
  r:=stock_buy(u,k,1,2,'AP-1','api-test',true);
  assert r->'order'->'items'='["sample-4"]'::jsonb;
  r:=stock_buy(u,k,1,2,'WB-1','web-test',false);
  assert r->'order'->'items'='["sample-5"]'::jsonb;
  assert (select balance=1 and total_spent=9 from users where tg_id=u);
  assert (select available=1 and sold=4 from store_inventory.products where key=k);
  assert not exists(select from audit_log where detail like '%sample-%');
end $$;
rollback;
