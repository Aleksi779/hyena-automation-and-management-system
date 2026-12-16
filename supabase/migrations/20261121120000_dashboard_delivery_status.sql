-- Track shipping independently from the order's confirmation/payment status.
alter table public.orders
    add column if not exists delivery_status text not null default 'pending',
    add column if not exists shipped_at timestamptz;

update public.orders
   set delivery_status = 'delivered'
 where delivery_status = 'pending'
   and (status = 'delivered' or delivered_at is not null);

do $$
declare
    check_name text;
begin
    for check_name in
        select c.conname
          from pg_catalog.pg_constraint as c
         where c.conrelid = 'public.orders'::regclass
           and c.contype = 'c'
           and pg_catalog.pg_get_constraintdef(c.oid) ilike '%delivery_status%'
    loop
        execute pg_catalog.format('alter table public.orders drop constraint %I', check_name);
    end loop;

    alter table public.orders
        add constraint orders_delivery_status_check
        check (delivery_status in ('pending', 'shipped', 'delivered'));
end;
$$;

create index if not exists orders_delivery_status_idx
    on public.orders (delivery_status, created_at desc);

notify pgrst, 'reload schema';
