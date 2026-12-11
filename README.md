# TP billetterie — FaaS et BaaS (Supabase + OpenFaaS)

Billetterie d'événements avec trois canaux de vente sur un stock unique (le site de l'association et deux revendeurs). Supabase fournit l'authentification, la base, le stockage et le temps réel. OpenFaaS (sur k3d) exécute la logique asynchrone : génération des billets et API des revendeurs.

Le livrable d'architecte est dans [ARCHITECTURE.md](ARCHITECTURE.md).

## Arborescence

```
supabase/migrations/   schéma, RLS, réservation anti-survente, webhook des billets
functions/ticket-generator/   OpenFaaS : génère le QR et met à jour le billet
functions/reseller-api/       OpenFaaS : API des revendeurs (clé par revendeur)
scripts/               génération des clés revendeurs, config du front
loadtest/              test de charge, test d'expiration, rapports (results/)
frontend/              page unique (supabase-js via CDN, aucune installation)
stack.yml              déploiement OpenFaaS
```

## Prérequis (Fedora)

Docker (utilisable sans sudo : `sudo usermod -aG docker $USER`, puis rouvrir la session), Supabase CLI, k3d, kubectl, helm, faas-cli, arkade, psql, Python 3 avec `requests`.

## Tout lancer

```bash
# 1. Supabase (applique les migrations)
supabase start
supabase db reset
set -a; eval "$(supabase status -o env)"; set +a     # exporte API_URL, ANON_KEY, SERVICE_ROLE_KEY...

# 2. OpenFaaS sur k3d
k3d cluster create tp
arkade install openfaas --set faasnetes.imagePullPolicy=IfNotPresent
kubectl port-forward -n openfaas svc/gateway 8080:8080 --address 0.0.0.0 &
PASSWORD=$(kubectl get secret -n openfaas basic-auth -o jsonpath="{.data.basic-auth-password}" | base64 -d)
echo $PASSWORD | faas-cli login --password-stdin

# 3. Secret et déploiement des fonctions
faas-cli secret create supabase-service-key --from-literal="$SERVICE_ROLE_KEY"
faas-cli template store pull python3-http-debian
faas-cli build -f stack.yml
k3d image import ticket-generator:0.1 reseller-api:0.1 -c tp
faas-cli deploy -f stack.yml

# 4. Brancher le webhook (URL stockée en base, pas dans les migrations)
HOST_IP=$(ip -4 addr show docker0 | grep -oP '(?<=inet )[\d.]+')
psql postgresql://postgres:postgres@127.0.0.1:54322/postgres -c \
  "insert into app_config values ('ticket_webhook_url','http://$HOST_IP:8080/async-function/ticket-generator')"

# 5. Clés des revendeurs (hash en base, clés en clair dans .secrets/, ignoré par Git)
python3 scripts/make_reseller_keys.py

# 6. Front
bash scripts/make_front_config.sh
cd frontend && python3 -m http.server 3000        # puis http://localhost:3000
```

Si le webhook n'arrive pas, vérifier le pare-feu (`firewalld`, zone docker, port 8080) puis :
`select status_code, error_msg from net._http_response order by id desc limit 5;`

## Secrets

Aucun secret dans le dépôt : la clé `service_role` est un secret OpenFaaS, les clés revendeurs sont dans `.secrets/` (ignoré), `frontend/config.js` (ignoré) ne contient que la clé `anon`, publique par conception et limitée par la RLS. Le `.gitignore` exclut aussi `build/` et `template/`, générés par `faas-cli` (ils se recréent avec les commandes ci-dessus). Vérification : `git check-ignore -v .secrets/reseller_keys.json frontend/config.js`.

## Vérifier le cloisonnement des données

Récupérer d'abord les identifiants avec les droits administrateur (la RLS s'applique sous le rôle `authenticated`) :

```sql
select id, role from profiles;
```

Puis, pour chaque utilisateur, remplacer `<UUID>` :

```sql
begin;
set local role authenticated;
select set_config('request.jwt.claims', '{"sub":"<UUID>","role":"authenticated"}', true);
select count(*) from tickets;
select count(*) from reservations;
rollback;
```

Résultats obtenus (base après le test de charge, une réservation de test du participant) :

| Connecté en tant que | tickets | reservations | réservations hors périmètre |
|---|---|---|---|
| Participant (titulaire) | 1 | 1 | 0 (aucune réservation des autres) |
| Organisateur | 0 | 102 (toutes celles de ses événements) | 0 (aucune hors de ses événements) |

Rôle non modifiable par l'utilisateur (même transaction, avec l'UUID du participant) :

```sql
update profiles set role = 'organizer' where id = '<UUID>';
-- résultat obtenu : ERROR: permission denied for table profiles
```

Le message PostgreSQL qui suggère un `GRANT` est automatique : ce refus est le comportement voulu.

Le billet (fichier QR) est dans un bucket privé : seul le dossier portant l'identifiant de l'utilisateur lui est lisible.

## Test de charge (300 demandes, 100 places)

```bash
set -a; eval "$(supabase status -o env)"; set +a
python3 loadtest/load_test.py
```

Le script crée un événement de 100 places et 80 comptes de test, envoie 300 demandes simultanées sur les trois canaux (dont 20 rejeux par canal), puis contrôle la base elle-même. Le rapport est écrit dans `loadtest/results/`.

Dernier résultat enregistré : exactement 100 places vendues (association 59, reseller_a 24, reseller_b 17), `seats_taken = 100`, aucun doublon de clé d'idempotence, aucun acheteur avec deux places, environ 247 demandes par seconde, latence p95 d'environ 1 s.

Remise en vente après 10 minutes : `psql postgresql://postgres:postgres@127.0.0.1:54322/postgres -f loadtest/test_expiry.sql` (les trois valeurs de `seats_taken` doivent être N, N+1, puis N).

## API des revendeurs

Chaque revendeur s'identifie par l'en-tête `X-Api-Key` ; il n'accède jamais à la base.

```bash
KEY=$(python3 -c "import json;print(json.load(open('.secrets/reseller_keys.json'))['reseller_a'])")
curl -X POST http://127.0.0.1:8080/function/reseller-api/reserve -H "X-Api-Key: $KEY" \
  -H 'Content-Type: application/json' \
  -d '{"event_id":"<UUID événement>","idempotency_key":"k1","customer_ref":"client-1"}'
curl http://127.0.0.1:8080/function/reseller-api/sales -H "X-Api-Key: $KEY"
```

Premier appel : `replayed: false`. Même appel rejoué : `replayed: true` et même `reservation_id`. Mauvaise clé : 401. L'organisateur voit les ventes de tous les canaux dans le front (vue `sales_by_channel`).

## Parcours du front

1. Créer un organisateur et un événement.
2. Dans une fenêtre privée, créer un participant, réserver puis confirmer.
3. Les places restantes se mettent à jour chez l'organisateur sans recharger.
4. Le billet passe de « en cours de génération » à « Prêt » avec son QR.
5. Annuler libère la place.

Sans paiement, le bouton « Confirmer » simule la confirmation. Une réservation non confirmée sous 10 minutes revient dans le stock.

Le billet est généré dès la réservation (asynchrone, statut « en cours de génération » puis « prêt »), mais le QR n'est affiché qu'après confirmation. Limite connue : après une annulation ou une expiration, la ligne `tickets` et le fichier QR restent en base et lisibles par leur titulaire (le front ne les affiche plus).