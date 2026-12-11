#!/usr/bin/env python3
"""Test de charge : 300 demandes simultanées, 3 canaux, 1 événement de 100 places.

Chaque canal envoie 100 demandes : 80 acheteurs distincts + 20 REJEUX (même clé d'idempotence).
Soit 240 acheteurs distincts pour 100 places. Les demandes partent toutes en même temps (barrière).
En cas d'erreur réseau, le client rejoue avec la même clé, comme le ferait un revendeur.

Attendu : exactement 100 places vendues, aucun doublon, décompte par canal.
Usage : eval "$(supabase status -o env)" && python3 loadtest/load_test.py
Prérequis : scripts/make_reseller_keys.py exécuté, reseller-api déployée.
"""
import collections
import datetime
import json
import os
import random
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import requests

API = os.environ["API_URL"].rstrip("/")
SERVICE = os.environ["SERVICE_ROLE_KEY"]
ANON = os.environ["ANON_KEY"]
RESELLER_URL = os.environ.get("RESELLER_URL", "http://127.0.0.1:8080/function/reseller-api").rstrip("/")
KEYS = json.load(open(".secrets/reseller_keys.json"))

CAPACITY, UNIQUE_PER_CHANNEL, REPLAYS_PER_CHANNEL = 100, 80, 20
CHANNELS = ["association", "reseller_a", "reseller_b"]
PASSWORD = "motdepasse123"
SVC = {"apikey": SERVICE, "Authorization": f"Bearer {SERVICE}"}
RUN = datetime.datetime.now().strftime("%Y%m%d%H%M%S")


def setup_event():
    r = requests.get(f"{API}/rest/v1/profiles", headers=SVC, params={"role": "eq.organizer", "limit": "1"}, timeout=10)
    r.raise_for_status()
    if not r.json():
        sys.exit("Aucun organisateur : créez organizer@test.fr (cf. README)")
    start = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=7)).isoformat()
    r = requests.post(f"{API}/rest/v1/events", timeout=10,
                      headers={**SVC, "Content-Type": "application/json", "Prefer": "return=representation"},
                      json={"organizer_id": r.json()[0]["id"], "title": f"Charge {RUN}",
                            "starts_at": start, "location": "Alès", "capacity": CAPACITY})
    r.raise_for_status()
    return r.json()[0]["id"]


def setup_user(i):
    email = f"load{i}@test.fr"
    requests.post(f"{API}/auth/v1/admin/users", headers={**SVC, "Content-Type": "application/json"}, timeout=10,
                  json={"email": email, "password": PASSWORD, "email_confirm": True,
                        "user_metadata": {"role": "participant"}})   # 422 si déjà créé : sans importance
    r = requests.post(f"{API}/auth/v1/token?grant_type=password", timeout=10,
                      headers={"apikey": ANON, "Content-Type": "application/json"},
                      json={"email": email, "password": PASSWORD})
    r.raise_for_status()
    return r.json()["access_token"]


def send(task, barrier, event_id):
    barrier.wait()
    t0, retries = time.time(), 0
    for attempt in range(6):
        try:
            if task["channel"] == "association":
                r = requests.post(f"{API}/rest/v1/rpc/book_seat", timeout=60,
                                  headers={"apikey": ANON, "Authorization": f"Bearer {task['token']}"},
                                  json={"p_event": event_id, "p_idempotency_key": task["idem"]})
                if r.status_code == 200:
                    row = r.json()[0]
                    out = (row["out_status"], row["out_replayed"], row["out_reservation_id"])
                else:
                    out = ("error", False, None)
            else:
                r = requests.post(f"{RESELLER_URL}/reserve", timeout=60, headers={"X-Api-Key": KEYS[task["channel"]]},
                                  json={"event_id": event_id, "idempotency_key": task["idem"],
                                        "customer_ref": task["buyer"]})
                if r.status_code >= 500:
                    raise requests.RequestException(f"HTTP {r.status_code}")
                b = r.json()
                out = (b.get("status", "error"), b.get("replayed", False), b.get("reservation_id"))
            return {**task, "status": out[0], "replayed": out[1], "rid": out[2],
                    "retries": retries, "latency": time.time() - t0}
        except (requests.RequestException, ValueError):
            retries += 1                      # réponse perdue : on rejoue avec la MÊME clé
            time.sleep(0.2 * (attempt + 1) + random.random() * 0.2)
    return {**task, "status": "error", "replayed": False, "rid": None, "retries": retries,
            "latency": time.time() - t0}


def main():
    print(f"Préparation : événement de {CAPACITY} places, {UNIQUE_PER_CHANNEL} comptes participants...")
    event_id = setup_event()
    with ThreadPoolExecutor(16) as pool:
        tokens = list(pool.map(setup_user, range(UNIQUE_PER_CHANNEL)))

    tasks = []
    for ch in CHANNELS:
        base = [{"channel": ch, "idem": f"{RUN}-{ch}-{i}", "buyer": f"cust-{ch}-{i}",
                 "token": tokens[i] if ch == "association" else None} for i in range(UNIQUE_PER_CHANNEL)]
        tasks += base + [dict(t, replay=True) for t in base[:REPLAYS_PER_CHANNEL]]
    random.shuffle(tasks)
    total = len(tasks)

    print(f"Envoi simultané de {total} demandes...")
    barrier = threading.Barrier(total)
    t0 = time.time()
    with ThreadPoolExecutor(total) as pool:
        results = list(pool.map(lambda t: send(t, barrier, event_id), tasks))
    duration = time.time() - t0

    # ---- Vérification côté base (source de vérité) ----
    rows = requests.get(f"{API}/rest/v1/reservations", headers=SVC, timeout=30,
                        params={"event_id": f"eq.{event_id}", "status": "in.(pending,confirmed)",
                                "select": "channel,idempotency_key,user_id,customer_ref", "limit": "1000"}).json()
    seats = requests.get(f"{API}/rest/v1/events", headers=SVC, timeout=10,
                         params={"id": f"eq.{event_id}", "select": "seats_taken"}).json()[0]["seats_taken"]
    by_channel = collections.Counter(r["channel"] for r in rows)
    dup_keys = [k for k, n in collections.Counter((r["channel"], r["idempotency_key"]) for r in rows).items() if n > 1]
    dup_buyers = [k for k, n in collections.Counter((r["user_id"] or (r["channel"], r["customer_ref"])) for r in rows).items() if n > 1]
    client_ids = {r["rid"] for r in results if r["status"] == "pending" and r["rid"]}
    outcomes = collections.Counter((r["channel"], r["status"], "rejeu" if r["replayed"] else "nouveau") for r in results)
    lat = sorted(r["latency"] for r in results)

    checks = {
        f"exactement {CAPACITY} places vendues en base": len(rows) == CAPACITY,
        "compteur seats_taken cohérent": seats == CAPACITY,
        "aucune clé d'idempotence en double": not dup_keys,
        "aucun acheteur avec 2 places": not dup_buyers,
        "réservations connues des clients == base": len(client_ids) == CAPACITY,
        "aucune erreur finale côté client": not any(r["status"] == "error" for r in results),
    }

    lines = [f"# Résultat du test de charge ({RUN})", "",
             f"- Demandes : {total} simultanées ({UNIQUE_PER_CHANNEL} distinctes + {REPLAYS_PER_CHANNEL} rejeux par canal)",
             f"- Événement : {event_id}, capacité {CAPACITY}",
             f"- Durée : {duration:.1f} s ({total / duration:.0f} demandes/s), latence p50 {lat[total // 2]:.2f} s, p95 {lat[int(total * .95)]:.2f} s",
             f"- Demandes rejouées après erreur réseau : {sum(r['retries'] for r in results)}", "",
             "## Places vendues par canal (base de données)", ""]
    lines += [f"- {c} : {by_channel.get(c, 0)}" for c in CHANNELS]
    lines += [f"- **Total : {len(rows)}** (seats_taken = {seats})", "", "## Réponses reçues par les clients", ""]
    lines += [f"- {c} / {s} / {k} : {n}" for (c, s, k), n in sorted(outcomes.items())]
    lines += ["", "## Contrôles", ""] + [f"- [{'x' if ok else ' '}] {name}" for name, ok in checks.items()]
    report = "\n".join(lines)
    print("\n" + report)

    os.makedirs("loadtest/results", exist_ok=True)
    open(f"loadtest/results/{RUN}.md", "w").write(report + "\n")
    sys.exit(0 if all(checks.values()) else 1)


if __name__ == "__main__":
    main()
