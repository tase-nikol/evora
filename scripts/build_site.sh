#!/usr/bin/env bash
# Build the landing page + docs into ./_site (same layout as the GitHub Pages deploy).
# Usage: scripts/build_site.sh [serve]
set -euo pipefail
cd "$(dirname "$0")/.."
rm -rf _site
NO_MKDOCS_2_WARNING=1 python -m mkdocs build -q
cp -r site/. _site/
python scripts/build_playground_bundle.py _site
echo "Built ./_site"
if [ "${1:-}" = "serve" ]; then
  echo "Open http://localhost:8000/"
  python -m http.server 8000 --directory _site
fi
