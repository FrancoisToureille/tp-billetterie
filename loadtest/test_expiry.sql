-- Test de la remise en vente : une place réservée mais non confirmée revient dans le stock.
-- Autonome : crée son propre événement (1 place, dans le futur) et annule tout à la fin.
\set ON_ERROR_STOP on
begin;

insert into events(organizer_id, title, starts_at, location, capacity)
  select id, 'TEST expiration', now() + interval '30 days', 'Test', 1
  from profiles where role = 'organizer' limit 1
  returning id as ev
\gset

\echo '1. Le client 1 réserve la seule place (attendu : pending)'
select out_status from reserve_seat(:'ev', 'reseller_a', 'exp-1', null, 'client-exp-1');

\echo '2. Le client 2 essaie : plus de place (attendu : sold_out)'
select out_status from reserve_seat(:'ev', 'reseller_a', 'exp-2', null, 'client-exp-2');

\echo '3. On simule 10 minutes sans confirmation pour le client 1'
update reservations set expires_at = now() - interval '1 minute'
  where event_id = :'ev' and customer_ref = 'client-exp-1';

\echo '4. Le client 3 réserve : la place du client 1 est remise en vente (attendu : pending)'
select out_status from reserve_seat(:'ev', 'reseller_a', 'exp-3', null, 'client-exp-3');

\echo '5. Etat final (attendu : client-exp-1 expired, client-exp-3 pending, seats_taken = 1)'
select customer_ref, status from reservations where event_id = :'ev' order by created_at;
select seats_taken from events where id = :'ev';

rollback;