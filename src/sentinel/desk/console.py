"""The desk console: one local page, read-only apart from the kill switch.

It listens on the loopback interface only, and can only make the desk more cautious.
Loosening needs the command line. Requests must name this host and port (which defeats DNS
rebinding); the halt request must also come from this page and carry its random token.
"""

from __future__ import annotations

import hmac
import json
import secrets
from collections.abc import Iterable, Mapping, Sequence
from html import escape
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Final, Protocol
from urllib.parse import parse_qs

__all__ = ["HOST", "ConsoleDesk", "make_server", "render"]

HOST: Final = "127.0.0.1"
_MAX_BODY: Final = 2048
_STYLE: Final = """
:root{color-scheme:light dark;--line:#8884;--bad:#b3261e;--good:#1b6e3c;--warn:#8a5a00}
@media(prefers-color-scheme:dark){:root{--bad:#ff8a80;--good:#7ddba0;--warn:#ffcc80}}
body{font:16px/1.5 system-ui,sans-serif;max-width:60rem;margin:0 auto;padding:1.5rem}
h1{font-size:1.3rem;margin:0}h2{font-size:1rem;margin:2rem 0 .5rem}
header{display:flex;gap:1rem;flex-wrap:wrap;align-items:center;justify-content:space-between}
.state{font-size:2rem;font-weight:700;margin:1rem 0 0}
.HALTED,.BLOCK,.FAILED,.bad{color:var(--bad)}.ACTIVE,.OK,.good{color:var(--good)}
.NO_NEW_TRADES,.FLATTEN,.CAUTION{color:var(--warn)}
.scroll{overflow-x:auto}table{border-collapse:collapse;width:100%}
th,td{text-align:left;padding:.4rem .75rem .4rem 0;border-bottom:1px solid var(--line);
vertical-align:top}td{font-variant-numeric:tabular-nums}
pre{white-space:pre-wrap;font:inherit;margin:0}
button{font:inherit;font-weight:600;padding:.5rem 1rem;border:0;border-radius:6px;
background:#b3261e;color:#fff;cursor:pointer}
"""


class ConsoleDesk(Protocol):
    def status(self) -> dict[str, Any]: ...

    def halt(self, *, identity: str, reason: str) -> bool: ...


def _e(value: object) -> str:
    return escape(str(value), quote=True)


def _table(head: Sequence[str], rows: Iterable[Sequence[object]], empty: str) -> str:
    body = "".join("<tr>" + "".join(f"<td>{_e(c)}</td>" for c in row) + "</tr>" for row in rows)
    if not body:
        return f"<p>{_e(empty)}</p>"
    heading = "".join(f"<th>{_e(h)}</th>" for h in head)
    return f'<div class="scroll"><table><tr>{heading}</tr>{body}</table></div>'


def _agents(reports: Sequence[Mapping[str, Any]]) -> str:
    rows = "".join(
        f'<tr><td>{_e(r["agent"])}</td><td class="{_e(r["status"])}">{_e(r["status"])}</td>'
        f"<td>{_e(r['summary'])}</td></tr>"
        for r in reports
    )
    if not rows:
        return "<p>No cycle has run yet.</p>"
    head = "<tr><th>Agent</th><th>Status</th><th>Report</th></tr>"
    return f'<div class="scroll"><table>{head}{rows}</table></div>'


def render(s: Mapping[str, Any], *, token: str, nonce: str) -> str:
    problems = "".join(f"<li>{_e(p)}</li>" for p in s["problems"])
    health = (
        f'<p class="bad">Needs attention:</p><ul>{problems}</ul>'
        if problems
        else '<p class="good">No problems found.</p>'
    )
    verdicts = "".join(f"<li><pre>{_e(v['explanation'])}</pre></li>" for v in s["verdicts"])
    halt = (
        ""
        if s["trading_state"] == "HALTED"
        else f'<form method="post" action="/halt"><input type="hidden" name="token" '
        f'value="{_e(token)}"><button>Halt trading now</button></form>'
    )
    positions = [
        [p[k] for k in ("symbol", "side", "units", "entry", "stop", "target", "since")]
        for p in s["positions"]
    ]
    trades = [
        [t[k] for k in ("day", "symbol", "side", "reason", "pnl_usd", "r")]
        for t in s["recent_trades"]
    ]
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width"><meta http-equiv="refresh" content="60">
<title>Sentinel FX desk</title><style nonce="{_e(nonce)}">{_STYLE}</style></head><body>
<header><h1>Sentinel FX desk</h1>{halt}</header>
<p class="state {_e(s["trading_state"])}">{_e(s["trading_state"])}</p>
<p>{_e(s["state_reason"])}<br>Simulated money only. Live trading: {_e(s["live_trading"])}.</p>
<h2>Health</h2>{health}
<h2>Paper account</h2>
{
        _table(
            ("Equity (USD)", "Balance (USD)", "Closed trades", "Last cycle", "Newest price"),
            [
                [
                    s["equity"],
                    s["balance"],
                    s["closed_trades"],
                    s["last_cycle"] or "none",
                    s["last_fix"] or "none",
                ]
            ],
            "",
        )
    }
<h2>Open positions</h2>
{_table(("Pair", "Side", "Units", "Entry", "Stop", "Target", "Since"), positions, "No positions.")}
<h2>Latest verdicts</h2>{f"<ul>{verdicts}</ul>" if verdicts else "<p>No setups were found.</p>"}
<h2>Agents</h2>{_agents(s["agents"])}
<h2>Recent trades</h2>
{_table(("Closed", "Pair", "Side", "Reason", "USD", "R"), trades, "No closed trades.")}
<p>Prices: {_e(", ".join(f"{k} {v}" for k, v in s["prices"].items()) or "none")}.
Source: ECB statistics.</p>
</body></html>"""


def make_server(desk: ConsoleDesk, port: int) -> ThreadingHTTPServer:
    token = secrets.token_urlsafe(32)

    class Handler(BaseHTTPRequestHandler):
        server_version = "sentinel"
        sys_version = ""
        timeout = 10

        def _trusted_host(self) -> bool:
            return self.headers.get("Host", "") in {f"{HOST}:{port}", f"localhost:{port}"}

        def _send(self, status: HTTPStatus, body: str, kind: str, nonce: str = "") -> None:
            data = body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", f"{kind}; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "same-origin")
            style = f"'nonce-{nonce}'" if nonce else "'none'"
            self.send_header(
                "Content-Security-Policy",
                f"default-src 'none'; style-src {style}; form-action 'self'; "
                "frame-ancestors 'none'; base-uri 'none'",
            )
            self.end_headers()
            self.wfile.write(data)

        def _refuse(self, status: HTTPStatus) -> None:
            self._send(status, status.phrase, "text/plain")

        def do_GET(self) -> None:
            if not self._trusted_host():
                return self._refuse(HTTPStatus.FORBIDDEN)
            if self.path not in {"/", "/api/status", "/health"}:
                return self._refuse(HTTPStatus.NOT_FOUND)
            try:
                status = desk.status()
            except Exception as exc:  # noqa: BLE001 - shown to the operator, who must see it
                message = f"The desk cannot be read: {exc}. No trade is possible."
                return self._send(HTTPStatus.SERVICE_UNAVAILABLE, message, "text/plain")
            if self.path == "/":
                nonce = secrets.token_urlsafe(16)
                page = render(status, token=token, nonce=nonce)
                return self._send(HTTPStatus.OK, page, "text/html", nonce)
            if self.path == "/health":
                code = HTTPStatus.OK if status["healthy"] else HTTPStatus.SERVICE_UNAVAILABLE
                body = json.dumps({"healthy": status["healthy"], "problems": status["problems"]})
                return self._send(code, body, "application/json")
            return self._send(HTTPStatus.OK, json.dumps(status, default=str), "application/json")

        def do_POST(self) -> None:
            origins = {f"http://{HOST}:{port}", f"http://localhost:{port}"}
            if not self._trusted_host() or self.headers.get("Origin") not in origins:
                return self._refuse(HTTPStatus.FORBIDDEN)
            if self.path != "/halt":
                return self._refuse(HTTPStatus.NOT_FOUND)
            length = self.headers.get("Content-Length", "")
            if not length.isascii() or not length.isdigit() or int(length) > _MAX_BODY:
                return self._refuse(HTTPStatus.BAD_REQUEST)
            form = parse_qs(self.rfile.read(int(length)).decode("utf-8", "replace"))
            given = form.get("token", [""])[0]
            if not hmac.compare_digest(given.encode(), token.encode()):
                return self._refuse(HTTPStatus.FORBIDDEN)
            desk.halt(identity="console", reason="halted from the console")
            self.send_response(HTTPStatus.SEE_OTHER)
            self.send_header("Location", "/")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return None

        def log_message(self, format: str, *args: Any) -> None:
            """Quiet: the audit chain is the record."""

    server = ThreadingHTTPServer((HOST, port), Handler)
    port = server.server_port  # the real one, when asked for port 0
    return server
