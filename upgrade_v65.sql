-- V65. Optional one-time Gemini Plus 12M milestone alongside ordinary invite credit.
begin;
insert into public.settings(key,value) values('gemini_reward','{"enabled":false}')
on conflict(key) do nothing;

-- Reconcile eligible owners after activation, restocks or a bot restart.
-- This is only a shortlist. The claim transaction checks everything again.
create or replace function public.gemini_candidates()
returns jsonb language sql stable security invoker set search_path=pg_catalog as $$
  select coalesce(jsonb_agg(owner_id),'[]'::jsonb) from (
    select a.owner_id from public.invite_awards a
    join public.users u on u.tg_id=a.owner_id
    where a.revoked_at is null and not u.is_banned and a.owner_id>0
      and exists (select from public.settings s join store_inventory.products p
        on p.key=s.value::jsonb->>'key' and p.name=s.value::jsonb->>'name'
        where s.key='gemini_reward' and s.value::jsonb->'enabled'='true'::jsonb
          and p.active and p.available>0)
      and not exists (select from public.orders o where o.idem_key='gemini-ref-'||a.owner_id)
    group by a.owner_id having count(*)>=15
    order by max(a.granted_at),a.owner_id limit 20
  ) eligible
$$;

create or replace function public.claim_gemini(p_owner bigint)
returns jsonb language plpgsql security invoker set search_path=pg_catalog as $$
declare cfg jsonb; p store_inventory.products%rowtype; item store_inventory.units%rowtype;
  oid text; ref text:='gemini-ref-'||p_owner; winner text; n bigint;
begin
  -- Hold the switch through commit. Serialize with verification, revocation and any
  -- concurrent claims for this account, then follow the normal stock_buy lock order.
  select value::jsonb into cfg from public.settings where key='gemini_reward' for share;
  if cfg->'enabled' is distinct from 'true'::jsonb or p_owner is null or p_owner<=0 then
    return jsonb_build_object('state','off');
  end if;
  select first_name into winner from public.users where tg_id=p_owner and not is_banned for update;
  if not found then return jsonb_build_object('state','off'); end if;
  select order_id into oid from public.orders where idem_key=ref and tg_id=p_owner;
  if found then return jsonb_build_object('state','claimed','order_id',oid); end if;
  select count(*) into n from public.invite_awards where owner_id=p_owner and revoked_at is null;
  if n<15 then return jsonb_build_object('state','progress','verified',n); end if;

  select * into p from store_inventory.products where key=cfg->>'key' and name=cfg->>'name'
    and name ilike '%gemini%' and active and available>0 for update;
  if not found then return jsonb_build_object('state','waiting'); end if;
  select * into item from store_inventory.units where key=p.key and body is not null
    order by id limit 1 for update;
  if not found then return jsonb_build_object('state','waiting'); end if;

  -- The unique order reference is independent of product, campaign toggles and
  -- subsequent departures. Never reserve cash or consume the user's shopping credit.
  oid:='GM'||upper(left(replace(gen_random_uuid()::text,'-',''),20));
  insert into public.orders(order_id,tg_id,product_key,product_name,quantity,held,cost_usdt,
    charged,bonus_used,idem_key,status,items,completed_at)
  values(oid,p_owner,p.key,p.name,1,0,p.cost,0,0,ref,'completed',jsonb_build_array(item.body),now());
  update store_inventory.units set body=null,order_id=oid where id=item.id;
  update store_inventory.products set available=available-1,sold=sold+1 where key=p.key;
  return jsonb_build_object('state','awarded','order_id',oid,'first_name',winner,
    'key',p.key,'name',p.name,'items',jsonb_build_array(item.body));
end $$;
revoke all on function public.gemini_candidates(),public.claim_gemini(bigint) from public,anon,authenticated;
grant execute on function public.gemini_candidates(),public.claim_gemini(bigint) to service_role;
notify pgrst, 'reload schema';
commit;
