#!/usr/bin/env bash
# Launch the ManageGPU dashboard and open it in the browser. Ctrl-C stops it.
set -u
DIR="$(dirname "$(readlink -f "$0")")"
URL="http://127.0.0.1:8765"

cd "$DIR"
python3 app.py &
SRV=$!
trap 'kill "$SRV" 2>/dev/null' EXIT INT TERM

# Wait until OUR server answers. If app.py dies (say, port 8765 is already in
# use), stop here rather than open a browser on whatever else holds the port.
up=0
for _ in $(seq 1 25); do
  if ! kill -0 "$SRV" 2>/dev/null; then
    echo "The dashboard didn't start (is something else already using port 8765?)." >&2
    exit 1
  fi
  if curl -s -m 1 -o /dev/null "$URL/api/history" 2>/dev/null; then up=1; break; fi
  sleep 0.2
done
[ "$up" -eq 1 ] || { echo "The dashboard isn't answering at $URL." >&2; exit 1; }
sleep 0.3  # an answer from another server while ours was failing to bind? check again
kill -0 "$SRV" 2>/dev/null || { echo "The dashboard didn't start (port 8765 in use?)." >&2; exit 1; }

if command -v xdg-open >/dev/null 2>&1; then xdg-open "$URL" >/dev/null 2>&1 || true; fi
echo "ManageGPU running at $URL  (Ctrl-C to stop)"
wait "$SRV"
