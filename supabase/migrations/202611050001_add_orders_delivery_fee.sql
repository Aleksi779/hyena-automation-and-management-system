alter table public.orders
add column if not exists delivery_fee numeric(10, 2);

notify pgrst, 'reload schema';
