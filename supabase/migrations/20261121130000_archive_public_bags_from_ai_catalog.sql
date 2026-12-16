-- Keep bag rows for order history, but hide owner-archived inventory from AI catalogs.
alter table public.bags
    add column if not exists archived_at timestamptz;

update public.bags as b
   set archived_at = i.deleted_at
  from public.business_inventory as i
 where i.public_bag_id = b.id
   and i.deleted_at is not null
   and b.archived_at is null;

notify pgrst, 'reload schema';
