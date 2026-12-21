-- Run on an empty, disposable PostgreSQL database after schema.sql.
begin;
do $$
declare aid bigint; uid bigint; tg bigint := 50505; r jsonb;
begin
  aid := web_create_account('shopper@example.invalid','Test','unused');
  uid := -aid;
  insert into users(tg_id,balance) values(tg, 1);
  perform adjust_balance(uid,10);
  begin
    perform web_reserve_order(uid,'WB0','too-much','x','X',1,12);
    raise exception 'overdraft allowed';
  exception when raise_exception then
    if sqlerrm <> 'insufficient_balance' then raise; end if;
  end;
  assert not exists(select from orders where order_id='WB0');
  r:=web_reserve_order(uid,'WB1','ref-1','x','X',2,8);
  assert (r->>'created')::boolean;
  r:=web_reserve_order(uid,'WB2','ref-1','x','X',2,8);
  assert not (r->>'created')::boolean;
  assert (select balance from users where tg_id=uid)=2;
  begin
    perform web_link_wallet(aid,tg);
    raise exception 'moved unsettled order';
  exception when raise_exception then
    if sqlerrm <> 'order_in_progress' then raise; end if;
  end;
  r:=web_finish_order('WB1','completed',null,'["a","b"]'::jsonb,5,6,'s1');
  assert (r->>'balance')::numeric=4;
  r:=web_finish_order('WB1','failed');
  assert not (r->>'changed')::boolean;
  assert (select total_spent from users where tg_id=uid)=6;
  perform web_reserve_order(uid,'WB3','ref-3','x','X',1,2);
  perform web_finish_order('WB3','failed');
  perform web_finish_order('WB3','failed');
  assert (select balance from users where tg_id=uid)=4;
  perform web_open_deposit(uid,'DPW01',180,2,now()+interval '1 hour');
  perform web_link_wallet(aid,tg);
  assert (select balance from users where tg_id=tg)=5;
  assert (select balance from users where tg_id=uid)=0;
  assert (select total_spent from users where tg_id=tg)=6;
  assert (select tg_id from orders where order_id='WB1')=tg;
  assert (select tg_id from deposits where payment_ref='DPW01')=tg;
  begin
    perform web_reserve_order(uid,'WB4','ref-4','x','X',1,2);
    raise exception 'old wallet usable';
  exception when raise_exception then
    if sqlerrm <> 'wallet_changed' then raise; end if;
  end;
  r:=web_credit_deposit('DPW01','payment-1',0.25,tg);
  assert (r->>'balance')::numeric=7.25;
  assert web_credit_deposit('DPW01','payment-1',0.25,tg) is null;
  assert (select balance from users where tg_id=tg)=7.25;
  perform web_reserve_order(tg,'WB5','ref-5','x','X',1,2);
  perform web_finish_order('WB5','review','unconfirmed');
  assert (select balance from users where tg_id=tg)=5.25;
  assert (select status from orders where order_id='WB5')='review';
end $$;
rollback;

begin;
do $$
declare aid bigint; uid bigint; r jsonb; tg bigint := 50506;
begin
  aid := web_create_account('binance@example.invalid','Binance','unused');
  uid := -aid;
  insert into users(tg_id,balance) values(tg, 3);
  assert (web_credit_binance(uid)->>'ready')::boolean;
  assert not exists(select from deposits where tg_id=uid);
  perform store_offer_bonus(uid);
  r := web_credit_binance(uid, 'DPB1','tx-once',5.75,0.25);
  assert (r->>'balance')::numeric=6;
  assert (select credited from deposits where payment_ref='DPB1' and method='binancepay');
  begin
    perform web_credit_binance(tg,'DPB2','tx-once',5.75);
    raise exception 'duplicate credited';
  exception when unique_violation then null;
  end;
  insert into deposits(payment_ref,tg_id,method,status,amount,utr,credited)
    values('DPTG',tg,'binancepay','finished',3,'tg-used',true);
  begin
    perform web_credit_binance(uid,'DPB3','tg-used',3);
    raise exception 'Telegram transfer claimed again';
  exception when unique_violation then null;
  end;
  assert (select balance from users where tg_id=tg)=3;
  assert (select balance from users where tg_id=uid)=6;
  perform web_link_wallet(aid,tg);
  begin
    perform web_credit_binance(uid,'DPB4','tx-new',4);
    raise exception 'formerly linked wallet credited';
  exception when raise_exception then
    if sqlerrm <> 'wallet_changed' then raise; end if;
  end;
  assert (select balance from users where tg_id=tg)=9;
  assert not has_function_privilege('anon','web_credit_binance(bigint,text,text,numeric,numeric)','EXECUTE');
end $$;
rollback;

-- V60 Telegram / API replay, transaction rollback, bonus and account reset.
begin;
do $$
declare uid bigint := 607070; r jsonb; aid bigint;
begin
  insert into users(tg_id,balance) values(uid,10);
  perform web_reserve_order(uid,'CH60','bot-60','p','Plan',2,6);
  r := web_reserve_order(uid,'CH61','bot-60','p','Plan',2,6);
  assert not (r->>'created')::boolean;
  begin
    perform store_finish_order('CH60','completed',null,'["one"]',3,4);
    raise exception 'short delivery accepted';
  exception when raise_exception then
    if sqlerrm <> 'invalid_settlement' then raise; end if;
  end;
  perform store_finish_order('CH60','completed',null,'["one","two"]',3,4);
  perform store_finish_order('CH60','completed',null,'["one","two"]',3,4);
  perform web_reserve_order(uid,'AP60','api-60','p','Plan',1,3);
  perform store_finish_order('AP60','failed');
  perform store_finish_order('AP60','failed');
  assert (select balance=6 and total_spent=4 from users where tg_id=uid);
  insert into deposits(payment_ref,tg_id,method,status,amount) values
    ('D60',uid,'razorpay','waiting',5),('D61',uid,'crypto','waiting',3);
  perform store_offer_bonus(uid);
  perform store_offer_bonus(uid);
  r := store_credit_deposit('D60','payment60',1,uid);
  assert (r->>'bonus')::numeric=1;
  assert store_credit_deposit('D60','payment60',1,uid) is null;
  begin
    perform store_credit_deposit('D61','payment60',1,uid);
    raise exception 'duplicate payment';
  exception when unique_violation then null;
  end;
  assert (select not credited from deposits where payment_ref='D61');
  r := store_credit_deposit('D61','payment61',1,uid);
  assert (r->>'bonus')::numeric=0;
  assert (select balance=15 from users where tg_id=uid);
  aid := web_create_account('reset@example.invalid','Reset','old');
  assert web_reset_password(aid,'old','new');
  assert not web_reset_password(aid,'old','second');
end $$;
rollback;
