#!/usr/bin/env python3
"""Génère les clés API des revendeurs.

- La clé en clair est écrite dans .secrets/reseller_keys.json (ignoré par Git, chmod 600),
  à transmettre au revendeur par un canal sûr.
- Seul le hash SHA-256 est enregistré en base. Relancer le script fait une rotation des clés.

Usage : eval "$(supabase status -o env)" && python3 scripts/make_reseller_keys.py
"""
import hashlib
import json
import os
import secrets
import stat

import requests

API = os.environ["API_URL"].rstrip("/")
SERVICE = os.environ["SERVICE_ROLE_KEY"]
CHANNELS = ["reseller_a", "reseller_b"]

keys = {c: secrets.token_urlsafe(32) for c in CHANNELS}
rows = [{"channel": c, "key_hash": hashlib.sha256(k.encode()).hexdigest()} for c, k in keys.items()]

r = requests.post(f"{API}/rest/v1/reseller_keys?on_conflict=channel", timeout=10, json=rows,
                  headers={"apikey": SERVICE, "Authorization": f"Bearer {SERVICE}",
                           "Content-Type": "application/json", "Prefer": "resolution=merge-duplicates"})
r.raise_for_status()

os.makedirs(".secrets", exist_ok=True)
path = ".secrets/reseller_keys.json"
with open(path, "w") as f:
    json.dump(keys, f, indent=2)
os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
print(f"OK : hash enregistrés en base, clés en clair dans {path} (non versionné)")
