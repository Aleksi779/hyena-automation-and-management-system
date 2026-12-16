alter table public.orders
    add column if not exists payment_method text,
    add column if not exists status text;

notify pgrst, 'reload schema';
