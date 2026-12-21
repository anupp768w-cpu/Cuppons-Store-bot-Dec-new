-- V64. Run after V63. Existing reward balances, old URLs and product selection stay intact.
begin;
alter table public.users add column if not exists invite_short text;
create unique index if not exists invite_short_unique on public.users(invite_short)
 where invite_short is not null;

-- Assign on first use. A unique constraint and retry handle collisions across owners.
create or replace function public.invite_stats(p_owner bigint)
returns jsonb language plpgsql volatile security invoker set search_path=public as $$
declare
 alphabet constant text:='ABCDEFGHJKLMNPQRSTUVWXYZ23456789';
 code text;
 entropy bytea;
begin
 select invite_short into code from users where tg_id=p_owner;
 if found and p_owner>0 and code is null then
   select invite_short into code from users where tg_id=p_owner for update;
   if code is null then
     for attempt in 1..16 loop
       entropy:=uuid_send(gen_random_uuid());
       code:=substr(alphabet,1+get_byte(entropy,0)%24,1);
       for i in 1..5 loop
         code:=code||substr(alphabet,1+get_byte(entropy,i)%32,1);
       end loop;
       begin
         update users set invite_short=code where tg_id=p_owner;
         exit;
       exception when unique_violation then
         code:=null;
       end;
     end loop;
     if code is null then raise exception 'invite_code_unavailable'; end if;
   end if;
 end if;
 return (select jsonb_build_object(
   'version',64,'short_code',code,
   'verified',count(*) filter(where revoked_at is null),
   'earned',coalesce(sum(amount),0),
   'available',coalesce(sum(remaining),0),
   'pending',(select count(*) from users where invite_owner=p_owner and verified_at is null),
   'product',(select value::jsonb from settings where key='invite_product'))
 from invite_awards where owner_id=p_owner);
end $$;

-- Compute from the selected product's gross order total, before applying any credit.
-- Both preview and settlement use this calculation. Values in the wallet are USDT.
create or replace function public.invite_credit_quote(p_uid bigint,p_charge numeric,p_key text)
returns jsonb language plpgsql stable security invoker set search_path=public as $$
declare product jsonb; rate numeric; pct int:=0; available numeric; credit numeric:=0;
begin
 select value::jsonb into product from settings where key='invite_product';
 if p_key is not null and product->>'key'=p_key and p_charge>0 and p_charge<'Infinity'::numeric then
   select coalesce((select value::numeric from settings where key='inr_per_usd'),
                   (select value::numeric from settings where key='invite_default_rate'),90) into rate;
   if rate>0 and rate<'Infinity'::numeric then
     pct:=case when p_charge*rate>300 then 3 when p_charge*rate>100 then 2 else 0 end;
   end if;
   if pct>0 then
     select bonus_credit into available from users where tg_id=p_uid;
     credit:=least(coalesce(available,0),trunc(p_charge*pct/100,6));
   end if;
 end if;
 return jsonb_build_object('product',product,'percent',pct,'credit',credit);
end $$;

-- Keep the V63 RPC signature for existing callers. Cost has no role in bonus eligibility.
create or replace function public.use_invite_credit(p_uid bigint,p_charge numeric,p_cost numeric,p_key text)
returns numeric language plpgsql security invoker set search_path=public as $$
declare limit_amount numeric; used numeric:=0; part numeric; a record;
begin
 perform 1 from users where tg_id=p_uid and bonus_credit>0 for update;
 if not found then return 0; end if;
 limit_amount:=(invite_credit_quote(p_uid,p_charge,p_key)->>'credit')::numeric;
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
revoke all on function public.invite_credit_quote(bigint,numeric,text),
 public.use_invite_credit(bigint,numeric,numeric,text),public.invite_stats(bigint) from public,anon,authenticated;
grant execute on function public.invite_credit_quote(bigint,numeric,text),
 public.use_invite_credit(bigint,numeric,numeric,text),public.invite_stats(bigint) to service_role;
insert into public.settings(key,value) values('invite_tiers_version','64')
 on conflict(key) do update set value=excluded.value;
notify pgrst, 'reload schema';
commit;
