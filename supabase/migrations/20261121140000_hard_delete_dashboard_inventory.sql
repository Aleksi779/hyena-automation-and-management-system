-- Remove owner-deleted products from storage tables while preserving order history.
alter table public.orders
    add column if not exists bag_name_snapshot text,
    add column if not exists bag_snapshot jsonb;

alter table public.orders
    alter column bag_id drop not null;

create or replace function public.delete_dashboard_inventory(p_inventory_id uuid)
returns jsonb
language plpgsql
security definer
set search_path = ''
as $$
declare
    v_inventory public.business_inventory%rowtype;
    v_bag public.bags%rowtype;
    v_bag_found boolean := false;
    v_orders_preserved integer := 0;
begin
    select *
      into v_inventory
      from public.business_inventory
     where id = p_inventory_id
     for update;
    if not found then
        raise exception 'INVENTORY_NOT_FOUND' using errcode = 'P0002';
    end if;

    if v_inventory.public_bag_id is not null then
        select *
          into v_bag
          from public.bags
         where id = v_inventory.public_bag_id
         for update;
        v_bag_found := found;
    end if;

    delete from public.business_inventory
     where id = p_inventory_id;

    if v_bag_found then
        update public.orders as o
           set bag_name_snapshot = coalesce(o.bag_name_snapshot, v_bag.name),
               bag_snapshot = coalesce(
                   o.bag_snapshot,
                   pg_catalog.jsonb_build_object(
                       'id', v_bag.id,
                       'name', v_bag.name,
                       'brand', v_bag.brand,
                       'model', v_bag.model,
                       'description', v_bag.description,
                       'price', v_bag.price,
                       'material', v_bag.material,
                       'size', v_bag.size,
                       'dimensions', v_bag.dimensions,
                       'color', v_bag.color,
                       'photos', v_bag.photos,
                       'stock', v_bag.stock,
                       'status', v_bag.status,
                       'created_at', v_bag.created_at
                   )
               ),
               bag_id = null
         where o.bag_id = v_bag.id;
        get diagnostics v_orders_preserved = row_count;

        delete from public.ad_bags
         where bag_id = v_bag.id;

        delete from public.bags
         where id = v_bag.id;
    end if;

    return pg_catalog.jsonb_build_object(
        'orders_preserved', v_orders_preserved,
        'preserve_public_photos', v_orders_preserved > 0
    );
end;
$$;

revoke all on function public.delete_dashboard_inventory(uuid)
    from public, anon, authenticated;
grant execute on function public.delete_dashboard_inventory(uuid)
    to service_role;

notify pgrst, 'reload schema';
