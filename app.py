#!/usr/bin/env python3
"""ManageGPU web app — a localhost-only control and status panel for DGX Spark (GB10).

Serves a single page plus a small JSON API over Python's stdlib http.server (no
dependencies). Because mutating actions run root commands via sudo, the server
binds to 127.0.0.1 ONLY and never to a routable interface.

Binding to localhost isn't enough on its own: any web page you visit can send
requests to 127.0.0.1, and a DNS-rebinding page can even read the replies. So:
  * every request must carry Host 127.0.0.1:8765 or localhost:8765;
  * an action (POST) must be JSON, must come from this page's own origin if the
    browser says where it came from, and must carry a random token that is
    generated at each launch and only ever written into the page this server
    serves. Other pages can't read it, so they can't forge an action.
  * the page can't be framed (X-Frame-Options / CSP frame-ancestors);
  * the connecting socket must belong to the same Unix user as this server.
    Without that, any other account on the box could fetch the page, read the
    token out of it and run actions, which execute with this user's sudo.
    The kernel's socket table (/proc/net/tcp) records each socket's owner.
    A process of the same user could already run those commands itself, so
    this is the boundary that matters.
Each action is logged to stderr, and actions run one at a time.

Actions are a fixed whitelist mapped to functions in manage_gpu / fieldiag.
Every user-supplied value is validated there:
  * cap MHz (int, 400-3003); CPU cap MHz (int, within the cores' range);
  * guard trip °C / GPU MHz / CPU MHz;
  * logger mode;
  * log folder (plain absolute path);
  * mask unit (one of three);
  * field-diagnostic run name.
Nothing here can start the field diagnostic itself. The emergency power-off
runs only when the page sends it with the typed confirmation; nothing calls
it automatically.

While running, a background thread samples the hottest thermal zone and GPU
power/clock every 2 s and keeps the last 30 minutes for the status chart.

    python3 app.py        # then open http://127.0.0.1:8765
"""

from __future__ import annotations

import hmac
import json
import os
import secrets
import sys
import threading
import time
from collections import deque
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import fieldiag as fd
import manage_gpu as mg

HOST, PORT = "127.0.0.1", 8765
HERE = Path(__file__).resolve().parent
INDEX = HERE / "index.html"

TOKEN = secrets.token_urlsafe(32)  # per launch; see the module docstring
TOKEN_PLACEHOLDER = b"__MANAGEGPU_TOKEN__"
ALLOWED_HOSTS = {f"127.0.0.1:{PORT}", f"localhost:{PORT}"}
ALLOWED_ORIGINS = {f"http://{h}" for h in ALLOWED_HOSTS}
MAX_BODY = 64 * 1024
ACTION_LOCK = threading.Lock()  # two tabs mustn't interleave records like diag-prep.json

SAMPLE_S = 2.0
HISTORY = deque(maxlen=int(30 * 60 / SAMPLE_S))  # [epoch_s, zone_c, power_w, clock_mhz, [fan_rpm...]]


def _sampler() -> None:
    while True:
        try:
            g = mg._query_gpu()
            HISTORY.append([round(time.time(), 1), mg._hottest_zone_c(),
                            g.get("power_w"), g.get("clock_sm_mhz"), mg.fan_speeds()])
        except Exception:  # never let the sampler die
            pass
        time.sleep(SAMPLE_S)


# Whitelist: action name -> callable(payload).
ACTIONS = {
    "cap": lambda p: mg.set_clock_cap(int(p["mhz"])),
    "uncap": lambda p: mg.remove_clock_cap(),
    "cpucap": lambda p: mg.set_cpu_cap(int(p["mhz"])),
    "cpuuncap": lambda p: mg.remove_cpu_cap(),
    "mask": lambda p: mg.set_mask(str(p["unit"]), True),
    "unmask": lambda p: mg.set_mask(str(p["unit"]), False),
    "block_all": lambda p: mg.block_all(),
    "allow_all": lambda p: mg.allow_all(),
    "guard_on": lambda p: mg.set_guard_enabled(True),
    "guard_off": lambda p: mg.set_guard_enabled(False),
    "guard_config": lambda p: mg.set_guard_config(p["threshold_c"], p["mhz"],
                                                  p.get("cpu_mhz", mg.DEFAULT_CPU_MHZ)),
    "logger_start": lambda p: mg.logger_start(str(p["mode"]) if p.get("mode") else None),
    "logger_stop": lambda p: mg.logger_stop(),
    "logger_boot_on": lambda p: mg.logger_boot(True),
    "logger_boot_off": lambda p: mg.logger_boot(False),
    "unattended_start": lambda p: mg.unattended_start(),
    "unattended_end": lambda p: mg.unattended_end(),
    "set_log_dir": lambda p: mg.save_settings(log_dir_value=str(p["log_dir"])),
    # field diagnostic: prepare and review only, never run
    "preflight": lambda p: fd.preflight(),
    "diag_prep": lambda p: fd.prep(),
    "diag_undo": lambda p: fd.undo(),
    "diag_bundle": lambda p: fd.bundle(str(p["run"])),
    # by hand only, never automatic; needs the typed confirmation
    "emergency_poweroff": lambda p: mg.emergency_poweroff(p.get("confirm")),
}
# Actions that must not wait behind another one: if an earlier action is stuck
# (say, nvidia-smi hung in the driver), the emergency power-off still runs.
UNLOCKED_ACTIONS = {"emergency_poweroff"}


def _log(msg: str) -> None:
    print(f"{datetime.now():%Y-%m-%d %H:%M:%S} {msg}", file=sys.stderr, flush=True)


def _peer_uid(client: tuple, server_port: int) -> int | None:
    """Owner uid of the loopback socket connecting from `client`, or None.

    Looks for the client side of the connection in /proc/net/tcp (local
    address = client, remote = this server) and reads its uid column.
    """
    ip, port = client[0], client[1]
    try:
        want_local = "%s:%04X" % ("".join(f"{int(b):02X}" for b in reversed(ip.split("."))), port)
        want_rem = "0100007F:%04X" % server_port
        with open("/proc/net/tcp") as f:
            next(f)
            for line in f:
                cols = line.split()
                if len(cols) > 7 and cols[1] == want_local and cols[2] == want_rem:
                    return int(cols[7])
    except (OSError, ValueError, StopIteration):
        pass
    return None


class Handler(BaseHTTPRequestHandler):
    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", "frame-ancestors 'none'")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code: int = 200) -> None:
        self._send(code, json.dumps(obj).encode(), "application/json")

    def _host_ok(self) -> bool:
        """Refuse rebound names, and connections from other local users."""
        if self.headers.get("Host", "") not in ALLOWED_HOSTS:
            self._send(403, b"forbidden: unexpected Host header", "text/plain")
            return False
        uid = _peer_uid(self.client_address, self.server.server_address[1])
        if uid != os.getuid():
            _log(f"REFUSED request from {self.client_address[0]}:{self.client_address[1]}: "
                 f"socket owned by uid {uid}, not {os.getuid()}")
            self._send(403, b"forbidden: this dashboard serves only its own user", "text/plain")
            return False
        return True

    def _action_refusal(self) -> str | None:
        """Why this POST isn't from the dashboard page, or None if it is."""
        origin = self.headers.get("Origin")
        if origin is not None and origin not in ALLOWED_ORIGINS:
            return f"cross-origin request from {origin}"
        if self.headers.get("Content-Type", "").split(";")[0].strip() != "application/json":
            return "actions must be sent as application/json"
        if not hmac.compare_digest(self.headers.get("X-ManageGPU-Token", ""), TOKEN):
            return "missing or wrong dashboard token (reload the page)"
        return None

    def do_GET(self):  # noqa: N802
        if not self._host_ok():
            return
        if self.path in ("/", "/index.html"):
            page = INDEX.read_bytes().replace(TOKEN_PLACEHOLDER, TOKEN.encode())
            self._send(200, page, "text/html; charset=utf-8")
        elif self.path == "/api/status":
            self._json(mg.read_status())
        elif self.path == "/api/history":
            self._json({"interval_s": SAMPLE_S, "points": list(HISTORY)})
        elif self.path == "/api/fieldiag":
            self._json(fd.overview())
        else:
            self._send(404, b"not found", "text/plain")

    def do_POST(self):  # noqa: N802
        if not self._host_ok():
            return
        if self.path != "/api/action":
            self._send(404, b"not found", "text/plain")
            return
        why = self._action_refusal()
        if why:
            _log(f"REFUSED action from {self.client_address[0]}: {why}")
            self._json({"ok": False, "detail": f"refused: {why}"}, 403)
            return
        payload: dict = {}
        try:
            n = int(self.headers.get("Content-Length", 0))
            if not 0 <= n <= MAX_BODY:
                raise ValueError(f"body length must be 0-{MAX_BODY} bytes")
            payload = json.loads(self.rfile.read(n) or b"{}")
            if not isinstance(payload, dict):
                raise ValueError("body must be a JSON object")
            action = payload.get("action")
            fn = ACTIONS.get(action)
            if fn is None:
                self._json({"ok": False, "detail": f"unknown action {action!r}"}, 400)
                return
            if action in UNLOCKED_ACTIONS:
                _log(f"action {action} requested")
                result = fn(payload)
            else:
                with ACTION_LOCK:
                    result = fn(payload)
        except (ValueError, KeyError, TypeError, OverflowError) as e:  # Overflow: {"mhz": Infinity}
            self._json({"ok": False, "detail": f"bad request: {e}"}, 400)
            return
        except OSError as e:
            _log(f"action {payload.get('action')!r} failed: {e}")
            self._json({"ok": False, "detail": f"failed: {e}"}, 500)
            return
        _log(f"action {action} -> {'ok' if result.get('ok') else 'FAILED'}: {result.get('detail')}")
        # Always hand back fresh status so the UI reflects reality after the action.
        self._json({"result": result, "status": mg.read_status()})

    def log_message(self, *args):  # keep the console quiet: actions are logged above
        pass


def main() -> None:
    threading.Thread(target=_sampler, daemon=True).start()
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"ManageGPU dashboard → http://{HOST}:{PORT}  (Ctrl-C to stop)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped")
        srv.shutdown()


if __name__ == "__main__":
    main()
