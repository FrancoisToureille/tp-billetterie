# Livrable d'architecte

## 1. Schéma des composants et des flux

```mermaid
flowchart LR
  Front[Front web<br/>clé anon] -->|login, signup| Auth[Supabase Auth]
  Front -->|lecture RLS, RPC book_seat / confirm / cancel| PG[(Postgres + RLS)]
  PG -->|Realtime : places restantes, billets| Front
  Rev[Revendeurs A et B<br/>scripts] -->|X-Api-Key| RAPI[OpenFaaS<br/>reseller-api]
  RAPI -->|service_role, RPC reserve_seat| PG
  PG -->|trigger + pg_net, POST asynchrone| TGEN[OpenFaaS<br/>ticket-generator]
  TGEN -->|service_role : QR PNG| ST[Supabase Storage<br/>bucket privé]
  TGEN -->|billet ready| PG
  Front -->|URL signée| ST
```

Flux d'une réservation sur le site de l'association : le front appelle `book_seat` (une place « pending » pour 10 minutes), un trigger envoie un webhook asynchrone à OpenFaaS, la fonction génère le QR dans Storage et passe le billet à `ready`, Realtime pousse le changement au front. Le participant confirme ensuite (`confirm_my_reservation`).

## 2. Comment on empêche la survente, et ce que ça coûte

- La fonction `reserve_seat` pose un verrou de ligne (`SELECT ... FOR UPDATE`) sur l'événement, compare `seats_taken` à `capacity`, puis insère la réservation dans la même transaction. Les ventes d'un même événement sont donc sérialisées, quel que soit le canal. Tous les canaux passent par cette seule fonction : le front de l'association via l'enveloppe `book_seat`, les revendeurs via l'API OpenFaaS (clé `service_role`).
- Filet supplémentaire : la contrainte `seats_within_capacity` (`seats_taken <= capacity`) rend la survente impossible même en cas de bug applicatif.
- Coût en débit : une seule vente à la fois par événement, donc le débit d'un événement est plafonné par la durée d'une transaction (quelques millisecondes). Mesure réelle du test de charge (300 demandes simultanées, un seul événement de 100 places) : environ 247 demandes par seconde, latence p95 d'environ 1 s, exactement 100 places vendues (association 59, reseller_a 24, reseller_b 17). Les rapports sont dans `loadtest/results/`. Des événements différents restent parallèles. Pour un événement à très forte demande (milliers de ventes par seconde), il faudrait passer à un compteur par tranches ou à une file d'attente.
- Remise en vente : les réservations `pending` expirent après 10 minutes. L'expiration est paresseuse (appliquée au prochain passage sur l'événement), donc la correction ne dépend pas d'un cron ; `pg_cron` n'est qu'un filet de sécurité.

Limite connue sur les billets : le billet est généré à la réservation, et le QR n'est affiché qu'après confirmation. Après une annulation ou une expiration, la ligne `tickets` et le fichier QR restent lisibles par leur titulaire (la RLS filtre par utilisateur, pas par statut de réservation) ; le front ne les affiche plus. Amélioration possible : supprimer le billet à l'annulation ou à l'expiration.

## 3. Si un revendeur ne reçoit pas la réponse

Il renvoie la même demande avec la même `idempotency_key`. L'index unique `(channel, idempotency_key)` garantit qu'aucune seconde ligne n'est créée : l'API renvoie la réservation d'origine avec `replayed: true`. Une même clé avec un autre événement est refusée (`idempotency_key_reused`). S'il ne rejoue jamais, la place expire au bout de 10 minutes. Un `sold_out` n'est pas mémorisé : si une place se libère, un rejeu avec la même clé peut l'obtenir, ce qui est voulu.

## 4. Estimation de coût en production hébergée

Hypothèses : 50 événements et 5 000 réservations par mois, soit environ 5 000 billets (QR PNG d'environ 5 Ko, donc quelques dizaines de Mo cumulés), quelques centaines d'utilisateurs actifs, environ 20 clients Realtime connectés en moyenne, trafic revendeurs négligeable.

| Poste | Hypothèse | Coût mensuel estimé |
|---|---|---|
| Supabase Pro | 25 $ de base ; 8 Go de base, 100 Go de stockage, 250 Go de sortie, 100 000 utilisateurs actifs inclus (tarifs consultés sur supabase.com/pricing) | environ 25 $ |
| Calcul Supabase | instance de base couverte par le crédit de 10 $ de l'offre Pro | environ 0 à 5 $ |
| Hébergement OpenFaaS | un petit nœud k3s sur un VPS, 2 vCPU et 2 à 4 Go de RAM (hypothèse, à confirmer chez le fournisseur choisi) | environ 10 à 20 € |
| Dépassements | base, stockage et sortie très en dessous des quotas inclus | environ 0 |

Total : de l'ordre de 40 à 50 € par mois. Le poste dominant est le plancher fixe (Pro + nœud), pas l'usage : 5 000 réservations par mois représentent moins de 0,01 réservation par seconde en moyenne. À cette échelle, Supabase gratuit suffirait pour tester, mais il met le projet en pause après une semaine d'inactivité et n'a pas de sauvegardes, ce qui l'exclut pour une production.

## 5. Risques de lock-in

| Brique | Propre à | À réécrire pour partir |
|---|---|---|
| Supabase Auth (JWT, `auth.uid()`) | Supabase | système d'authentification ; les politiques RLS s'appuient sur `auth.uid()` |
| Politiques RLS, fonctions SQL, `reserve_seat` | Postgres standard | à peu près rien : le schéma et la logique se migrent avec un `pg_dump` |
| PostgREST (`from(...).select`, `rpc`) | Supabase | la couche d'accès du front, à remplacer par une API maison |
| Realtime (`postgres_changes`) | Supabase | un canal WebSocket ou SSE alimenté par `LISTEN/NOTIFY` |
| Storage (bucket, URL signées) | Supabase | stockage compatible S3, plus les règles d'accès |
| `pg_net` et trigger du webhook | extension Supabase | un worker ou une file (outbox) qui appelle le webhook |
| Fonctions OpenFaaS | peu : fonctions Python dans des conteneurs, déployées via `stack.yml` | portables vers tout moteur de conteneurs ; seul le gabarit `python3-http-debian` est propre à OpenFaaS |

Pour quitter Supabase : conserver Postgres (hébergé ailleurs), remplacer Auth, PostgREST, Realtime et Storage, et déplacer l'appel du webhook hors de `pg_net`. La logique métier critique (anti-survente, idempotence, expiration) reste en SQL standard et ne bouge pas.

Mesure qui réduit le risque : garder toute la logique métier dans des fonctions SQL et des conteneurs standards, et isoler l'accès à Supabase derrière une petite couche (le front ne parle qu'à quelques fonctions : `book_seat`, `confirm_my_reservation`, `cancel_my_reservation`). Ajouter une sauvegarde régulière avec `pg_dump` et un test de restauration sur un Postgres ordinaire, pour prouver que la sortie est possible avant d'en avoir besoin.
