-- =====================================================================
-- Étape 2 : billets asynchrones (webhook -> OpenFaaS) et stockage privé
-- =====================================================================

-- pg_net : appels HTTP asynchrones depuis Postgres.
create extension if not exists pg_net;

-- Configuration d'environnement (URL du webhook). Pas un secret, mais propre à chaque machine :
-- elle est insérée par une commande du README, pas versionnée ici.
create table public.app_config (key text primary key, value text not null);
alter table public.app_config enable row level security;       -- aucune policy
revoke all on public.app_config from anon, authenticated;

-- Notification envoyée APRÈS commit (pg_net est asynchrone) vers OpenFaaS (route /async-function/ :
-- l'appel est mis en file NATS et la réponse est immédiate).
-- Le corps ne contient que l'id de réservation : la fonction relit l'état réel en base.
-- Un appel forgé ne peut donc au pire que (re)déclencher la génération d'un billet légitime, idempotente.
create or replace function public.notify_reservation() returns trigger
language plpgsql security definer set search_path = public as $$
declare v_url text;
begin
  select value into v_url from app_config where key = 'ticket_webhook_url';
  if v_url is not null then
    perform net.http_post(
      url := v_url,
      body := jsonb_build_object('reservation_id', new.id),
      headers := '{"Content-Type":"application/json"}'::jsonb);
  end if;
  return new;
end $$;

-- Billets pour les participants uniquement (les clients des revendeurs n'ont pas de compte).
create trigger reservation_created_webhook after insert on public.reservations
  for each row when (new.user_id is not null)
  execute function public.notify_reservation();

-- Bucket privé : un participant ne lit que le dossier portant son id.
insert into storage.buckets (id, name, public) values ('tickets', 'tickets', false)
  on conflict (id) do nothing;

create policy tickets_qr_read_own on storage.objects for select to authenticated
  using (bucket_id = 'tickets' and (storage.foldername(name))[1] = auth.uid()::text);
-- Aucune policy d'écriture : seul le service_role (la fonction OpenFaaS) dépose les fichiers.
