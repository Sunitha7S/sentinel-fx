"""``sentinel desk ...``: the operator's commands."""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Final

import httpx

from sentinel.desk.console import HOST, make_server
from sentinel.desk.service import DeskError, DeskService, Perception, utc_now
from sentinel.domain.system import TradingState
from sentinel.domain.types import DomainError

__all__ = ["add_parser", "run", "tick"]

DEFAULT_DIR: Final = Path("var") / "desk"
_HOUR: Final = 60 * 60
_NEXT: Final = {
    "HALTED": TradingState.NO_NEW_TRADES,
    "NO_NEW_TRADES": TradingState.ACTIVE,
}


def add_parser(sub: Any) -> None:
    desk = sub.add_parser("desk", help="run the local paper-trading desk")
    desk.add_argument(
        "--dir",
        type=Path,
        default=Path(os.environ.get("SENTINEL_DESK_DIR") or DEFAULT_DIR),
        help="where the desk keeps its data (default: var/desk, or SENTINEL_DESK_DIR)",
    )
    actions = desk.add_subparsers(dest="action", required=True)
    for name, text in (
        ("open", "create the desk; it starts HALTED"),
        ("research", "judge the strategies on history and record the result"),
        ("cycle", "download prices and process any new fix"),
        ("health", "exit 0 if healthy, 1 if not"),
        ("lessons", "what happened to every candidate, taken or not"),
        ("recover", "set aside a last audit record cut short by a crash"),
    ):
        actions.add_parser(name, help=text)
    refresh = actions.add_parser("refresh", help="download official prices")
    refresh.add_argument("--accept-revision", action="store_true")
    status = actions.add_parser("status", help="show the desk")
    status.add_argument("--json", action="store_true")
    for name, text in (
        ("halt", "kill switch: no new trades from this moment"),
        ("resume", "loosen by one step: HALTED, NO_NEW_TRADES, ACTIVE"),
    ):
        change = actions.add_parser(name, help=text)
        change.add_argument("--identity", required=True, help="who is deciding")
        change.add_argument("--reason", required=True, help="why; kept on the record")
    backup = actions.add_parser("backup", help="copy the whole desk")
    backup.add_argument("target", type=Path)
    for name, text in (
        ("console", "serve the local web page"),
        ("run", "serve the page and process each new fix"),
    ):
        serve = actions.add_parser(name, help=text)
        serve.add_argument("--port", type=int, default=8321)


def _show(status: dict[str, Any]) -> None:
    print(f"{status['trading_state']}: {status['state_reason']}")
    print(f"equity {status['equity']} USD (simulated), {len(status['positions'])} open")
    print(f"prices to {status['last_fix']}, last cycle {status['last_cycle']}")
    for problem in status["problems"]:
        print(f"! {problem}")
    for agent in status["agents"]:
        print(f"  {agent['agent']:<16} {agent['status']:<8} {agent['summary']}")
    for verdict in status["verdicts"]:
        print(f"\n{verdict['explanation']}")


def tick(service: DeskService) -> str:
    """One unattended step: fetch prices if today's are missing, then process new fixes."""
    status = service.status()
    if status["last_fix"] != utc_now().date().isoformat():
        service.refresh()
    verdicts = service.cycle()
    problems = service.status()["problems"]
    return f"{len(verdicts)} verdict(s)" + (
        f"; problems: {'; '.join(problems)}" if problems else ""
    )


def _serve(service: DeskService, port: int, *, work: bool) -> int:
    server = make_server(service, port)
    print(f"desk console: http://{HOST}:{server.server_address[1]}/  (Ctrl+C stops it)")
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        while True:
            if work:
                try:
                    result = tick(service)
                except Exception as exc:  # noqa: BLE001 - one bad hour must not end the watch
                    result = f"FAILED, no trade possible: {type(exc).__name__}: {exc}"
                print(f"{utc_now():%Y-%m-%d %H:%M}Z {result}", flush=True)
            time.sleep(_HOUR)
    except KeyboardInterrupt:
        server.shutdown()
        server.server_close()
        return 0


def _cycle(service: DeskService) -> int:
    service.refresh()
    for verdict in service.cycle():
        print(verdict.explanation, end="\n\n")
    _show(service.status())
    return 0


def _research(service: DeskService) -> int:
    result = service.research()
    for family, f in result["families"].items():
        print(f"{family}: {'meets' if f['passed'] else 'FAILS'} the bar with {f['chosen']}")
        for c in f["criteria"]:
            print(f"  {'pass' if c['passed'] else 'FAIL'}  {c['name']}: {c['observed']}")
    print("exploratory evidence: it can reject a strategy but not approve one (ADR 0018)")
    return 0


def _resume(service: DeskService, args: argparse.Namespace) -> int:
    target = _NEXT.get(service.status()["trading_state"])
    if target is None:
        raise DeskError("there is nothing to loosen")
    service.change_state(target, identity=args.identity, reason=args.reason)
    print(f"now {target}")
    return 0


def _halt(service: DeskService, args: argparse.Namespace) -> int:
    recorded = service.halt(identity=args.identity, reason=args.reason)
    print("HALTED" if recorded else "HALTED; the record follows when the current cycle ends")
    return 0


def _health(service: DeskService) -> int:
    status = service.status()
    print("healthy" if status["healthy"] else "\n".join(status["problems"]))
    return 0 if status["healthy"] else 1


def _say(text: object) -> int:
    print(text)
    return 0


def _status(service: DeskService, args: argparse.Namespace) -> int:
    status = service.status()
    if args.json:
        print(json.dumps(status, indent=1, default=str))
    else:
        _show(status)
    return 0


def _open(service: DeskService) -> int:
    service.open()
    return _say(f"desk opened in {service.directory}; it is HALTED")


def run(args: argparse.Namespace) -> int:
    perception = Perception.live(os.environ.get("SENTINEL_LLM_MODEL"))
    service = DeskService(args.dir, perception=perception)
    actions: dict[str, Callable[[], int]] = {
        "open": lambda: _open(service),
        "refresh": lambda: _say(
            f"prices to {service.refresh(accept_revision=args.accept_revision).last.day}"
        ),
        "research": lambda: _research(service),
        "cycle": lambda: _cycle(service),
        "status": lambda: _status(service, args),
        "health": lambda: _health(service),
        "lessons": lambda: _say(json.dumps(service.lessons(), indent=1)),
        "recover": lambda: _say(service.recover()),
        "halt": lambda: _halt(service, args),
        "resume": lambda: _resume(service, args),
        "backup": lambda: _say(f"copied to {service.backup(args.target)}"),
        "console": lambda: _serve(service, args.port, work=False),
        "run": lambda: _serve(service, args.port, work=True),
    }
    try:
        return actions[args.action]()
    except (DeskError, DomainError, httpx.HTTPError, OSError) as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 2
