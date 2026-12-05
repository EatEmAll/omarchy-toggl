"""Command line interface used by the QML service, keybindings, the menu and humans.

Every command prints exactly one JSON line (``--text`` prints a human line
instead) so the QML Backend can parse results uniformly:

    {"ok": true, "queued": false, "result": ..., "state": {...}}
    {"ok": false, "error": {"kind": ..., "message": ...}}
"""

from __future__ import annotations

import argparse
import getpass
import json
import sys
import time
from typing import Any

from . import __version__
from .api import Api, ApiError
from .parse import ParseError
from .stats import hms
from .store import Store, clear_account
from .sync import Engine, UsageError
from .timeutil import parse_when, parse_iso, now_utc, to_api
from .token import MAX_TOKEN, TokenError, clear_token, get_token, set_token, token_file

EXIT = {"usage": 2, "auth": 3, "quota": 4, "net": 5, "rate": 4}
# The shell reads this output whole; state.json is kept under 4 MB, so a
# result line never legitimately comes near this.
MAX_OUTPUT = 12 * 1024 * 1024
# `toggl.py --argv-stdin` reads its arguments from stdin instead: the shell
# sends them there because a command line is readable by every local account
# through /proc/<pid>/cmdline, and descriptions and tag names are private.
ARGV_STDIN = "--argv-stdin"
MAX_STDIN_ARGV = 256 * 1024


def _emit(payload: dict[str, Any], text: str | None, as_text: bool) -> None:
    if as_text:
        print(text if text is not None else json.dumps(payload))
    else:
        line = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
        if len(line.encode("utf-8", "surrogatepass")) > MAX_OUTPUT:
            line = json.dumps({"ok": False, "error": {"kind": "backend", "message": "result too large"}})
        sys.stdout.write(line + "\n")
    sys.stdout.flush()


def _fail(kind: str, message: str, as_text: bool, **extra: Any) -> int:
    _emit({"ok": False, "error": {"kind": kind, "message": message, **extra}}, f"error: {message}", as_text)
    return EXIT.get(kind, 1)


def _summary(state: dict[str, Any]) -> str:
    running = state.get("running")
    stats = state.get("stats") or {}
    today = (stats.get("today") or {}).get("total", 0)
    week = (stats.get("week") or {}).get("total", 0)
    live = 0
    parts = []
    if running:
        start = parse_iso(running.get("start"))
        live = int((now_utc() - start).total_seconds()) if start else 0
        label = running.get("description") or "(no description)"
        if running.get("projectName"):
            label += f" · {running['projectName']}"
        parts.append(f"● {label} {hms(live)}")
    else:
        parts.append("No timer running")
    parts.append(f"Today {hms(today + live)} · Week {hms(week + live)}")
    return "\n".join(parts)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="omarchy-toggl", description="Toggl Track for the Omarchy bar")
    p.add_argument("--text", action="store_true", help="print a human readable line instead of JSON")
    p.add_argument("--version", action="version", version=f"omarchy-toggl {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("sync", help="fetch recent entries (quota aware)")
    s.add_argument("--force", action="store_true")
    s.add_argument("--meta", action="store_true", help="also refresh projects, tags and user info")
    s.add_argument("--history-days", type=int)
    s.add_argument("--workspace")

    s = sub.add_parser("range", help="fetch entries for a date range beyond the cache")
    s.add_argument("--from", dest="first", required=True)
    s.add_argument("--to", dest="last", required=True)
    s.add_argument("--force", action="store_true")

    sub.add_parser("status", help="print cached state (never touches the API)")

    s = sub.add_parser("start", help="start a timer; words accept @project #tag $")
    s.add_argument("--account", type=int, default=None, help=argparse.SUPPRESS)
    s.add_argument("words", nargs="*")
    s.add_argument("--project", help="project id or 'none'")
    s.add_argument("--tag", action="append", default=[])
    s.add_argument("--billable", action="store_true")
    s.add_argument("--at", help="start time (14:02, -15m, ISO)")

    s = sub.add_parser("add", help="add a finished entry")
    s.add_argument("--account", type=int, default=None, help=argparse.SUPPRESS)
    s.add_argument("words", nargs="*")
    s.add_argument("--start", required=True)
    s.add_argument("--stop", required=True)
    s.add_argument("--project", help="project id or 'none'")
    s.add_argument("--tag", action="append", default=[])
    s.add_argument("--billable", action="store_true")

    s = sub.add_parser("stop")
    s.add_argument("--account", type=int, default=None, help=argparse.SUPPRESS)
    s.add_argument("--at")

    s = sub.add_parser("continue")
    s.add_argument("--account", type=int, default=None, help=argparse.SUPPRESS)
    s.add_argument("entry_id", nargs="?")

    s = sub.add_parser("toggle", help="stop if running, else continue the last entry")
    s.add_argument("--account", type=int, default=None, help=argparse.SUPPRESS)

    s = sub.add_parser("duplicate")
    s.add_argument("--account", type=int, default=None, help=argparse.SUPPRESS)
    s.add_argument("entry_id")

    s = sub.add_parser("update")
    s.add_argument("--account", type=int, default=None, help=argparse.SUPPRESS)
    s.add_argument("entry_id")
    s.add_argument("--description")
    s.add_argument("--project", help="project id or 'none'")
    s.add_argument("--tags", help="comma separated tag names ('' clears)")
    b = s.add_mutually_exclusive_group()
    b.add_argument("--billable", dest="billable", action="store_true", default=None)
    b.add_argument("--no-billable", dest="billable", action="store_false")
    s.add_argument("--start")
    s.add_argument("--stop")

    s = sub.add_parser("delete")
    s.add_argument("--account", type=int, default=None, help=argparse.SUPPRESS)
    s.add_argument("entry_ids", nargs="+")

    s = sub.add_parser("dismiss-dropped", help="clear the list of offline changes Toggl refused")
    s.add_argument("--account", type=int, default=None, help=argparse.SUPPRESS)

    s = sub.add_parser("idle-resolve")
    s.add_argument("--account", type=int, default=None, help=argparse.SUPPRESS)
    s.add_argument("--since", required=True)
    s.add_argument("--mode", choices=["keep", "discard", "discard-continue"], required=True)
    s.add_argument("--entry", help="id of the entry the idle prompt was raised for")

    s = sub.add_parser("ui-set", help="store a UI bookkeeping value in ui.json")
    s.add_argument("key")
    s.add_argument("value", help="JSON value (null deletes)")

    s = sub.add_parser("auth")
    s.add_argument("action", choices=["login", "status", "logout"])
    s.add_argument("--stdin", action="store_true", help="read the token from stdin")
    s.add_argument("--discard-pending", action="store_true",
                   help="logout: also discard offline changes that are not synced yet")

    sub.add_parser("doctor")
    return p


def _project_arg(value: str | None) -> tuple[bool, int | None]:
    if value is None:
        return False, None
    if value.strip().lower() in ("none", "", "0"):
        return True, None
    return True, int(value)


def _stdin_argv() -> list[str]:
    """The arguments as one JSON list on the first line of stdin (bounded)."""
    line = sys.stdin.buffer.readline(MAX_STDIN_ARGV + 1)
    if len(line) > MAX_STDIN_ARGV:
        raise ValueError("arguments too long")
    try:
        value = json.loads(line.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise ValueError("arguments on stdin are not a JSON list") from None
    if not isinstance(value, list) or not all(isinstance(a, str) for a in value):
        raise ValueError("arguments on stdin are not a JSON list of strings")
    return value


def main(argv: list[str] | None = None, engine: Engine | None = None) -> int:
    argv = sys.argv[1:] if argv is None else list(argv)
    if argv == [ARGV_STDIN]:
        try:
            argv = _stdin_argv()
        except ValueError as exc:
            return _fail("usage", str(exc), False)
    args = build_parser().parse_args(argv)
    as_text = args.text
    engine = engine or Engine()
    try:
        return _dispatch(args, engine, as_text)
    except UsageError as exc:
        return _fail("usage", str(exc), as_text, candidates=exc.candidates)
    except ParseError as exc:
        return _fail("usage", str(exc), as_text, candidates=exc.candidates)
    except TokenError as exc:
        return _fail("auth", str(exc), as_text)
    except ApiError as exc:
        extra = {}
        if getattr(exc, "resets_in", None) is not None:
            extra["resetsAt"] = int(time.time()) + int(exc.resets_in)
        return _fail(exc.kind, str(exc), as_text, **extra)
    except ValueError as exc:
        return _fail("usage", str(exc), as_text)
    except OSError as exc:
        return _fail("io", str(exc), as_text)


def _ok(out: dict[str, Any], as_text: bool, text: str | None = None) -> int:
    state = out.get("state") or {}
    payload = {"ok": True, "queued": bool(state.get("pending")), "result": out.get("result"), "state": state}
    _emit(payload, text if text is not None else _summary(state), as_text)
    return 0


def _dispatch(args: argparse.Namespace, engine: Engine, as_text: bool) -> int:
    cmd = args.cmd
    if getattr(args, "account", None) is not None:
        engine.expected_account = args.account
    if cmd == "status":
        with engine.store.locked():
            state = engine.store.load()
        return _ok({"state": state}, as_text)
    if cmd == "sync":
        return _ok(engine.sync(force=args.force, meta=args.meta, history_days=args.history_days,
                               workspace=args.workspace), as_text)
    if cmd == "range":
        return _ok(engine.fetch_range(args.first, args.last, force=args.force), as_text)
    if cmd == "start":
        project_set, project_id = _project_arg(args.project)
        at = parse_when(args.at) if args.at else None
        return _ok(engine.start("", project_id, args.tag, args.billable, at,
                                words=" ".join(args.words), project_set=project_set), as_text)
    if cmd == "add":
        project_set, project_id = _project_arg(args.project)
        return _ok(engine.add("", project_id, args.tag, args.billable,
                              parse_when(args.start), parse_when(args.stop), words=" ".join(args.words),
                              project_set=project_set),
                   as_text)
    if cmd == "stop":
        return _ok(engine.stop(parse_when(args.at) if args.at else None), as_text)
    if cmd == "continue":
        return _ok(engine.continue_entry(args.entry_id), as_text)
    if cmd == "toggle":
        return _ok(engine.toggle(), as_text)
    if cmd == "duplicate":
        return _ok(engine.duplicate(args.entry_id), as_text)
    if cmd == "update":
        fields: dict[str, Any] = {}
        if args.description is not None:
            fields["description"] = args.description
        project_set, project_id = _project_arg(args.project)
        if project_set:
            fields["projectId"] = project_id
        if args.tags is not None:
            fields["tags"] = [t.strip() for t in args.tags.split(",") if t.strip()]
        if args.billable is not None:
            fields["billable"] = args.billable
        if args.start:
            fields["start"] = to_api(parse_when(args.start))
        if args.stop:
            fields["stop"] = to_api(parse_when(args.stop))
        if not fields:
            raise UsageError("nothing to update")
        return _ok(engine.update(args.entry_id, fields), as_text)
    if cmd == "delete":
        return _ok(engine.delete(args.entry_ids), as_text)
    if cmd == "idle-resolve":
        return _ok(engine.idle_resolve(parse_when(args.since), args.mode, args.entry), as_text)
    if cmd == "dismiss-dropped":
        with engine.store.locked():
            state = engine.store.load()
            uid = ((state.get("auth") or {}).get("user") or {}).get("id")
            if engine.expected_account is not None and uid != engine.expected_account:
                raise UsageError("signed-in account changed; action was cancelled")
            state["dropped"] = []
            engine.store.save(state)
        return _ok({"state": state}, as_text, "dismissed")
    if cmd == "ui-set":
        value = json.loads(args.value)
        with engine.store.locked():
            ui = engine.store.load_ui()
            if value is None:
                ui.pop(args.key, None)
            else:
                ui[args.key] = value
            engine.store.save_ui(ui)
        _emit({"ok": True, "ui": ui}, "ok", as_text)
        return 0
    if cmd == "auth":
        return _auth(args, engine, as_text)
    if cmd == "doctor":
        return _doctor(engine, as_text)
    raise UsageError(f"unknown command {cmd}")


def _auth(args: argparse.Namespace, engine: Engine, as_text: bool) -> int:
    if args.action == "logout":
        with engine.store.locked():
            state = engine.store.load()
            queued = len(state.get("pending") or [])
            if queued and not args.discard_pending:
                raise UsageError(f"{queued} offline change(s) are not synced yet; sync first, "
                                 "or sign out with --discard-pending to throw them away")
            cleanup_error = None
            try:
                clear_token()
            except TokenError as exc:
                cleanup_error = exc
            clear_account(state)
            if cleanup_error:
                state["error"] = {"kind": "auth", "message": str(cleanup_error)}
            engine.store.save(state)
            engine._api = None
            if cleanup_error:
                raise cleanup_error
        return _ok({"state": state}, as_text, "signed out")
    if args.action == "status":
        with engine.store.locked():
            token, source = get_token()
            api = Api(token)
            me = api.me()
        text = f"signed in as {me.get('fullname')} <{me.get('email')}> (token in {source})"
        _emit({"ok": True, "source": source, "user": {"fullname": me.get("fullname"), "email": me.get("email")}},
              text, as_text)
        return 0
    if args.stdin or not sys.stdin.isatty():
        line = sys.stdin.readline(MAX_TOKEN + 2)  # bounded: never buffer more than a token's worth
        if len(line.rstrip("\n")) > MAX_TOKEN:
            raise TokenError("token looks invalid")
        token = line.strip()
    else:
        token = getpass.getpass("Toggl API token (track.toggl.com/profile): ").strip()
    def login(state: dict[str, Any]) -> str:
        api = Api(token)
        me = api.me(related=True)
        # Validate both the credential and queue ownership before replacing
        # the active credential. Login never replays another account's work.
        engine._check_account(state, me.get("id"))
        source = set_token(token)
        engine._api, engine._source = api, source
        engine._fetch_meta(state, me)
        return source

    _, source = engine.transaction(login)
    out = engine.sync(force=True, meta=True)
    return _ok(out, as_text, f"signed in (token stored in {source})")


def _doctor(engine: Engine, as_text: bool) -> int:
    info: dict[str, Any] = {"version": __version__, "python": sys.version.split()[0],
                            "stateFile": str(engine.store.path), "tokenFile": str(token_file())}
    try:
        _, info["tokenSource"] = get_token()
    except TokenError as exc:
        info["tokenSource"] = None
        info["tokenError"] = str(exc)
    with engine.store.locked():
        state = engine.store.load()
    info["lastSyncAgeSeconds"] = int(time.time() - state["lastSyncAt"]) if state.get("lastSyncAt") else None
    info["quota"] = state.get("quota")
    info["pending"] = len(state.get("pending") or [])
    info["error"] = state.get("error")
    info["auth"] = {k: v for k, v in (state.get("auth") or {}).items() if k != "workspaces"}
    lines = [f"{k}: {json.dumps(v)}" for k, v in info.items()]
    _emit({"ok": True, "doctor": info}, "\n".join(lines), as_text)
    return 0


__all__ = ["main", "parse_iso", "time"]
