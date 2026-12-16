alter table public.conversations
    add column if not exists order_stage text;

notify pgrst, 'reload schema';
