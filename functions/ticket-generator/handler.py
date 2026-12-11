"""Génération asynchrone d'un billet avec QR code.

Idempotence : tickets.reservation_id est UNIQUE. Un même déclenchement reçu deux fois
ne crée donc qu'une ligne ; le QR est écrit à un chemin déterministe (upsert).
Aucun secret dans le code : la clé service_role est un secret OpenFaaS monté en fichier.
"""
import io
import json
import os
import uuid

import qrcode
import requests

SUPABASE_URL = os.environ.get("SUPABASE_URL", "").rstrip("/")
SECRET_PATH = "/var/openfaas/secrets/supabase-service-key"
TIMEOUT = 10


def _headers():
    with open(SECRET_PATH) as f:
        key = f.read().strip()
    return {"apikey": key, "Authorization": f"Bearer {key}"}


def _reply(code, payload):
    return {"statusCode": code, "body": json.dumps(payload),
            "headers": {"Content-Type": "application/json"}}


def handle(event, context):
    try:
        body = json.loads(event.body or "{}")
        reservation_id = str(uuid.UUID(str(body.get("reservation_id"))))  # valide le format
    except (ValueError, TypeError):
        return _reply(400, {"error": "reservation_id invalide"})

    try:
        h = _headers()

        # 1. Relire l'état réel (on ne fait jamais confiance au corps du webhook)
        r = requests.get(f"{SUPABASE_URL}/rest/v1/reservations", headers=h, timeout=TIMEOUT,
                         params={"id": f"eq.{reservation_id}", "select": "id,event_id,user_id,status"})
        r.raise_for_status()
        rows = r.json()
        if not rows or rows[0]["user_id"] is None or rows[0]["status"] not in ("pending", "confirmed"):
            return _reply(200, {"skipped": True})
        res = rows[0]

        # 2. Créer la ligne billet, sans doublon possible (ON CONFLICT DO NOTHING)
        r = requests.post(f"{SUPABASE_URL}/rest/v1/tickets", timeout=TIMEOUT,
                          params={"on_conflict": "reservation_id"},
                          headers={**h, "Content-Type": "application/json",
                                   "Prefer": "resolution=ignore-duplicates,return=representation"},
                          json={"reservation_id": res["id"], "event_id": res["event_id"],
                                "user_id": res["user_id"]})
        r.raise_for_status()
        created = r.json()
        if created:
            ticket = created[0]
        else:  # déclenchement en double : on récupère le billet existant
            r = requests.get(f"{SUPABASE_URL}/rest/v1/tickets", headers=h, timeout=TIMEOUT,
                             params={"reservation_id": f"eq.{res['id']}", "select": "*"})
            r.raise_for_status()
            ticket = r.json()[0]
            if ticket["status"] == "ready":
                return _reply(200, {"ticket_id": ticket["id"], "duplicate": True})
            # sinon : génération précédente interrompue, on la reprend (écriture idempotente)

        # 3. QR code (contenu = id du billet, vérifiable en base à l'entrée)
        buf = io.BytesIO()
        qrcode.make(ticket["id"]).save(buf, format="PNG")
        path = f"{ticket['user_id']}/{ticket['id']}.png"

        r = requests.post(f"{SUPABASE_URL}/storage/v1/object/tickets/{path}", timeout=TIMEOUT,
                          headers={**h, "Content-Type": "image/png", "x-upsert": "true"},
                          data=buf.getvalue())
        r.raise_for_status()

        # 4. Billet prêt (déclenche l'événement Realtime côté front)
        r = requests.patch(f"{SUPABASE_URL}/rest/v1/tickets", headers={**h, "Content-Type": "application/json"},
                           timeout=TIMEOUT, params={"id": f"eq.{ticket['id']}"},
                           json={"status": "ready", "qr_path": path})
        r.raise_for_status()
        return _reply(200, {"ticket_id": ticket["id"], "status": "ready"})

    except (requests.RequestException, OSError) as exc:
        return _reply(500, {"error": str(exc)})
