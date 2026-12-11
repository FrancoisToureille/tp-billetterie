-- =====================================================================
-- TP billetterie : schéma, rôles, RLS, réservation anti-survente
-- Recréer la base : `supabase db reset` (applique les migrations)
-- =====================================================================
create extension if not exists pgcrypto with schema extensions;

-- ---------- 1. Profils et rôles ----------------------------------------
create table public.profiles (
  id uuid primary key references auth.users(id) on delete cascade,
  role text not null check (role in ('organizer','participant')),
  created_at timestamptz not null default now()
);

-- Le rôle est fixé à l'inscription (metadata `role`), toute autre valeur => participant.
-- Il n'existe aucune policy ni aucun droit UPDATE sur profiles : le rôle est immuable côté client.
create or replace function public.handle_new_user() returns trigger
language plpgsql security definer set search_path = public as $$
begin
  insert into public.profiles(id, role)
  values (new.id,
          case when new.raw_user_meta_data->>'role' = 'organizer' then 'organizer' else 'participant' end);
  return new;
end $$;

create trigger on_auth_user_created after insert on auth.users
  for each row execute function public.handle_new_user();

create or replace function public.is_organizer() returns boolean
language sql stable security definer set search_path = public as $$
  select exists (select 1 from public.profiles where id = auth.uid() and role = 'organizer');
$$;

-- ---------- 2. Canaux de vente ----------------------------------------
create table public.channels (id text primary key);
insert into public.channels values ('association'), ('reseller_a'), ('reseller_b');

-- Clés API des revendeurs : uniquement le hash SHA-256, jamais la clé en clair.
-- Les hash sont insérés par un script (cf. README), pas par cette migration.
create table public.reseller_keys (
  channel text primary key references public.channels(id),
  key_hash text not null
);

-- ---------- 3. Événements ---------------------------------------------
create table public.events (
  id uuid primary key default gen_random_uuid(),
  organizer_id uuid not null references public.profiles(id),
  title text not null,
  starts_at timestamptz not null,
  location text not null,
  capacity int not null check (capacity > 0),
  seats_taken int not null default 0,          -- places pending + confirmed, maintenu sous verrou
  created_at timestamptz not null default now(),
  constraint seats_within_capacity check (seats_taken between 0 and capacity)
);

-- ---------- 4. Réservations -------------------------------------------
create table public.reservations (
  id uuid primary key default gen_random_uuid(),
  event_id uuid not null references public.events(id) on delete cascade,
  channel text not null references public.channels(id),
  user_id uuid references public.profiles(id),   -- null pour un client de revendeur
  customer_ref text,                              -- référence client côté revendeur
  idempotency_key text not null,
  status text not null check (status in ('pending','confirmed','cancelled','expired')),
  created_at timestamptz not null default now(),
  expires_at timestamptz not null,
  confirmed_at timestamptz,
  check ((user_id is not null) <> (customer_ref is not null))
);
-- Pas de double vente : une même demande rejouée (canal + clé) ne crée qu'une ligne.
create unique index reservations_idem_uq on public.reservations(channel, idempotency_key);
-- Une seule place active par participant et par événement.
create unique index reservations_user_uq on public.reservations(event_id, user_id)
  where user_id is not null and status in ('pending','confirmed');
create unique index reservations_customer_uq on public.reservations(event_id, channel, customer_ref)
  where customer_ref is not null and status in ('pending','confirmed');
create index reservations_expiry_idx on public.reservations(expires_at) where status = 'pending';

-- ---------- 5. Billets (alimentés par OpenFaaS, étape 2) ----------------
create table public.tickets (
  id uuid primary key default gen_random_uuid(),
  reservation_id uuid not null unique references public.reservations(id) on delete cascade, -- idempotence
  event_id uuid not null references public.events(id) on delete cascade,
  user_id uuid not null references public.profiles(id),
  status text not null default 'generating' check (status in ('generating','ready')),
  qr_path text,                                  -- chemin dans Storage (bucket privé)
  created_at timestamptz not null default now()
);

-- ---------- 6. Logique de stock (SECTION CRITIQUE) ----------------------
-- Règle d'or : toute modification du stock d'un événement se fait en tenant
-- le verrou de la ligne `events` (SELECT ... FOR UPDATE). Les ventes d'un même
-- événement sont donc sérialisées ; celles d'événements différents restent parallèles.

-- Libère les réservations pending expirées d'un événement. Appelée verrou déjà pris.
create or replace function public._expire_event(p_event uuid) returns void
language plpgsql security definer set search_path = public as $$
declare n int;
begin
  update reservations set status = 'expired'
   where event_id = p_event and status = 'pending' and expires_at <= now();
  get diagnostics n = row_count;
  if n > 0 then
    update events set seats_taken = seats_taken - n where id = p_event;
  end if;
end $$;

create or replace function public.reserve_seat(
  p_event uuid, p_channel text, p_idem text, p_user uuid, p_customer text)
returns table(out_reservation_id uuid, out_status text, out_replayed boolean)
language plpgsql security definer set search_path = public as $$
declare v_ev events; v_res reservations;
begin
  select * into v_ev from events where id = p_event for update;      -- verrou
  if not found then raise exception 'event_not_found'; end if;
  if v_ev.starts_at <= now() then raise exception 'event_past'; end if;

  -- Rejeu : même canal + même clé => on renvoie le résultat d'origine.
  select * into v_res from reservations r where r.channel = p_channel and r.idempotency_key = p_idem;
  if found then
    if v_res.event_id <> p_event then raise exception 'idempotency_key_reused'; end if;
    return query select v_res.id, v_res.status, true; return;
  end if;

  perform _expire_event(p_event);                                    -- remise en vente paresseuse
  select * into v_ev from events where id = p_event;

  if v_ev.seats_taken >= v_ev.capacity then
    return query select null::uuid, 'sold_out'::text, false; return;
  end if;

  begin
    insert into reservations(event_id, channel, user_id, customer_ref, idempotency_key, status, expires_at)
    values (p_event, p_channel, p_user, p_customer, p_idem, 'pending', now() + interval '10 minutes')
    returning * into v_res;
  exception when unique_violation then
    select * into v_res from reservations r where r.channel = p_channel and r.idempotency_key = p_idem;
    if found then return query select v_res.id, v_res.status, true; return; end if;
    return query select null::uuid, 'already_booked'::text, false; return;
  end;

  update events set seats_taken = seats_taken + 1 where id = p_event;
  return query select v_res.id, v_res.status, false;
end $$;

create or replace function public.confirm_reservation(p_id uuid, p_channel text, p_user uuid)
returns text language plpgsql security definer set search_path = public as $$
declare v_event uuid; v_status text;
begin
  select event_id into v_event from reservations
   where id = p_id and channel = p_channel and (p_user is null or user_id = p_user);
  if not found then raise exception 'reservation_not_found'; end if;

  perform 1 from events where id = v_event for update;               -- même ordre de verrous partout
  perform _expire_event(v_event);

  select status into v_status from reservations where id = p_id;
  if v_status = 'confirmed' then return 'confirmed'; end if;          -- confirmation idempotente
  if v_status <> 'pending' then raise exception 'reservation_%', v_status; end if;
  update reservations set status = 'confirmed', confirmed_at = now() where id = p_id;
  return 'confirmed';
end $$;

create or replace function public.cancel_reservation(p_id uuid, p_channel text, p_user uuid)
returns text language plpgsql security definer set search_path = public as $$
declare v_event uuid; v_status text;
begin
  select event_id into v_event from reservations
   where id = p_id and channel = p_channel and (p_user is null or user_id = p_user);
  if not found then raise exception 'reservation_not_found'; end if;

  perform 1 from events where id = v_event for update;
  perform _expire_event(v_event);

  select status into v_status from reservations where id = p_id;
  if v_status in ('cancelled','expired') then return v_status; end if;
  update reservations set status = 'cancelled' where id = p_id;
  update events set seats_taken = seats_taken - 1 where id = v_event;
  return 'cancelled';
end $$;

-- Balayage périodique (filet de sécurité ; l'expiration paresseuse suffit à la correction).
create or replace function public.expire_pending() returns int
language plpgsql security definer set search_path = public as $$
declare r record; total int := 0;
begin
  for r in select distinct event_id from reservations
            where status = 'pending' and expires_at <= now() order by event_id loop
    perform 1 from events where id = r.event_id for update;
    perform _expire_event(r.event_id);
    total := total + 1;
  end loop;
  return total;
end $$;

-- Planification : décommenter si pg_cron est disponible dans votre Supabase local.
-- create extension if not exists pg_cron;
-- select cron.schedule('expire-pending', '* * * * *', $$ select public.expire_pending() $$);

-- Authentification d'un revendeur : renvoie son canal, ou null.
create or replace function public.verify_reseller_key(p_key text) returns text
language sql stable security definer set search_path = public, extensions as $$
  select channel from reseller_keys
   where key_hash = encode(digest(p_key, 'sha256'), 'hex');
$$;

-- Enveloppes pour le front de l'association (canal 'association', identité = auth.uid()).
create or replace function public.book_seat(p_event uuid, p_idempotency_key text)
returns table(out_reservation_id uuid, out_status text, out_replayed boolean)
language plpgsql security definer set search_path = public as $$
begin
  if auth.uid() is null then raise exception 'not_authenticated'; end if;
  return query select * from reserve_seat(p_event, 'association', p_idempotency_key, auth.uid(), null);
end $$;

create or replace function public.confirm_my_reservation(p_id uuid) returns text
language sql security definer set search_path = public as $$
  select confirm_reservation(p_id, 'association', auth.uid());
$$;

create or replace function public.cancel_my_reservation(p_id uuid) returns text
language sql security definer set search_path = public as $$
  select cancel_reservation(p_id, 'association', auth.uid());
$$;

-- ---------- 7. Garde-fous sur la capacité ------------------------------
create or replace function public.events_guard() returns trigger language plpgsql as $$
begin
  if new.capacity < old.seats_taken then
    raise exception 'capacity_below_seats_taken';
  end if;
  return new;
end $$;
create trigger events_guard_trg before update of capacity on public.events
  for each row execute function public.events_guard();

-- ---------- 8. Droits (principe : tout fermé, on ouvre au strict nécessaire) --
revoke all on public.profiles, public.channels, public.reseller_keys,
              public.events, public.reservations, public.tickets from anon, authenticated;

grant select on public.profiles, public.reservations, public.tickets to authenticated;
grant select on public.events to authenticated;
-- Colonnes écrivables par l'organisateur : jamais seats_taken ni organizer_id (fixé par la policy).
grant insert (organizer_id, title, starts_at, location, capacity) on public.events to authenticated;
grant update (title, starts_at, location, capacity) on public.events to authenticated;
grant delete on public.events to authenticated;

-- Les fonctions de stock sont réservées au service_role (API revendeurs, fonctions OpenFaaS).
revoke execute on function public.reserve_seat(uuid,text,text,uuid,text),
                           public.confirm_reservation(uuid,text,uuid),
                           public.cancel_reservation(uuid,text,uuid),
                           public.expire_pending(),
                           public.verify_reseller_key(text),
                           public._expire_event(uuid) from public, anon, authenticated;
grant execute on function public.reserve_seat(uuid,text,text,uuid,text),
                          public.confirm_reservation(uuid,text,uuid),
                          public.cancel_reservation(uuid,text,uuid),
                          public.expire_pending(),
                          public.verify_reseller_key(text) to service_role;
-- Enveloppes front : authentifiés uniquement.
revoke execute on function public.book_seat(uuid,text), public.confirm_my_reservation(uuid),
                           public.cancel_my_reservation(uuid) from public, anon;
grant execute on function public.book_seat(uuid,text), public.confirm_my_reservation(uuid),
                          public.cancel_my_reservation(uuid) to authenticated;

-- ---------- 9. RLS -----------------------------------------------------
alter table public.profiles      enable row level security;
alter table public.events        enable row level security;
alter table public.reservations  enable row level security;
alter table public.tickets       enable row level security;
alter table public.channels      enable row level security;
alter table public.reseller_keys enable row level security;   -- aucune policy : inaccessible hors service_role

create policy profiles_select_own on public.profiles for select to authenticated
  using (id = auth.uid());

create policy events_select_all on public.events for select to authenticated using (true);
create policy events_insert_organizer on public.events for insert to authenticated
  with check (organizer_id = auth.uid() and public.is_organizer());
create policy events_update_own on public.events for update to authenticated
  using (organizer_id = auth.uid()) with check (organizer_id = auth.uid());
create policy events_delete_own on public.events for delete to authenticated
  using (organizer_id = auth.uid());

-- Un participant voit ses réservations ; un organisateur voit celles de SES événements.
create policy reservations_select on public.reservations for select to authenticated
  using (user_id = auth.uid()
         or exists (select 1 from public.events e
                    where e.id = reservations.event_id and e.organizer_id = auth.uid()));

-- Billet : uniquement son titulaire.
create policy tickets_select_own on public.tickets for select to authenticated
  using (user_id = auth.uid());

-- Ventes par canal pour l'organisateur (filtrées par la RLS de reservations).
create view public.sales_by_channel with (security_invoker = true) as
  select e.id as event_id, e.title, r.channel,
         count(*) filter (where r.status in ('pending','confirmed')) as held,
         count(*) filter (where r.status = 'confirmed')              as confirmed
  from public.events e join public.reservations r on r.event_id = e.id
  group by e.id, e.title, r.channel;
grant select on public.sales_by_channel to authenticated;

-- ---------- 10. Temps réel ---------------------------------------------
-- Les places restantes = capacity - seats_taken, poussées par Realtime (filtré par RLS).
alter publication supabase_realtime add table public.events;
alter publication supabase_realtime add table public.tickets;
