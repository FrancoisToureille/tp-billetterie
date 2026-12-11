-- Test de la remise en vente (à lancer dans psql, rôle postgres, sur un événement existant).
-- Tout est annulé à la fin (rollback) : aucune donnée n'est conservée.
begin;
  select seats_taken as avant from events order by created_at desc limit 1;

  -- 1. une place est prise : seats_taken augmente de 1
  select * from reserve_seat((select id from events order by created_at desc limit 1), 'association',
         'expiry-test', (select id from profiles where role = 'participant' limit 1), null);
  select seats_taken as apres_reservation from events order by created_at desc limit 1;

  -- 2. on simule 11 minutes d'attente sans confirmation
  update reservations set expires_at = now() - interval '1 minute' where idempotency_key = 'expiry-test';

  -- 3. le balayage remet la place en vente : seats_taken revient à sa valeur d'origine
  select expire_pending();
  select seats_taken as apres_expiration from events order by created_at desc limit 1;
  select status from reservations where idempotency_key = 'expiry-test';   -- attendu : expired
rollback;
