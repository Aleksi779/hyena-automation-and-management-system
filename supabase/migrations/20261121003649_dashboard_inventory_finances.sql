-- Owner-only dashboard data. Business costs and supplier details stay out of
-- public.bags, the only product table used to build Gemini context.

alter table public.bags
    add column if not exists brand text,
    add column if not exists model text,
    add column if not exists dimensions text;

create table if not exists public.business_inventory (
    id uuid primary key default gen_random_uuid(),
    sku text,
    name text not null,
    brand text,
    model text,
    color text,
    material text,
    size text,
    dimensions text,
    weight_grams numeric(9, 2),
    description text,
    price numeric(10, 2) not null check (price >= 0),
    purchase_cost numeric(10, 2) not null check (purchase_cost >= 0),
    shipping_cost numeric(10, 2) not null default 0 check (shipping_cost >= 0),
    customs_cost numeric(10, 2) not null default 0 check (customs_cost >= 0),
    other_unit_cost numeric(10, 2) not null default 0 check (other_unit_cost >= 0),
    quantity integer not null default 1 check (quantity > 0),
    arrival_status text not null default 'in_transit'
        check (arrival_status in ('in_transit', 'arrived')),
    purchase_date date not null default current_date,
    arrived_at timestamptz,
    product_url text,
    private_notes text,
    inventory_photo_path text,
    public_bag_id uuid unique references public.bags(id) on delete set null,
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now(),
    deleted_at timestamptz
);

create index if not exists business_inventory_status_idx
    on public.business_inventory (arrival_status, updated_at desc)
    where deleted_at is null;
create index if not exists business_inventory_public_bag_idx
    on public.business_inventory (public_bag_id)
    where public_bag_id is not null;

alter table public.business_inventory enable row level security;
revoke all on table public.business_inventory from anon, authenticated;
grant select, insert, update, delete on table public.business_inventory to service_role;

create table if not exists public.business_expenses (
    id uuid primary key default gen_random_uuid(),
    expense_date date not null default current_date,
    category text not null check (length(trim(category)) > 0),
    description text not null check (length(trim(description)) > 0),
    amount numeric(10, 2) not null check (amount > 0),
    vendor text,
    notes text,
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now(),
    deleted_at timestamptz
);

create index if not exists business_expenses_date_idx
    on public.business_expenses (expense_date desc)
    where deleted_at is null;

alter table public.business_expenses enable row level security;
revoke all on table public.business_expenses from anon, authenticated;
grant select, insert, update, delete on table public.business_expenses to service_role;

alter table public.orders
    add column if not exists payment_received_at timestamptz,
    add column if not exists payment_received_amount numeric(10, 2) not null default 0,
    add column if not exists payment_received_by text,
    add column if not exists delivered_at timestamptz,
    add column if not exists item_cost_snapshot numeric(10, 2),
    add column if not exists item_price_snapshot numeric(10, 2);

create index if not exists orders_payment_received_at_idx
    on public.orders (payment_received_at desc)
    where payment_received_at is not null;

-- Snapshot costs when an order is first saved, without adding private inventory
-- fields to the public bags table or to the AI-facing product context.
create schema if not exists private;

create or replace function private.snapshot_dashboard_order_values()
returns trigger
language plpgsql
security definer
set search_path = ''
as $$
begin
    if new.bag_id is not null
       and (tg_op = 'INSERT' or new.bag_id is distinct from old.bag_id or new.item_cost_snapshot is null) then
        select i.purchase_cost + i.shipping_cost + i.customs_cost + i.other_unit_cost
          into new.item_cost_snapshot
          from public.business_inventory as i
         where i.public_bag_id = new.bag_id
           and i.deleted_at is null
         limit 1;
    end if;

    if new.total is not null then
        new.item_price_snapshot := greatest(new.total - coalesce(new.delivery_fee, 0), 0);
    end if;
    return new;
end;
$$;

revoke all on function private.snapshot_dashboard_order_values() from public, anon, authenticated;

drop trigger if exists snapshot_dashboard_order_values on public.orders;
create trigger snapshot_dashboard_order_values
before insert or update of bag_id, total, delivery_fee
on public.orders
for each row
execute function private.snapshot_dashboard_order_values();

notify pgrst, 'reload schema';
