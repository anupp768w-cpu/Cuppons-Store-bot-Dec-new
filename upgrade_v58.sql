-- Run after v56. Only the server may submit a verified incoming Binance Pay transfer.
begin;
create or replace function public.web_credit_binance(
  p_uid bigint, p_ref text default null, p_utr text default null,
  p_usd numeric default null, p_bonus numeric default 0
) returns jsonb language plpgsql security invoker set search_path = public as $$
declare d deposits%rowtype; nb numeric;
begin
  perform web_lock_wallet(p_uid);
  -- Check wallet eligibility and migration availability before displaying a Pay ID.
  if p_ref is null and p_utr is null and p_usd is null then
    return jsonb_build_object('ready',true);
  end if;
  if coalesce(p_ref,'')='' or coalesce(p_utr,'')='' or p_usd is null or p_usd<=0
     or p_bonus is null or p_bonus<0 or p_usd<>round(p_usd,6) then
    raise exception 'invalid_credit';
  end if;
  -- The existing deposits_utr_uq index covers both Telegram and web transfers.
  insert into deposits(payment_ref,tg_id,method,status,amount,utr,credited,credited_at)
    values(p_ref,p_uid,'binancepay','finished',p_usd,p_utr,true,now()) returning * into d;
  nb := adjust_balance(p_uid,p_usd+p_bonus,0);
  return jsonb_build_object('deposit',to_jsonb(d),'balance',nb);
end $$;
revoke all on function web_credit_binance(bigint,text,text,numeric,numeric) from public,anon,authenticated;
grant execute on function web_credit_binance(bigint,text,text,numeric,numeric) to service_role;
commit;
