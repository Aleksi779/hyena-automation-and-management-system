-- Enforce the six-month retention policy for Messenger chat records.
-- Keep order and accounting history, but detach the Messenger-scoped identifier.
create extension if not exists pg_cron with schema pg_catalog;

grant usage on schema cron to postgres;
grant all privileges on all tables in schema cron to postgres;

alter table public.orders
    drop constraint if exists orders_psid_fkey;

alter table public.orders
    alter column psid drop not null;

create or replace function public.purge_expired_customer_chats()
returns integer
language plpgsql
security definer
set search_path = ''
as $$
declare
    v_psid text;
    v_deleted_conversations integer := 0;
begin
    for v_psid in
        select c.psid
        from public.conversations as c
        where coalesce(
            (
                select max(m.created_at)
                from public.messages as m
                where m.psid = c.psid
            ),
            nullif(pg_catalog.to_jsonb(c) ->> 'last_message_at', '')::timestamptz,
            nullif(pg_catalog.to_jsonb(c) ->> 'created_at', '')::timestamptz,
            '-infinity'::timestamptz
        ) < pg_catalog.now() - interval '6 months'
    loop
        delete from public.messages
        where psid = v_psid;

        update public.orders
        set psid = null
        where psid = v_psid;

        delete from public.conversations
        where psid = v_psid;

        v_deleted_conversations := v_deleted_conversations + 1;
    end loop;

    return v_deleted_conversations;
end;
$$;

revoke all on function public.purge_expired_customer_chats()
    from public, anon, authenticated;
grant execute on function public.purge_expired_customer_chats()
    to postgres, service_role;

select cron.schedule(
    'hyena-chat-retention-6m',
    '17 2 * * *',
    'select public.purge_expired_customer_chats();'
);

notify pgrst, 'reload schema';

