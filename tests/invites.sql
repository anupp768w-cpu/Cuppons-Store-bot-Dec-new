begin;
insert into settings(key,value) values('inr_per_usd','90')
 on conflict(key) do update set value=excluded.value;
do $$
declare r jsonb; u bigint:=8801;
begin
 insert into users(tg_id,balance) values(u,500);
 insert into users(tg_id,invite_owner,invite_reward) values(8802,u,10);
 assert verify_invite(8802,u)=0;
 update users set captcha_ok=true,invite_device='dev-8802' where tg_id=8802;
 assert verify_invite(8802,8802)=0;
 assert verify_invite(8802,u)=10;
 assert verify_invite(8802,u)=0;
 assert (invite_stats(u)->>'earned')::numeric=10;
 assert (select balance=500 and bonus_credit=10 from users where tg_id=u);
 delete from settings where key='invite_product';
 assert use_invite_credit(u,100,20,'x')=0;
 insert into settings values('invite_product','{"key":"x","name":"X"}');
 assert use_invite_credit(u,100,20,'y')=0;
 perform web_reserve_order(u,'CH1','ch1','x','X',1,100);
 r:=store_finish_order('CH1','completed',null,'["item"]',90,100);
 assert (r->'order'->>'bonus_used')::numeric=3;
 assert (r->>'balance')::numeric=403;
 r:=store_finish_order('CH1','completed',null,'["item"]',90,100);
 assert not (r->>'changed')::boolean;
 perform web_reserve_order(u,'WB2','wb2','x','X',1,100);
 r:=web_finish_order('WB2','completed',null,'["item"]',10,100);
 assert (r->'order'->>'charged')::numeric=97;
 perform web_reserve_order(u,'CH3','ch3','x','X',1,100);
 perform store_finish_order('CH3','failed');
 assert (select balance=306 and total_spent=194 and bonus_credit=4 from users where tg_id=u);
 assert use_invite_credit(u,100,100,'x')=3;
 assert use_invite_credit(u,100,110,'x')=1;
 assert use_invite_credit(u,100,0,'x')=0;
end $$;
rollback;

begin;
insert into settings(key,value) values('inr_per_usd','90')
 on conflict(key) do update set value=excluded.value;
do $$
declare k text; r jsonb;
begin
 insert into users(tg_id,balance) values(9001,20);
 insert into users(tg_id,invite_owner,invite_reward,captcha_ok,invite_device) values(9002,9001,4,true,'dev-9002');
 assert verify_invite(9002,9001)=4;
 k:=stock_manage('create',null,'{"name":"Demo","category":"Test","price":10,"cost":9,"max_qty":3,"low_at":1}','test')->>'key';
 perform stock_manage('import',k,'{"items":["item1","item2"]}','test');
 perform stock_manage('publish',k,'{}','test');
 insert into settings values('invite_product',jsonb_build_object('key',k,'name','Demo')::text)
 on conflict(key) do update set value=excluded.value;
 r:=stock_buy(9001,k,1,10,'CH-own','own-invite',false);
 assert (r->'order'->>'bonus_used')::numeric=.3;
 assert (r->'order'->>'charged')::numeric=9.7;
 assert (select balance=10.3 and bonus_credit=3.7 from users where tg_id=9001);
end $$;
rollback;

begin;
insert into settings(key,value) values('inr_per_usd','90')
 on conflict(key) do update set value=excluded.value;
do $$
declare x jsonb; uid bigint:=67670;
begin
 assert not has_function_privilege('anon','public.revoke_invite(bigint,timestamptz,text)','execute');
 assert not has_function_privilege('authenticated','public.use_invite_credit(bigint,numeric,numeric,text)','execute');
 assert not has_table_privilege('anon','public.invite_awards','select');
 insert into settings values('invite_product','{"key":"valid","name":"Valid"}')
 on conflict(key) do update set value=excluded.value;
 insert into users(tg_id,balance) values(uid,50);
 insert into users(tg_id,invite_owner,captcha_ok,invite_reward,invite_device,invite_network)
 select uid+i,uid,true,.145,'test-'||i,'same_network' from generate_series(1,6) i;
 update users set invite_device='test-1' where tg_id=uid+2;
 update users set invite_risk='virtual_client' where tg_id=uid+3;
 assert verify_invite(uid+1,uid)=.145;
 assert verify_invite(uid+2,uid)=0;
 assert verify_invite(uid+3,uid)=0;
 assert verify_invite(uid+4,uid,array['@required'])=.145;
 assert revoke_invite(uid+4,now(),'@unrelated') is null;
 assert verify_invite(uid+5,uid)=.145;
 assert verify_invite(uid+6,uid)=0;
 assert (select invite_risk='network_limit' and invite_owner is null and not is_banned from users where tg_id=uid+6);
 assert (select invite_risk='repeat_browser' and invite_owner is null and not is_banned from users where tg_id=uid+2);
 assert (select invite_risk='virtual_client' and invite_owner is null and not is_banned from users where tg_id=uid+3);
 assert (invite_stats(uid)->>'verified')::int=3;
 assert use_invite_credit(uid,4,2,'invalid')=0;
 assert use_invite_credit(uid,7,2,'valid')=.21;
 assert (select remaining=0 from invite_awards where guest=uid+1);
 assert (select remaining=.08 from invite_awards where guest=uid+4);
 assert revoke_invite(uid+4,now()-interval '1 minute') is null;
 x:=revoke_invite(uid+4,now(),'@required');
 assert (x->>'unused')::numeric=.08;
 assert revoke_invite(uid+4,now()) is null;
 assert verify_invite(uid+4,uid)=0;
 assert (revoke_invite(uid+1,now())->>'unused')::numeric=0;
 assert (invite_stats(uid)->>'verified')::int=1;
 assert (invite_stats(uid)->>'available')::numeric=.145;
 assert (select bonus_credit=.145 and balance=50 from users where tg_id=uid);
 assert use_invite_credit(uid,7,2,'valid')=.145;
 assert (select bonus_credit=0 from users where tg_id=uid);
end $$;
rollback;

-- Boundary amounts are INR. Credits and stored prices are USDT.
begin;
do $$
declare u bigint:=44880; code text; result jsonb;
begin
 assert not has_function_privilege('anon','public.invite_credit_quote(bigint,numeric,text)','execute');
 insert into settings(key,value) values ('inr_per_usd','100'),('invite_product','{"key":"eligible","name":"Demo"}')
 on conflict(key) do update set value=excluded.value;
 insert into users(tg_id,balance) values(u,30);
 insert into users(tg_id,invite_owner,invite_device,invite_reward,captcha_ok) values(u+1,u,'tiers',.5,true);
 assert verify_invite(u+1,u)=.5;
 code:=invite_stats(u)->>'short_code';
 assert code ~ '^[A-HJ-NP-Z][A-HJ-NP-Z2-9]{5}$';
 assert invite_stats(u)->>'short_code'=code;
 assert invite_stats(u+1)->>'short_code'<>code;
 assert (invite_credit_quote(u,1,'eligible')->>'percent')::int=0;
 assert (invite_credit_quote(u,1.0001,'eligible')->>'percent')::int=2;
 assert (invite_credit_quote(u,3,'eligible')->>'percent')::int=2;
 assert (invite_credit_quote(u,3.0001,'eligible')->>'percent')::int=3;
 assert (invite_credit_quote(u,4,'other')->>'credit')::numeric=0;
 assert (select bonus_credit=.5 from users where tg_id=u);
 assert use_invite_credit(u,0.99,0,'eligible')=0;
 assert use_invite_credit(u,1,0,'eligible')=0;
 assert use_invite_credit(u,2,0,'eligible')=.04;
 assert use_invite_credit(u,3,3,'eligible')=.06;
 assert use_invite_credit(u,3.0001,7,'eligible')=.090003;
 assert use_invite_credit(u,4,null,'eligible')=.12;
 assert use_invite_credit(u,4,1,'other')=0;
 update settings set value='50' where key='inr_per_usd';
 assert use_invite_credit(u,2,0,'eligible')=0;
 assert use_invite_credit(u,4,3.99,'eligible')=.08;
 assert use_invite_credit(u,10,0,'eligible')=.109997;
 assert (select bonus_credit=0 and balance=30 from users where tg_id=u);
end $$;
rollback;
