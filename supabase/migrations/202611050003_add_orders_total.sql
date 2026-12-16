alter table public.orders
    add column if not exists total numeric(10, 2);

notify pgrst, 'reload schema';
