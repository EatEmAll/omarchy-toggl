"""Quota-aware sync and mutations against the shared state file.

Budget rules (Free plan: 30 ``/me`` requests per hour):
* a background sync is exactly one ``GET /me/time_entries`` call and is
  throttled (120 s, or 60 s when forced);
* metadata (``/me?with_related_data``) is refreshed at most every 12 h;
* mutations use ``/workspaces`` endpoints (separate quota) and merge the
  returned entry into the state; they never trigger a follow-up GET;
* when fewer than ``QUOTA_FLOOR`` calls remain, reads are skipped until reset.
"""

from __future__ import annotations

import json
import math
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from . import stats as stats_mod
from .api import Api, ApiError, AuthError, Conflict, NetError, NotFound, QuotaError, RateError
from .parse import parse
from .store import Store, clear_account, remember_range
from .timeutil import local_tz, now_utc, parse_iso, to_api
from .token import TokenError, get_token

UNFORCED_INTERVAL = 120
FORCED_INTERVAL = 60
META_TTL = 12 * 3600
QUOTA_FLOOR = 3
MAX_PENDING = 500          # offline changes kept for replay
MAX_REPLAY = 50            # replayed per sync, so one run stays short
MAX_ALIASES = 200          # remembered tempId -> real id pairs
MAX_DROPPED = 20           # reported offline changes Toggl refused
TRANSIENT = (NetError, RateError, QuotaError, AuthError)   # keep the op and retry later
MAX_DESCRIPTION = 3000     # Toggl's own description limit
MAX_TAGS = 50
MAX_TAG_LENGTH = 128
MAX_NAME = 256             # project / client / workspace / user names
MAX_ENTRIES = 5000         # entries kept in the history window
MAX_RANGE_ENTRIES = 2000   # entries kept per cached range
MAX_STATE_BYTES = 4 * 1024 * 1024   # state.json stays well under the 8 MB read cap


class UsageError(Exception):
    kind = "usage"

    def __init__(self, message: str, candidates: list[str] | None = None):
        super().__init__(message)
        self.candidates = candidates or []


# ------------------------------------------------------------------ helpers

def check_text(description: Any = None, tags: Any = None) -> None:
    """Bound user-supplied text (CLI, IPC, panel) before it reaches argv or the API."""
    if description is not None and len(str(description)) > MAX_DESCRIPTION:
        raise UsageError(f"description is longer than {MAX_DESCRIPTION} characters")
    if tags is not None:
        tags = list(tags)
        if len(tags) > MAX_TAGS or any(len(str(t)) > MAX_TAG_LENGTH for t in tags):
            raise UsageError(f"at most {MAX_TAGS} tags of up to {MAX_TAG_LENGTH} characters")


def _id(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _text(value: Any, limit: int) -> str | None:
    return value[:limit] if isinstance(value, str) else None


def _dicts(value: Any) -> list[dict[str, Any]]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _color(value: Any) -> str | None:
    return value if isinstance(value, str) and len(value) == 7 and value[0] == "#" \
        and all(c in "0123456789abcdefABCDEF" for c in value[1:]) else None


def normalize(raw: Any) -> dict[str, Any] | None:
    """A validated, size-bounded entry from API data, or None if it is malformed."""
    if not isinstance(raw, dict) or _id(raw.get("id")) is None:
        return None
    start = _to_z(raw.get("start"))
    if start is None:
        return None
    duration = raw.get("duration")
    if not (isinstance(duration, (int, float)) and not isinstance(duration, bool) and math.isfinite(duration)):
        duration = None
    stop = _to_z(raw.get("stop"))
    running = stop is None or (duration is not None and duration < 0)
    seconds = None
    if not running:
        if duration is not None and 0 <= duration < 10 * 365 * 86400:
            seconds = int(duration)
        else:
            start_dt, stop_dt = parse_iso(start), parse_iso(stop)
            seconds = max(0, int((stop_dt - start_dt).total_seconds())) if start_dt and stop_dt else None
    tags = raw.get("tags") if isinstance(raw.get("tags"), list) else []
    tag_ids = raw.get("tag_ids") if isinstance(raw.get("tag_ids"), list) else []
    return {
        "id": raw["id"],
        "wid": _id(raw.get("workspace_id")) or _id(raw.get("wid")),
        "description": _text(raw.get("description"), MAX_DESCRIPTION) or "",
        "projectId": _id(raw.get("project_id")) or _id(raw.get("pid")),
        "projectName": _text(raw.get("project_name"), MAX_NAME),
        "projectColor": _color(raw.get("project_color")),
        "clientName": _text(raw.get("client_name"), MAX_NAME),
        "tags": [t[:MAX_TAG_LENGTH] for t in tags if isinstance(t, str)][:MAX_TAGS],
        "tagIds": [t for t in tag_ids if _id(t) is not None][:MAX_TAGS],
        "billable": raw.get("billable") is True,
        "start": start,
        "stop": None if running else stop,
        "seconds": seconds,
    }


def _entry(raw: Any) -> dict[str, Any]:
    entry = normalize(raw)
    if entry is None:
        raise ApiError("unexpected entry data from Toggl")
    return entry


def compact(state: dict[str, Any]) -> None:
    """Keep state.json bounded: cap entries, then drop cached ranges and the
    oldest entries until it fits. Queued offline changes are never dropped."""
    state["entries"] = _sort(state.get("entries") or [])[:MAX_ENTRIES]
    for rng in (state.get("ranges") or {}).values():
        rng["entries"] = (rng.get("entries") or [])[:MAX_RANGE_ENTRIES]

    def size() -> int:
        return len(json.dumps(state, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))

    while size() > MAX_STATE_BYTES:
        ranges = state.get("ranges") or {}
        if ranges:
            oldest = min(ranges, key=lambda k: ranges[k].get("fetchedAt") or 0)
            ranges.pop(oldest)
        elif state["entries"]:
            state["entries"] = state["entries"][: len(state["entries"]) * 9 // 10]
        else:
            break


def _to_z(value: Any) -> str | None:
    if not isinstance(value, str) or not value or len(value) > 64:
        return None
    try:
        dt = parse_iso(value)
        return to_api(dt) if dt else None
    except (ValueError, OverflowError):
        return None


def _enrich(entry: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
    """Fill project name/colour from cached metadata when meta fields are absent."""
    pid = entry.get("projectId")
    if pid and (not entry.get("projectName") or not entry.get("projectColor")):
        for project in state.get("projects") or []:
            if project.get("id") == pid:
                entry["projectName"] = entry.get("projectName") or project.get("name")
                entry["projectColor"] = entry.get("projectColor") or project.get("color")
                entry["clientName"] = entry.get("clientName") or project.get("clientName")
                break
    if not pid:
        entry["projectName"] = None
        entry["projectColor"] = None
    return entry


def _sort(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(entries, key=lambda e: e.get("start") or "", reverse=True)


def remove_entry(state: dict[str, Any], entry_id: Any) -> None:
    if state.get("running") and state["running"].get("id") == entry_id:
        state["running"] = None
    state["entries"] = [e for e in state.get("entries") or [] if e.get("id") != entry_id]
    for rng in (state.get("ranges") or {}).values():
        rng["entries"] = [e for e in rng.get("entries") or [] if e.get("id") != entry_id]


def apply_entry(state: dict[str, Any], entry: dict[str, Any]) -> dict[str, Any]:
    entry = _enrich(entry, state)
    remove_entry(state, entry.get("id"))
    if entry.get("stop") is None:
        state["running"] = entry
    else:
        state["entries"] = _sort((state.get("entries") or []) + [entry])
        for rng in (state.get("ranges") or {}).values():
            day = (entry.get("start") or "")[:10]
            if rng.get("from", "") <= day <= rng.get("to", ""):
                rng["entries"] = _sort((rng.get("entries") or []) + [entry])
    return entry


def find_entry(state: dict[str, Any], entry_id: Any) -> dict[str, Any] | None:
    if state.get("running") and str(state["running"].get("id")) == str(entry_id):
        return state["running"]
    pools = [state.get("entries") or []] + [r.get("entries") or [] for r in (state.get("ranges") or {}).values()]
    for pool in pools:
        for entry in pool:
            if str(entry.get("id")) == str(entry_id):
                return entry
    return None


def recompute(state: dict[str, Any]) -> None:
    user = (state.get("auth") or {}).get("user") or {}
    finished = [e for e in state.get("entries") or [] if e.get("stop")]
    state["stats"] = stats_mod.compute(finished, int(user.get("beginningOfWeek", 1) or 1))


def _merge_quota(state: dict[str, Any], api: Api) -> None:
    quota = dict(state.get("quota") or {})
    for bucket, values in api.quota.items():
        quota[bucket] = {**quota.get(bucket, {}), **values}
    state["quota"] = quota


def _error(exc: Exception, at: str) -> dict[str, Any]:
    out: dict[str, Any] = {"kind": getattr(exc, "kind", "error"), "message": str(exc), "at": at}
    resets = getattr(exc, "resets_in", None)
    if resets is not None:
        out["resetsAt"] = int(time.time()) + int(resets)
    candidates = getattr(exc, "candidates", None)
    if candidates:
        out["candidates"] = candidates
    return out


# ------------------------------------------------------------------- engine

class Engine:
    def __init__(self, store: Store | None = None, api_factory: Callable[[], tuple[Api, str]] | None = None,
                 clock: Callable[[], datetime] = now_utc, expected_account: int | None = None):
        self.store = store or Store()
        self._api_factory = api_factory or _default_api
        self._api: Api | None = None
        self._source: str | None = None
        self.clock = clock
        self.expected_account = expected_account

    # -- plumbing
    def api(self) -> Api:
        if self._api is None:
            self._api, self._source = self._api_factory()
        return self._api

    def _stamp(self) -> str:
        return to_api(self.clock())

    def _wid(self, state: dict[str, Any]) -> int:
        cfg = state.get("config") or {}
        wid = cfg.get("workspaceId") or (state.get("auth") or {}).get("workspaceId")
        if not wid:
            self._fetch_meta(state)
            wid = (state.get("auth") or {}).get("workspaceId")
        if not wid:
            raise UsageError("no Toggl workspace found")
        return int(wid)

    def _finish(self, state: dict[str, Any]) -> dict[str, Any]:
        if self._api is not None:
            _merge_quota(state, self._api)
        recompute(state)
        state["updatedAt"] = self._stamp()
        compact(state)
        self.store.save(state)
        return state

    def transaction(self, fn: Callable[[dict[str, Any]], Any]) -> tuple[dict[str, Any], Any]:
        """Run ``fn(state)`` under the file lock and persist the state afterwards.

        ``fn`` may raise; the state (with any quota info gathered) is saved
        either way and the exception propagates to the CLI.
        """
        with self.store.locked():
            state = self.store.load()
            try:
                result = fn(state)
            except AuthError as exc:
                state["auth"] = {**(state.get("auth") or {}), "ok": False}
                state["error"] = _error(exc, self._stamp())
                self._finish(state)
                raise
            except TokenError as exc:
                state["auth"] = {**(state.get("auth") or {}), "ok": False, "source": None}
                state["error"] = {"kind": "auth", "message": str(exc), "at": self._stamp()}
                self._finish(state)
                raise
            except ApiError as exc:
                state["error"] = _error(exc, self._stamp())
                self._finish(state)
                raise
            except Exception:
                self._finish(state)
                raise
            self._finish(state)
            return state, result

    # -- metadata
    def _check_account(self, state: dict[str, Any], account_id: Any) -> None:
        if _id(account_id) is None or account_id <= 0:
            raise AuthError("Toggl did not return a valid account identity")
        for op in state.get("pending") or []:
            owner = _id(op.get("accountId"))
            if owner is None:
                raise UsageError("offline changes have no verified account owner. They were preserved. "
                                 "review them before signing out with --discard-pending")
            if owner != account_id:
                raise UsageError("offline changes belong to another Toggl account. Sign in to that account "
                                 "to sync them, or sign out with --discard-pending")

    def _fetch_meta(self, state: dict[str, Any], me: dict[str, Any] | None = None) -> None:
        me = self.api().me(related=True) if me is None else me
        account_id = me.get("id")
        self._check_account(state, account_id)
        previous_id = ((state.get("auth") or {}).get("user") or {}).get("id")
        if previous_id != account_id:
            # Pending ownership was checked before touching any previous data.
            # Matching scoped changes can survive a missing legacy auth record.
            pending = state.get("pending") or []
            clear_account(state)
            state["pending"] = pending
        cfg_wid = (state.get("config") or {}).get("workspaceId")
        workspaces = [{"id": w["id"], "name": _text(w.get("name"), MAX_NAME) or ""}
                      for w in _dicts(me.get("workspaces")) if _id(w.get("id")) is not None]
        clients = {c["id"]: _text(c.get("name"), MAX_NAME) for c in _dicts(me.get("clients"))
                   if _id(c.get("id")) is not None}
        bow = me.get("beginning_of_week")
        state["auth"] = {
            "ok": True,
            "source": self._source,
            "credentialId": self.api().credential_id,
            "user": {
                "id": account_id,
                "fullname": _text(me.get("fullname"), MAX_NAME),
                "email": _text(me.get("email"), MAX_NAME),
                "timezone": _text(me.get("timezone"), 64),
                "beginningOfWeek": bow if _id(bow) is not None and 0 <= bow <= 6 else 1,
            },
            "workspaceId": int(cfg_wid) if cfg_wid else _id(me.get("default_workspace_id")),
            "workspaces": workspaces,
        }
        wid = state["auth"]["workspaceId"]

        def in_workspace(item: dict[str, Any]) -> bool:
            return not wid or (_id(item.get("workspace_id")) or _id(item.get("wid"))) == wid

        state["projects"] = sorted([
            {"id": p["id"], "name": _text(p.get("name"), MAX_NAME) or "", "color": _color(p.get("color")),
             "active": p.get("active") is not False,
             "clientName": clients.get(_id(p.get("client_id")) or _id(p.get("cid"))),
             "wid": _id(p.get("workspace_id")) or _id(p.get("wid"))}
            for p in _dicts(me.get("projects")) if _id(p.get("id")) is not None and in_workspace(p)
        ][:5000], key=lambda p: p["name"].lower())
        state["tags"] = sorted([
            {"id": t["id"], "name": (_text(t.get("name"), MAX_TAG_LENGTH) or "")}
            for t in _dicts(me.get("tags")) if _id(t.get("id")) is not None and in_workspace(t)
        ][:5000], key=lambda t: t["name"].lower())
        state["lastMetaSyncAt"] = int(time.time())

    def _quota_low(self, state: dict[str, Any]) -> dict[str, Any] | None:
        user = (state.get("quota") or {}).get("user") or {}
        remaining, resets_at = user.get("remaining"), user.get("resetsAt")
        if remaining is not None and remaining <= QUOTA_FLOOR and resets_at and resets_at > time.time():
            return {"kind": "quota", "message": "Toggl API hourly limit nearly used; showing cached data",
                    "at": self._stamp(), "resetsAt": resets_at}
        return None

    # -- sync
    def sync(self, force: bool = False, meta: bool = False, history_days: int | None = None,
             workspace: str | None = None) -> dict[str, Any]:
        def run(state: dict[str, Any]) -> dict[str, Any]:
            cfg = dict(state.get("config") or {})
            if history_days:
                cfg["historyDays"] = max(1, min(90, int(history_days)))
            if workspace is not None:
                cfg["workspaceId"] = int(workspace) if str(workspace).strip() else None
            if cfg != state.get("config"):
                meta_needed = cfg.get("workspaceId") != (state.get("config") or {}).get("workspaceId")
                state["config"] = cfg
            else:
                meta_needed = False
            now = time.time()
            last = state.get("lastSyncAt") or 0
            interval = FORCED_INTERVAL if force else UNFORCED_INTERVAL
            if now - last < interval and not meta and not meta_needed and not state.get("pending") \
                    and (state.get("auth") or {}).get("ok"):
                return {"skipped": "throttled"}
            low = self._quota_low(state)
            if low:
                state["error"] = low
                return {"skipped": "quota"}
            self.api()
            self._replay(state)
            if state.get("pending"):
                # The per-sync replay cap left changes queued: don't overwrite the
                # optimistic local view with the server's until they are applied.
                state["error"] = None
                return {"synced": False, "pending": len(state["pending"])}
            stale_meta = now - (state.get("lastMetaSyncAt") or 0) > META_TTL
            if meta or meta_needed or stale_meta or not (state.get("auth") or {}).get("ok"):
                self._fetch_meta(state)
            state["auth"]["source"] = self._source
            self._fetch_window(state)
            known = {p.get("id") for p in state.get("projects") or []}
            unknown = [e for e in state["entries"] if e.get("projectId") and e["projectId"] not in known]
            if unknown and not meta and not stale_meta:
                self._fetch_meta(state)
                for entry in state["entries"]:
                    _enrich(entry, state)
            state["lastSyncAt"] = int(now)
            state["error"] = None
            return {"synced": True}

        return self._guarded(run, drain=False)

    def _fetch_window(self, state: dict[str, Any]) -> None:
        tz = local_tz()
        today = self.clock().astimezone(tz).date()
        days = int((state.get("config") or {}).get("historyDays") or 7)
        first = today - timedelta(days=days - 1)
        raw = self.api().entries(first.isoformat(), (today + timedelta(days=2)).isoformat())
        previous = state.get("running")
        running = None
        entries = []
        for item in _dicts(raw):
            if item.get("server_deleted_at") or item.get("deleted_at"):
                continue
            entry = normalize(item)
            if entry is None:
                continue
            entry = _enrich(entry, state)
            if entry["stop"] is None:
                running = entry
            else:
                entries.append(entry)
        if running is None and previous and previous.get("id") and previous["id"] > 0:
            started = parse_iso(previous.get("start"))
            if started and started.astimezone(tz).date() < first:
                current = self.api().current()
                current_entry = normalize(current)
                if current_entry:
                    running = _enrich(current_entry, state)
        state["running"] = running
        state["entries"] = _sort(entries)

    def fetch_range(self, first: str, last: str, force: bool = False) -> dict[str, Any]:
        def run(state: dict[str, Any]) -> dict[str, Any]:
            self._drain(state)
            if state.get("pending"):
                return {"skipped": "pending"}
            key = f"{first}_{last}"
            cached = (state.get("ranges") or {}).get(key)
            if cached and not force and time.time() - (cached.get("fetchedAt") or 0) < 600:
                return {"skipped": "cached"}
            low = self._quota_low(state)
            if low:
                raise QuotaError(low["message"], 402, int(low["resetsAt"] - time.time()))
            end = (datetime.fromisoformat(last) + timedelta(days=1)).date().isoformat()
            raw = self.api().entries(first, end)
            entries = [_enrich(e, state) for e in (normalize(item) for item in _dicts(raw)
                       if not item.get("server_deleted_at")) if e and e["stop"]]
            remember_range(state, key, {"from": first, "to": last, "entries": _sort(entries),
                                        "fetchedAt": int(time.time())})
            return {"fetched": len(entries)}

        return self._guarded(run, drain=False)

    # -- mutations
    def _input(self, state: dict[str, Any], description: str, project_id: int | None,
               tags: list[str] | None, billable: bool, words: str | None,
               project_set: bool) -> tuple[str, int | None, list[str], bool]:
        if words is not None:
            quick = parse(words, state.get("projects") or [])
            description = quick.description
            project_id = project_id if project_set else quick.project_id
            tags = quick.tags + [t for t in tags or [] if t not in quick.tags]
            billable = bool(billable or quick.billable)
        check_text(description, tags)
        return description, project_id, tags or [], billable

    def start(self, description: str = "", project_id: int | None = None, tags: list[str] | None = None,
              billable: bool = False, at: datetime | None = None, *, words: str | None = None,
              project_set: bool = False) -> dict[str, Any]:
        check_text(description, tags)

        def run(state: dict[str, Any]) -> dict[str, Any]:
            desc, pid, entry_tags, billed = self._input(state, description, project_id, tags, billable,
                                                       words, project_set)
            when = at or self.clock()
            if state.get("running"):
                self._stop(state, at)
            body = {"description": desc or "", "project_id": pid, "tags": entry_tags,
                    "billable": bool(billed), "start": to_api(when), "duration": -1}
            return self._create(state, body)

        return self._guarded(run)

    def continue_entry(self, entry_id: Any = None) -> dict[str, Any]:
        return self._guarded(lambda state: self._continue(state, entry_id))

    def _continue(self, state: dict[str, Any], entry_id: Any = None) -> dict[str, Any]:
        source = find_entry(state, self._resolve(state, entry_id)) if entry_id is not None else \
            next(iter(state.get("entries") or []), None)
        if not source:
            raise UsageError("nothing to continue")
        if state.get("running"):
            self._stop(state, None)
        body = {"description": source.get("description") or "", "project_id": source.get("projectId"),
                "tags": source.get("tags") or [], "billable": bool(source.get("billable")),
                "start": to_api(self.clock()), "duration": -1}
        return self._create(state, body)

    def stop(self, at: datetime | None = None) -> dict[str, Any]:
        def run(state: dict[str, Any]) -> dict[str, Any]:
            if not state.get("running"):
                raise UsageError("no timer is running")
            return self._stop(state, at)

        return self._guarded(run)

    def toggle(self) -> dict[str, Any]:
        # Decide and act in one transaction, so a concurrent change can't slip in between.
        return self._guarded(lambda state: self._stop(state, None) if state.get("running")
                             else self._continue(state, None))

    def add(self, description: str, project_id: int | None, tags: list[str] | None, billable: bool,
            start: datetime, stop: datetime, *, words: str | None = None,
            project_set: bool = False) -> dict[str, Any]:
        check_text(description, tags)

        def run(state: dict[str, Any]) -> dict[str, Any]:
            desc, pid, entry_tags, billed = self._input(state, description, project_id, tags, billable,
                                                       words, project_set)
            if stop <= start:
                raise UsageError("stop must be after start")
            if stop > self.clock() + timedelta(minutes=1):
                raise UsageError("stop time is in the future")
            body = {"description": desc or "", "project_id": pid, "tags": entry_tags,
                    "billable": bool(billed), "start": to_api(start), "stop": to_api(stop),
                    "duration": int((stop - start).total_seconds())}
            return self._create(state, body)

        return self._guarded(run)

    def duplicate(self, entry_id: Any) -> dict[str, Any]:
        def run(state: dict[str, Any]) -> dict[str, Any]:
            source = find_entry(state, self._resolve(state, entry_id))
            if not source or not source.get("stop"):
                raise UsageError("only finished entries can be duplicated")
            start, stop = parse_iso(source["start"]), parse_iso(source["stop"])
            body = {"description": source.get("description") or "", "project_id": source.get("projectId"),
                    "tags": source.get("tags") or [], "billable": bool(source.get("billable")),
                    "start": to_api(start), "stop": to_api(stop),
                    "duration": int((stop - start).total_seconds())}
            return self._create(state, body)

        return self._guarded(run)

    def update(self, entry_id: Any, fields: dict[str, Any]) -> dict[str, Any]:
        check_text(fields.get("description"), fields.get("tags"))

        def run(state: dict[str, Any]) -> dict[str, Any]:
            entry = find_entry(state, self._resolve(state, entry_id))
            if not entry:
                raise UsageError(f"entry {entry_id} not found in cache")
            body = self._update_body(entry, fields)
            return self._update(state, entry, body)

        return self._guarded(run)

    def delete(self, entry_ids: list[Any]) -> dict[str, Any]:
        def run(state: dict[str, Any]) -> dict[str, Any]:
            done = []
            for entry_id in entry_ids:
                eid = self._resolve(state, entry_id)
                if eid < 0:
                    # Still only queued: drop its create (and anything queued for it).
                    pending = state.get("pending") or []
                    if not any(p.get("tempId") == eid for p in pending):
                        raise UsageError(f"entry {entry_id} not found")
                    state["pending"] = [p for p in pending if p.get("tempId") != eid and p.get("id") != eid]
                    remove_entry(state, eid)
                    done.append(eid)
                    continue
                entry = find_entry(state, eid)
                wid = int((entry or {}).get("wid") or self._wid(state))
                if state.get("pending"):
                    self._queue(state, {"op": "delete", "wid": wid, "id": eid})   # keep queue order
                else:
                    try:
                        self.api().delete(wid, eid)
                    except NotFound:
                        pass
                    except NetError:
                        self._queue(state, {"op": "delete", "wid": wid, "id": eid})
                remove_entry(state, eid)
                done.append(eid)
            return {"deleted": done}

        return self._guarded(run)

    def idle_resolve(self, since: datetime, mode: str, entry_id: Any = None) -> dict[str, Any]:
        def run(state: dict[str, Any]) -> dict[str, Any]:
            running = state.get("running")
            if mode == "keep" or not running:
                return {"kept": True}
            if entry_id is not None and running.get("id") != self._resolve(state, entry_id):
                raise UsageError("the timer changed since the idle prompt; nothing was changed")
            start = parse_iso(running.get("start"))
            cut = max(since, start) if start else since
            copy = dict(running)
            self._stop(state, cut)
            if mode == "discard-continue":
                body = {"description": copy.get("description") or "", "project_id": copy.get("projectId"),
                        "tags": copy.get("tags") or [], "billable": bool(copy.get("billable")),
                        "start": to_api(self.clock()), "duration": -1}
                return self._create(state, body)
            return {"stoppedAt": to_api(cut)}

        return self._guarded(run)

    # -- mutation internals
    def _guarded(self, fn: Callable[[dict[str, Any]], Any], drain: bool = True) -> dict[str, Any]:
        def run(state: dict[str, Any]) -> Any:
            # Resolve credentials inside the same lock as login/logout, even
            # when this Engine has already made requests in an earlier run.
            if self._api_factory is _default_api:
                self._api = None
            auth = state.get("auth") or {}
            if auth.get("credentialId") != self.api().credential_id or not (auth.get("user") or {}).get("id"):
                self._fetch_meta(state)
            uid = (state["auth"].get("user") or {}).get("id")
            if self.expected_account is not None and uid != self.expected_account:
                raise UsageError("signed-in account changed; action was cancelled")
            self._check_account(state, uid)
            # Apply queued changes first so a new change never overtakes an
            # older queued one; if some stay queued, new ones queue behind them.
            # (sync and range fetches replay/drain on their own terms.)
            if drain:
                self._drain(state)
            return fn(state)
        state, result = self.transaction(run)
        return {"state": state, "result": result}

    def _drain(self, state: dict[str, Any]) -> None:
        if not state.get("pending"):
            return
        try:
            self._replay(state)
        except ApiError as exc:
            state["error"] = _error(exc, self._stamp())

    def _resolve(self, state: dict[str, Any], entry_id: Any) -> int:
        """A temporary id whose create has been replayed resolves to the real id."""
        try:
            eid = int(entry_id)
        except (TypeError, ValueError):
            raise UsageError(f"invalid entry id: {entry_id}") from None
        if eid < 0:
            real = (state.get("idAliases") or {}).get(str(eid))
            if isinstance(real, int):
                return real
        return eid

    def _new_temp_id(self, state: dict[str, Any]) -> int:
        existing = [p.get("tempId") for p in state.get("pending") or [] if isinstance(p.get("tempId"), int)]
        return min(existing + [-int(time.time() * 1000)]) - 1

    def _queue(self, state: dict[str, Any], op: dict[str, Any]) -> None:
        if len(state.get("pending") or []) >= MAX_PENDING:
            raise NetError(f"offline queue is full ({MAX_PENDING} changes); reconnect to sync first")
        account_id = (state["auth"].get("user") or {}).get("id")
        self._check_account(state, account_id)
        state["pending"] = (state.get("pending") or []) + [
            {**op, "accountId": account_id, "queuedAt": self._stamp()}]
        state["error"] = {"kind": "net", "message": "Offline; changes are queued", "at": self._stamp()}

    def _create(self, state: dict[str, Any], body: dict[str, Any]) -> dict[str, Any]:
        wid = self._wid(state)
        if state.get("pending"):
            return self._create_queued(state, wid, body)
        try:
            raw = self.api().create(wid, body)
        except NetError:
            return self._create_queued(state, wid, body)
        return apply_entry(state, _entry(raw))

    def _create_queued(self, state: dict[str, Any], wid: int, body: dict[str, Any]) -> dict[str, Any]:
        temp_id = self._new_temp_id(state)
        self._queue(state, {"op": "create", "wid": wid, "body": body, "tempId": temp_id})
        fake = {**body, "id": temp_id, "workspace_id": wid, "stop": body.get("stop")}
        return apply_entry(state, _entry(fake))

    def _stop(self, state: dict[str, Any], at: datetime | None) -> dict[str, Any]:
        running = state["running"]
        wid = int(running.get("wid") or self._wid(state))
        if at is None:
            at = self.clock()
            use_patch = True
        else:
            use_patch = False
        start = parse_iso(running.get("start"))
        if start and at < start:
            raise UsageError("stop time is before the entry started")
        body = {"stop": to_api(at), "duration": int((at - start).total_seconds()) if start else None}
        if running["id"] < 0 or state.get("pending"):
            self._queue(state, {"op": "update", "wid": wid, "id": running["id"], "body": body})
            return apply_entry(state, {**running, "stop": body["stop"], "seconds": body["duration"]})
        try:
            raw = self.api().stop(wid, running["id"]) if use_patch else self.api().update(wid, running["id"], body)
        except NetError:
            self._queue(state, {"op": "update", "wid": wid, "id": running["id"], "body": body})
            return apply_entry(state, {**running, "stop": body["stop"], "seconds": body["duration"]})
        if raw is None:  # 409: already stopped elsewhere
            remove_entry(state, running["id"])
            return {"alreadyStopped": True}
        return apply_entry(state, _entry(raw))

    def _update_body(self, entry: dict[str, Any], fields: dict[str, Any]) -> dict[str, Any]:
        body: dict[str, Any] = {}
        if "description" in fields:
            body["description"] = fields["description"] or ""
        if "projectId" in fields:
            body["project_id"] = fields["projectId"]
        if "tags" in fields:
            body["tags"] = list(fields["tags"] or [])
            body["tag_action"] = None
        if "billable" in fields:
            body["billable"] = bool(fields["billable"])
        start = parse_iso(fields["start"]) if fields.get("start") else parse_iso(entry.get("start"))
        stop = parse_iso(fields["stop"]) if fields.get("stop") else parse_iso(entry.get("stop"))
        if "start" in fields or "stop" in fields:
            now = self.clock()
            if start and start > now:
                raise UsageError("start time is in the future")
            if stop and stop > now + timedelta(minutes=1):
                raise UsageError("stop time is in the future")
            body["start"] = to_api(start)
            if entry.get("stop") is None and not fields.get("stop"):
                body["duration"] = -1
            else:
                if not stop or stop <= start:
                    raise UsageError("stop must be after start")
                body["stop"] = to_api(stop)
                body["duration"] = int((stop - start).total_seconds())
        body.pop("tag_action", None)
        return body

    def _update(self, state: dict[str, Any], entry: dict[str, Any], body: dict[str, Any]) -> dict[str, Any]:
        wid = int(entry.get("wid") or self._wid(state))
        optimistic = {**entry}
        if "description" in body:
            optimistic["description"] = body["description"]
        if "project_id" in body:
            optimistic["projectId"] = body["project_id"]
            optimistic["projectName"] = optimistic["projectColor"] = None
        if "tags" in body:
            optimistic["tags"] = body["tags"]
        if "billable" in body:
            optimistic["billable"] = body["billable"]
        if "start" in body:
            optimistic["start"] = body["start"]
        if "stop" in body:
            optimistic["stop"] = body["stop"]
            optimistic["seconds"] = body.get("duration")
        if int(entry["id"]) < 0 or state.get("pending"):
            self._queue(state, {"op": "update", "wid": wid, "id": entry["id"], "body": body})
            return apply_entry(state, optimistic)
        try:
            raw = self.api().update(wid, int(entry["id"]), body)
        except NetError:
            self._queue(state, {"op": "update", "wid": wid, "id": entry["id"], "body": body})
            return apply_entry(state, optimistic)
        return apply_entry(state, _entry(raw))

    def _replay(self, state: dict[str, Any]) -> None:
        """Apply queued offline changes in order.

        * transient failures (network, 429, 402 quota, 403) stop the replay and
          keep that op and the rest, with ids rewritten via this run's mapping;
        * permanent refusals (404/409/other 4xx) drop that op and report it in
          ``state["dropped"]`` instead of blocking the queue or failing silently;
        * a create Toggl accepted is never re-sent, even if its reply is unreadable;
        * a queued running create followed by its queued stop is posted finished,
          so it can't stop a timer that is running on the server now.
        """
        self._check_account(state, (state["auth"].get("user") or {}).get("id"))
        pending = _merge_stops(list(state.get("pending") or []))
        if not pending:
            state["pending"] = []
            return
        mapping: dict[int, int] = {}
        aliases = dict(state.get("idAliases") or {})
        dropped: list[dict[str, Any]] = []
        index = 0

        def carry(rest: list[dict[str, Any]]) -> list[dict[str, Any]]:
            return [{**op, "id": mapping[op["id"]]} if isinstance(op.get("id"), int) and op["id"] in mapping
                    else op for op in rest]

        def drop(op: dict[str, Any], reason: str) -> None:
            dropped.append({"op": op.get("op"), "description": (op.get("body") or {}).get("description"),
                            "reason": reason[:300], "at": self._stamp()})

        try:
            for index, op in enumerate(pending):
                if index >= MAX_REPLAY:
                    state["pending"] = carry(pending[index:])   # the rest drains on the next syncs
                    return
                eid = op.get("id")
                if isinstance(eid, int) and eid in mapping:
                    eid = mapping[eid]
                try:
                    if op["op"] == "create":
                        raw = self.api().create(op["wid"], op["body"])
                        remove_entry(state, op["tempId"])
                        entry = normalize(raw)
                        if entry is None:   # created, but the reply is unreadable: never re-send it
                            drop(op, "created, but Toggl's reply was unreadable; it appears after the next sync")
                            continue
                        mapping[op["tempId"]] = entry["id"]
                        aliases[str(op["tempId"])] = entry["id"]
                        apply_entry(state, entry)
                    elif isinstance(eid, int) and eid < 0:
                        continue            # its create was dropped (and reported)
                    elif op["op"] == "update":
                        entry = normalize(self.api().update(op["wid"], eid, op["body"]))
                        if entry is not None:
                            apply_entry(state, entry)
                    elif op["op"] == "delete":
                        self.api().delete(op["wid"], eid)
                        remove_entry(state, eid)
                except TRANSIENT:
                    raise
                except (NotFound, Conflict) as exc:
                    if op["op"] != "delete":            # deleting something already gone is fine
                        drop(op, f"Toggl refused it: {exc}")
                        if op["op"] == "create":
                            remove_entry(state, op["tempId"])
                except ApiError as exc:
                    drop(op, f"Toggl refused it: {exc}")
                    if op["op"] == "create":
                        remove_entry(state, op["tempId"])
            state["pending"] = []
        except BaseException:
            state["pending"] = carry(pending[index:])
            raise
        finally:
            state["idAliases"] = dict(list(aliases.items())[-MAX_ALIASES:])
            if dropped:
                state["dropped"] = ((state.get("dropped") or []) + dropped)[-MAX_DROPPED:]


def _merge_stops(pending: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Fold a queued stop into its queued running create (post it finished)."""
    out: list[dict[str, Any]] = []
    consumed: set[int] = set()
    for i, op in enumerate(pending):
        if i in consumed:
            continue
        body = op.get("body") or {}
        if op.get("op") == "create" and body.get("duration") == -1 and isinstance(op.get("tempId"), int):
            for j in range(i + 1, len(pending)):
                later = pending[j]
                lbody = later.get("body") or {}
                if later.get("op") == "update" and later.get("id") == op["tempId"] and lbody.get("stop") \
                        and later.get("accountId") == op.get("accountId") and later.get("wid") == op.get("wid"):
                    op = {**op, "body": {**body, "stop": lbody["stop"], "duration": lbody.get("duration")}}
                    rest = {k: v for k, v in lbody.items() if k not in ("stop", "duration")}
                    if rest:
                        pending[j] = {**later, "body": rest}
                    else:
                        consumed.add(j)
                    break
        out.append(op)
    return out


def _default_api() -> tuple[Api, str]:
    token, source = get_token()
    return Api(token), source


__all__ = ["Engine", "UsageError", "normalize", "apply_entry", "find_entry", "recompute", "ApiError",
           "timezone"]
