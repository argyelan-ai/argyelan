#!/bin/bash
# Runs INSIDE the built agent image, as the agent and without a network:
#   docker run --rm --network none --user agent -v "$PWD/docker/omp-bridge/tests/image_smoke.sh:/smoke.sh:ro" --entrypoint bash mc-omp-agent:latest /smoke.sh
# --dump-dom prints nothing in this image, not even for a page that works, so
# the page itself reports back: its script asks the server for /drawn-42.
set -euo pipefail
test "$(id -un)" = agent
omp --version
node --version
chromium --version
cd "$(mktemp -d)"
printf '<script>fetch("/drawn-" + (6 * 7))</script>' > index.html
python3 -u -m http.server 8931 --bind 127.0.0.1 > seen 2>&1 &
timeout 20 chromium --headless=new --no-sandbox --disable-gpu --disable-dev-shm-usage \
  http://127.0.0.1:8931/ > chromium.log 2>&1 &
for _ in $(seq 80); do
  if grep -q "GET /drawn-42" seen; then echo "Chromium ran a page"; exit 0; fi
  sleep 0.25
done
tail -20 chromium.log
echo "Chromium ran no page" >&2
exit 1
