-- Disposable database only. Replayed purchases and settlements debit the wallet once.
begin;
set local plpgsql.check_asserts = on;
do $$
declare
  u bigint:=8277741;
  p text:='zip_'||repeat('a',32);
  idem text:='zip-'||u||'-'||repeat('a',32);
  r jsonb;
begin
  insert into users(tg_id,balance) values(u,10);
  r:=web_reserve_order(u,'CHZIPSAMPLE1',idem,p,'Store Bot',1,7.25);
  assert (r->>'created')::boolean;
  r:=web_reserve_order(u,'CHZIPSAMPLE2',idem,p,'Store Bot',1,7.25);
  assert not (r->>'created')::boolean and r->'order'->>'order_id'='CHZIPSAMPLE1';
  r:=store_finish_order('CHZIPSAMPLE1','completed',null,'["Download in Telegram"]',0,7.25);
  assert (r->>'changed')::boolean and r->'order'->>'status'='completed';
  r:=store_finish_order('CHZIPSAMPLE1','completed',null,'["Download in Telegram"]',0,7.25);
  assert not (r->>'changed')::boolean;
  r:=web_reserve_order(u,'CHZIPSAMPLE3',idem,p,'Edited title',1,8);
  assert not (r->>'created')::boolean and r->'order'->>'status'='completed';
  assert (select balance=2.75 and total_spent=7.25 from users where tg_id=u);
end $$;
rollback;
