-- Keep order actions compatible with the integer primary key and create manual
-- orders transactionally so stock and order records cannot get out of sync.

do $$
declare
    check_name text;
begin
    for check_name in
        select c.conname
          from pg_catalog.pg_constraint as c
         where c.conrelid = 'public.bags'::regclass
           and c.contype = 'c'
           and pg_catalog.pg_get_constraintdef(c.oid) ilike '%status%'
    loop
        execute pg_catalog.format('alter table public.bags drop constraint %I', check_name);
    end loop;
    alter table public.bags
        add constraint bags_status_check check (status in ('active', 'sold_out', 'in_transit'));
end;
$$;

create or replace function public.create_dashboard_order(
    p_bag_id uuid,
    p_client_name text,
    p_phone text,
    p_address text,
    p_payment_method text,
    p_item_price numeric,
    p_delivery_fee numeric,
    p_is_paid boolean default false
)
returns jsonb
language plpgsql
security definer
set search_path = ''
as $$
declare
    v_stock integer;
    v_total numeric(10, 2);
    v_order public.orders%rowtype;
begin
    if nullif(trim(p_client_name), '') is null
       or nullif(trim(p_phone), '') is null
       or nullif(trim(p_address), '') is null then
        raise exception 'INVALID_CUSTOMER_DETAILS' using errcode = '22023';
    end if;
    if p_payment_method not in ('courier', 'transfer') then
        raise exception 'INVALID_PAYMENT_METHOD' using errcode = '22023';
    end if;
    if p_item_price is null or p_delivery_fee is null or p_item_price < 0 or p_delivery_fee < 0 then
        raise exception 'INVALID_ORDER_AMOUNT' using errcode = '22023';
    end if;

    select b.stock
      into v_stock
      from public.bags as b
     where b.id = p_bag_id
     for update;
    if not found or coalesce(v_stock, 0) < 1 then
        raise exception 'NO_STOCK' using errcode = 'P0001';
    end if;

    update public.bags
       set stock = v_stock - 1,
           status = case when v_stock - 1 > 0 then 'active' else 'sold_out' end
     where id = p_bag_id;

    v_total := round(p_item_price + p_delivery_fee, 2);
    insert into public.orders (
        psid,
        bag_id,
        client_name,
        address,
        phone,
        delivery_fee,
        total,
        payment_method,
        status,
        payment_received_at,
        payment_received_amount,
        payment_received_by
    ) values (
        'dashboard-manual:' || pg_catalog.gen_random_uuid()::text,
        p_bag_id,
        trim(p_client_name),
        trim(p_address),
        trim(p_phone),
        p_delivery_fee,
        v_total,
        p_payment_method,
        'confirmed',
        case when coalesce(p_is_paid, false) then pg_catalog.now() else null end,
        case when coalesce(p_is_paid, false) then v_total else 0 end,
        case when coalesce(p_is_paid, false) then 'dashboard' else null end
    ) returning * into v_order;

    return pg_catalog.to_jsonb(v_order);
end;
$$;

revoke all on function public.create_dashboard_order(uuid, text, text, text, text, numeric, numeric, boolean)
    from public, anon, authenticated;
grant execute on function public.create_dashboard_order(uuid, text, text, text, text, numeric, numeric, boolean)
    to service_role;

-- Messenger owner echoes are the explicit payment confirmation for bank
-- transfers. Backfill those known confirmations, leaving unverified orders
-- pending so the owner can confirm them from the dashboard.
with owner_confirmations as (
    select distinct on (target.order_id)
           target.order_id,
           m.created_at as confirmed_at
      from public.messages as m
      join lateral (
          select o.id as order_id
            from public.orders as o
           where o.psid = m.psid
             and o.payment_method = 'transfer'
             and o.status in ('confirmed', 'delivered')
             and o.created_at <= m.created_at
           order by o.created_at desc, o.id desc
           limit 1
      ) as target on true
     where m.role = 'owner'
       and lower(coalesce(m.content, '')) ~
           '(თქვენი შეკვეთა დადასტურებულია|თქვენი შეკვეთა დადასტურდა|თქვენი შეკვეთა დავადასტურე|შეკვეთას ვადასტურებ|დადასტურებულია|დადასტურდა|დავადასტურე)'
       and lower(coalesce(m.content, '')) !~
           '(არ[[:space:]]+(არის[[:space:]]+)?დადასტურებულ(ი|ა)|არ[[:space:]]+დადასტურებულა|არ[[:space:]]+დამიდასტურებია|ვერ[[:space:]]+დავადასტურე)'
       and coalesce(m.content, '') not like '%?%'
       and m.created_at >= (select min(o.created_at) from public.orders as o where o.id = target.order_id)
     order by target.order_id, m.created_at
)
update public.orders as o
   set payment_received_at = c.confirmed_at,
       payment_received_amount = coalesce(o.total, 0),
       payment_received_by = 'messenger_owner_confirmation'
  from owner_confirmations as c
 where o.id = c.order_id
   and o.payment_received_at is null;

notify pgrst, 'reload schema';
