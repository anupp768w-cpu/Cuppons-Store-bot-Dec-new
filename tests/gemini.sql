-- Run on a disposable database with schema.sql applied.
begin;
do $$
declare owner bigint:=74100; r jsonb; gift text;
begin
  assert not has_function_privilege('anon','public.claim_gemini(bigint)','execute');
  assert not has_function_privilege('authenticated','public.gemini_candidates()','execute');
  assert has_function_privilege('service_role','public.claim_gemini(bigint)','execute');
  insert into users(tg_id,balance) values(owner,11);
  insert into store_inventory.products(key,name,category,price,cost,max_qty,low_at,active)
  values('own_7410000000000000','Gemini Plus 12M','AI',10,4,1,0,true);
  update settings set value='{"enabled":true,"key":"own_7410000000000000","name":"Gemini Plus 12M"}'
  where key='gemini_reward';
  for i in 1..16 loop
    insert into users(tg_id,invite_owner,invite_reward,captcha_ok,invite_device)
      values(owner+i,owner,0.1,true,'v65-'||i);
    if i=16 then exit; end if;
    assert verify_invite(owner+i,owner)=0.1;
    assert verify_invite(owner+i,owner)=0;
  end loop;
  perform revoke_invite(owner+1,now());
  r:=claim_gemini(owner);
  assert r->>'state'='progress' and r->>'verified'='14';
  assert verify_invite(owner+16,owner)=0.1;
  assert claim_gemini(owner)->>'state'='waiting';
  assert gemini_candidates()='[]'::jsonb;
  insert into store_inventory.units(key,batch,body,fingerprint)
    values('own_7410000000000000','test','gift-1','a'),('own_7410000000000000','test','gift-2','b');
  update store_inventory.products set available=2 where key='own_7410000000000000';
  update settings set value=jsonb_set(value::jsonb,'{enabled}','false')::text where key='gemini_reward';
  assert claim_gemini(owner)->>'state'='off';
  assert gemini_candidates()='[]'::jsonb;
  update settings set value=jsonb_set(value::jsonb,'{enabled}','true')::text where key='gemini_reward';
  update users set is_banned=true where tg_id=owner;
  assert claim_gemini(owner)->>'state'='off';
  update users set is_banned=false where tg_id=owner;
  update store_inventory.products set name='Gemini other' where key='own_7410000000000000';
  assert claim_gemini(owner)->>'state'='waiting';
  update store_inventory.products set name='Gemini Plus 12M' where key='own_7410000000000000';
  assert gemini_candidates()=jsonb_build_array(owner);
  r:=claim_gemini(owner);
  assert r->>'state'='awarded' and r->'items'='["gift-1"]'::jsonb;
  gift:=r->>'order_id';
  assert (select balance=11 and bonus_credit=1.5 and total_spent=0 from users where tg_id=owner);
  assert (select charged=0 and held=0 and cost_usdt=4 and bonus_used=0 and status='completed'
          and items=r->'items' from orders where order_id=gift and tg_id=owner);
  assert (select body is null from store_inventory.units where order_id=gift);
  assert gemini_candidates()='[]'::jsonb;
  perform revoke_invite(owner+2,now());
  assert claim_gemini(owner)=jsonb_build_object('state','claimed','order_id',gift);
  insert into users(tg_id,invite_owner,invite_reward,captcha_ok,invite_device)
    values(owner+17,owner,0.1,true,'v65-17');
  assert verify_invite(owner+17,owner)=0.1;
  assert claim_gemini(owner)->>'state'='claimed';
  assert (select sold=1 and available=1 from store_inventory.products where key='own_7410000000000000');
end $$;
rollback;
