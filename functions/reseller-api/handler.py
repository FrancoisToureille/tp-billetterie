"""API des revendeurs partenaires.

- Le revendeur s'identifie par l'en-tête X-Api-Key (jamais par la base directement).
- Le canal (reseller_a, reseller_b) est déduit de la clé : le revendeur ne peut ni le choisir
  ni voir/modifier les ventes d'un autre canal.
- Toute la logique de stock est dans Postgres (reserve_seat, sous verrou) : cette fonction
  ne fait qu'authentifier, valider les entrées et traduire les résultats en codes HTTP.

Routes : POST /reserve | POST /confirm | POST /cancel | GET /sales
Si la réponse est perdue (timeout, 502), le revendeur REJOUE la même requête avec la même
idempotency_key : il récupère le résultat d'origine, jamais une seconde place.
"""
import hashlib
import json
import os
import time
import uuid

import requests

SUPABASE_URL = os.environ.get("SUPABASE_URL", "").rstrip("/")
SECRET_PATH = "/var/openfaas/secrets/supabase-service-key"
TIMEOUT = 10
CACHE_TTL = 30            # secondes ; une clé révoquée cesse de marcher au plus tard après ce délai
_key_cache = {}           # sha256(clé) -> (canal, expiration)

DB_ERRORS = {
    "event_not_found": 404, "reservation_not_found": 404,
    "event_past": 409, "idempotency_key_reused": 409,
    "reservation_expired": 409, "reservation_cancelled": 409,
}


def _headers():
    with open(SECRET_PATH) as f:
        key = f.read().strip()
    return {"apikey": key, "Authorization": f"Bearer {key}"}


def _reply(code, payload):
    return {"statusCode": code, "body": json.dumps(payload),
            "headers": {"Content-Type": "application/json"}}


def _rpc(name, params, h):
    return requests.post(f"{SUPABASE_URL}/rest/v1/rpc/{name}", timeout=TIMEOUT, json=params,
                         headers={**h, "Content-Type": "application/json"})


def _db_error(r):
    try:
        msg = r.json().get("message", "")
    except ValueError:
        msg = ""
    if msg in DB_ERRORS:
        return _reply(DB_ERRORS[msg], {"error": msg})
    return _reply(502, {"error": "erreur interne, rejouez la même requête"})


def _channel(event, h):
    api_key = event.headers.get("X-Api-Key", "")
    if not api_key or len(api_key) > 200:
        return None
    digest = hashlib.sha256(api_key.encode()).hexdigest()
    hit = _key_cache.get(digest)
    if hit and hit[1] > time.time():
        return hit[0]
    r = _rpc("verify_reseller_key", {"p_key": api_key}, h)
    r.raise_for_status()
    channel = r.json()
    if channel:
        _key_cache[digest] = (channel, time.time() + CACHE_TTL)
    return channel


def _uuid(v):
    try:
        return str(uuid.UUID(str(v)))
    except (ValueError, TypeError):
        return None


def _text(v):
    return v.strip() if isinstance(v, str) and 1 <= len(v.strip()) <= 128 else None


def _reserve(body, channel, h):
    event_id, idem, cust = _uuid(body.get("event_id")), _text(body.get("idempotency_key")), _text(body.get("customer_ref"))
    if not (event_id and idem and cust):
        return _reply(400, {"error": "event_id (uuid), idempotency_key et customer_ref (1-128 car.) requis"})
    r = _rpc("reserve_seat", {"p_event": event_id, "p_channel": channel, "p_idem": idem,
                              "p_user": None, "p_customer": cust}, h)
    if r.status_code != 200:
        return _db_error(r)
    row = r.json()[0]
    if row["out_status"] in ("sold_out", "already_booked"):
        return _reply(409, {"status": row["out_status"]})
    return _reply(200 if row["out_replayed"] else 201,
                  {"reservation_id": row["out_reservation_id"], "status": row["out_status"],
                   "replayed": row["out_replayed"]})


def _change(fn, body, channel, h):
    rid = _uuid(body.get("reservation_id"))
    if not rid:
        return _reply(400, {"error": "reservation_id (uuid) requis"})
    r = _rpc(fn, {"p_id": rid, "p_channel": channel, "p_user": None}, h)
    if r.status_code != 200:
        return _db_error(r)
    return _reply(200, {"reservation_id": rid, "status": r.json()})


def _sales(channel, h):
    # Le filtre vient de la clé, jamais de la requête : on ne voit que ses propres ventes.
    r = requests.get(f"{SUPABASE_URL}/rest/v1/reservations", headers=h, timeout=TIMEOUT,
                     params={"channel": f"eq.{channel}", "order": "created_at.desc", "limit": "200",
                             "select": "id,event_id,status,customer_ref,created_at"})
    r.raise_for_status()
    return _reply(200, {"channel": channel, "sales": r.json()})


def handle(event, context):
    try:
        h = _headers()
        channel = _channel(event, h)
        if not channel:
            return _reply(401, {"error": "clé API invalide"})
        path, method = event.path.rstrip("/"), event.method
        if method == "GET" and path == "/sales":
            return _sales(channel, h)
        if method == "POST" and path in ("/reserve", "/confirm", "/cancel"):
            try:
                body = json.loads(event.body or "{}")
            except ValueError:
                return _reply(400, {"error": "JSON invalide"})
            if not isinstance(body, dict):
                return _reply(400, {"error": "objet JSON attendu"})
            if path == "/reserve":
                return _reserve(body, channel, h)
            return _change("confirm_reservation" if path == "/confirm" else "cancel_reservation",
                           body, channel, h)
        return _reply(404, {"error": "route inconnue"})
    except (requests.RequestException, OSError):
        return _reply(502, {"error": "service indisponible, rejouez la même requête"})
