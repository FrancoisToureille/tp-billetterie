#!/usr/bin/env bash
# Génère frontend/config.js depuis `supabase status` (fichier ignoré par Git).
# Seule la clé "anon" (publique par conception, limitée par la RLS) est utilisée.
# La clé service_role ne doit JAMAIS apparaître dans le front.
set -euo pipefail
eval "$(supabase status -o env)"
cat > frontend/config.js <<JS
window.APP_CONFIG = { SUPABASE_URL: "$API_URL", SUPABASE_ANON_KEY: "$ANON_KEY" };
JS
echo "frontend/config.js généré"
