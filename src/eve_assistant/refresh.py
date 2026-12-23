"""Refreshing from EVE: snapshots, prices, game logs (and the daily backup).

`refresh_all` is the Refresh button and `eve-assistant snapshot`;
`auto_refresh_once` is one tick of the dashboard's background refresh, which
fetches only what is due. Everything that talks to ESI goes through one lock,
so a background tick and a button press never refresh login tokens at once.
"""

import functools
import threading
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from eve_assistant import (
    alerts,
    auth,
    backups,
    campaigns,
    contracts,
    corporation,
    freelance,
    gamelogs,
    goals,
    health,
    industry,
    losses,
    market,
    market_data,
    outcomes,
    planets,
    planner,
    sde,
    sessions,
    signals,
    snapshots,
    sovereignty,
    store,
    structures,
    together,
    trade,
)
from eve_assistant.config import Config
from eve_assistant.esi import PLANETS_SCOPE
from eve_assistant.esi.client import EsiClient, EsiError, EsiRateLimited
from eve_assistant.esi.sso import EXPIRED, SSOError
from eve_assistant.secrets_store import SecretStore

ESI_LOCK = threading.Lock()
MARKET_LOCK = threading.Lock()  # market scans: their own lock, so refreshes aren't held up
# Fees assumed when picking items to check the daily volume of (any character's are close).
DEFAULT_TRADE_FEES = trade.Fees(0.075, {hub.station_id: 0.03 for hub in market.HUBS})


def _one_at_a_time(function):
    @functools.wraps(function)
    def locked(*args, **kwargs):
        with ESI_LOCK:
            return function(*args, **kwargs)

    return locked


@dataclass
class RefreshReport:
    lines: list[str] = field(default_factory=list)  # one per character, for display
    problems: list[str] = field(default_factory=list)
    priced: int = 0


@_one_at_a_time
def refresh_all(
    config: Config, secrets: SecretStore, db_path: Path | str = store.DEFAULT_DB_PATH
) -> RefreshReport:
    report = RefreshReport()
    characters = auth.list_characters(secrets)
    if not characters:
        report.problems.append("No characters logged in. Run: eve-assistant login")
        return report
    db = store.connect(db_path)
    try:
        report.problems.extend(read_game_logs(config, db))
        with auth.http_client(config) as client:
            tokens = auth.AccessTokens(config, secrets, client)
            esi = EsiClient(client, db, token_for=tokens.get)
            for character in characters:
                snapshots.ensure_character(db, character.character_id, character.name)
                try:
                    line, problems = _snapshot_one(
                        db, esi, character.character_id, character.name, granted=character.scopes
                    )
                except EsiRateLimited as exc:
                    report.problems.append(_rate_limited(exc))
                    return report
                except SSOError as exc:
                    report.problems.append(f"{character.name}: {exc}")
                    continue
                report.lines.append(line)
                report.problems.extend(problems)
            try:
                report.priced = goals.update_prices(db, esi)
            except EsiError as exc:
                report.problems.append(f"Market prices: {exc}")
            report.problems.extend(_refresh_signals(db, esi, datetime.now(UTC)))
            report.problems.extend(_refresh_sovereignty(db, esi, datetime.now(UTC)))
    finally:
        db.close()
    return report


def read_game_logs(config: Config, db) -> list[str]:
    """Import new mining lines from EVE's game logs, if a folder is configured.
    Done before snapshots, so the outcomes worked out after them include it."""
    if config.gamelogs_dir is None or config.mode != "local":
        return []
    if not config.gamelogs_dir.is_dir():
        return [
            f"EVE's game log folder wasn't found at {config.gamelogs_dir} "
            "(see First run in the README)."
        ]
    gamelogs.import_folder(db, config.gamelogs_dir)
    return []


def _hubs_to_scan(db, now: datetime, force: bool) -> list:
    """Hubs whose data is old: over 30 minutes, or over 5 when asked to refresh now."""
    if not force:
        return market_data.stale(db, now)
    found = []
    for hub in market.HUBS:
        at = market_data.scanned_at(db, hub)
        if at is None or now - datetime.fromisoformat(at) >= FORCE_AFTER:
            found.append(hub)
    return found


def scan_markets(
    config: Config,
    db_path: Path | str = store.DEFAULT_DB_PATH,
    force: bool = False,
    now: datetime | None = None,
) -> list[str]:
    """Scan the trade hubs whose data is old, then fetch daily volumes for items
    worth listing. One scan at a time; a second ask while one runs does nothing.
    Returns problem lines."""
    if not MARKET_LOCK.acquire(blocking=False):
        return []
    try:
        now = now or datetime.now(UTC)
        db = store.connect(db_path)
        try:
            with auth.http_client(config) as http:
                esi = EsiClient(http, db)
                problems = market_data.scan(db, esi, now, _hubs_to_scan(db, now, force))
                wanted: dict[int, list[int]] = {}
                for found in (
                    trade.listing_candidates(db, DEFAULT_TRADE_FEES),
                    trade.station_volume_candidates(db, DEFAULT_TRADE_FEES),
                ):
                    for region_id, type_ids in found.items():
                        wanted.setdefault(region_id, []).extend(type_ids)
                for region_id, type_ids in wanted.items():
                    market_data.volumes(db, esi, region_id, type_ids, now)
                return problems
        finally:
            db.close()
    finally:
        MARKET_LOCK.release()


def _rate_limited(exc: EsiRateLimited) -> str:
    return f"{exc} Try again in about {int(exc.retry_after)} seconds."


def _snapshot_one(
    db,
    esi: EsiClient,
    character_id: int,
    name: str,
    kinds: set[str] | None = None,
    granted: tuple[str, ...] | None = None,
) -> tuple[str, list[str]]:
    """Snapshot one character (every kind, or only `kinds`). Returns a summary
    line and problem lines."""
    results = snapshots.collect(db, esi, character_id, kinds, granted)
    if kinds is None or "location" in kinds or "assets" in kinds:
        structures.refresh(db, esi, character_id)
    problems = []
    if kinds is None or "killmails" in kinds:
        try:
            losses.update(db, esi, character_id)
        except EsiError as exc:
            problems.append(
                health.esi_problem(f"{name}, losses: {exc}", exc, "killmails", character_id, name)
            )
    problems.extend(_extras(db, esi, character_id, name, kinds, granted))
    contracts.sync_projects(db, character_id)  # delivered couriers close their projects
    outcomes.update(db, character_id)  # newer data may settle earlier sessions
    failed = [r for r in results if r.outcome == "failed"]
    changed = sum(r.outcome == "changed" for r in results)
    line = (
        f"{name}: {changed} changed, "
        f"{len(results) - changed - len(failed)} unchanged, {len(failed)} failed"
    )
    lines = [
        health.esi_problem(f"{name}, {r.kind}: {r.detail}", r.error, r.kind, character_id, name)
        for r in failed
    ]
    return line, [*lines, *problems]


def _extras(db, esi: EsiClient, character_id: int, name: str, kinds, granted) -> list[str]:
    """The character's corporation (after its public record) and its colonies'
    layouts (after the colony list). Returns problem lines."""
    problems = []
    if kinds is None or "public" in kinds:
        try:
            corporation.refresh(db, esi, character_id)
        except EsiError as exc:
            problems.append(
                health.esi_problem(f"{name}, corporation: {exc}", exc, "public", character_id, name)
            )
    if (kinds is None or "planets" in kinds) and (granted is None or PLANETS_SCOPE in granted):
        try:
            planets.refresh(db, esi, character_id)
        except EsiError as exc:
            problems.append(
                health.esi_problem(f"{name}, planets: {exc}", exc, "planets", character_id, name)
            )
    return problems


@_one_at_a_time
def snapshot_character(
    config: Config,
    secrets: SecretStore,
    character_id: int,
    db_path: Path | str = store.DEFAULT_DB_PATH,
) -> list[str]:
    """Snapshot one character, e.g. at the start and end of a play session.
    Returns problem lines; empty when everything was collected."""
    logged_in = {c.character_id: c for c in auth.list_characters(secrets)}
    if character_id not in logged_in:
        return ["This character is not logged in, so no snapshot was taken."]
    granted, name = logged_in[character_id].scopes, logged_in[character_id].name
    db = store.connect(db_path)
    try:
        # A character added a moment ago isn't in the database yet; its snapshots need it.
        snapshots.ensure_character(db, character_id, name)
        log_problems = read_game_logs(config, db)
        with auth.http_client(config) as client:
            esi = EsiClient(client, db, token_for=auth.AccessTokens(config, secrets, client).get)
            try:
                problems = _snapshot_one(db, esi, character_id, name, granted=granted)[1]
                return log_problems + problems
            except EsiRateLimited as exc:
                return [*log_problems, _rate_limited(exc)]
            except (SSOError, EsiError) as exc:
                return [*log_problems, f"{name}: {exc}"]
    finally:
        db.close()


@_one_at_a_time
def plan_now(
    config: Config,
    secrets: SecretStore,
    character_id: int,
    minutes: float,
    allow_lowsec: bool = False,
    allow_risky: bool = False,
    db_path: Path | str = store.DEFAULT_DB_PATH,
) -> int:
    """Build and record a plan with live market data. Returns the plan ID."""
    db = store.connect(db_path)
    try:
        with auth.http_client(config) as client:
            esi = EsiClient(client, db, token_for=auth.AccessTokens(config, secrets, client).get)
            plan = planner.build_plan(
                db, esi, character_id, minutes, allow_lowsec=allow_lowsec, allow_risky=allow_risky
            )
            plan = planner.record(
                db, plan, {"allow_lowsec": allow_lowsec, "risky": allow_risky, "source": "web"}
            )
        return plan.plan_id
    finally:
        db.close()


@_one_at_a_time
def team_plan_now(
    config: Config,
    secrets: SecretStore,
    character_ids: list[int],
    minutes: float,
    allow_lowsec: bool = False,
    allow_risky: bool = False,
    db_path: Path | str = store.DEFAULT_DB_PATH,
) -> int:
    """Build and record a plan for characters played together. Returns its ID;
    raises together.TogetherError if they can't play together."""
    db = store.connect(db_path)
    try:
        with auth.http_client(config) as client:
            esi = EsiClient(client, db, token_for=auth.AccessTokens(config, secrets, client).get)
            team = together.build(
                db, esi, character_ids, minutes, allow_lowsec=allow_lowsec, allow_risky=allow_risky
            )
            team = together.record(
                db, team, {"allow_lowsec": allow_lowsec, "risky": allow_risky, "source": "web"}
            )
        return team.team_id
    finally:
        db.close()


# --- background refresh ------------------------------------------------------

# How often each kind is fetched in the background. EVE caches most data
# anyway (wallet 2 minutes, mining ledger 10, journal and assets an hour), so
# asking more often than this gains nothing.
FAST_KINDS = frozenset({"wallet", "location", "ship"})
MEDIUM_KINDS = frozenset({"mining_ledger", "industry_jobs", "orders", "skillqueue", "contracts"})
ONLINE_FAST = timedelta(minutes=2)
ONLINE_MEDIUM = timedelta(minutes=15)
EVERYTHING = timedelta(hours=1)
ONLINE_CHECK = timedelta(minutes=5)  # how soon a character logging in is noticed
# How often a login EVE said has expired is tried again. Only logging in again brings
# it back, and that is noticed at once; this is in case EVE was wrong.
REFUSED_AGAIN = timedelta(hours=1)
FORCE_AFTER = timedelta(minutes=5)  # ESI caches market orders this long
PRICES_EVERY = timedelta(hours=6)
FREELANCE_EVERY = timedelta(minutes=30)
FREELANCE_SETTING = "freelance_checked"


def interval(kind: str, online: bool) -> timedelta:
    if kind == "online":
        return ONLINE_FAST if online else ONLINE_CHECK
    if online and kind in FAST_KINDS:
        return ONLINE_FAST
    if online and kind in MEDIUM_KINDS:
        return ONLINE_MEDIUM
    return EVERYTHING


def due_kinds(db, character_id: int, now: datetime) -> set[str]:
    """Kinds whose last check is older than their interval."""
    online = bool((snapshots.latest(db, character_id, "online") or {}).get("online"))
    checked = snapshots.last_checked(db, character_id)
    due = set()
    for kind in snapshots.KINDS:
        last = checked.get(kind.name)
        if last is None or now - datetime.fromisoformat(last) >= interval(kind.name, online):
            due.add(kind.name)
    return due


def _refused(character: auth.LoggedInCharacter, now: datetime) -> SSOError | None:
    """What EVE said about this login, while it's too soon to ask again."""
    if character.refused_at is None:
        return None
    at = datetime.fromtimestamp(character.refused_at, UTC)
    if now - at >= REFUSED_AGAIN:
        return None
    return SSOError(
        "this EVE login has expired or been revoked. Log the character in again, on the "
        f"Characters page. (EVE last said so at {at:%H:%M} UTC; it's asked once an hour.)",
        refusal=EXPIRED,
    )


@dataclass
class AutoReport:
    checked: dict[str, int] = field(default_factory=dict)  # character name -> kinds fetched
    problems: list[str] = field(default_factory=list)
    retry_after: float | None = None  # seconds, when EVE asked us to slow down
    working: set[str] = field(default_factory=set)  # health keys of what was checked and works
    asked: bool = False  # asked EVE for everything that was due


def _freelance_due(db, now: datetime) -> bool:
    row = db.execute("SELECT value FROM settings WHERE key = ?", (FREELANCE_SETTING,)).fetchone()
    return row is None or now - datetime.fromisoformat(row[0]) >= FREELANCE_EVERY


def _refresh_freelance(db, esi: EsiClient, now: datetime) -> list[str]:
    """Freelance Jobs' public listing; a problem line if ESI fails."""
    try:
        freelance.refresh(db, esi)
    except EsiError as exc:
        return [_public_problem("Freelance Jobs", exc)]
    db.execute(
        "INSERT INTO settings (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (FREELANCE_SETTING, now.isoformat(timespec="seconds")),
    )
    db.commit()
    return []


PUBLIC_DATA = (
    "Market prices",
    "Freelance Jobs",
    "Risk signals",
    "Industry cost indices",
    "Military campaigns",
    "Sovereignty",
)


def _public_problem(what: str, exc: EsiError) -> health.Problem:
    return health.esi_problem(f"{what}: {exc}", exc, what)


def _prices_due(db, now: datetime) -> bool:
    row = db.execute("SELECT MAX(fetched_at) FROM market_prices").fetchone()
    return row[0] is None or now - datetime.fromisoformat(row[0]) >= PRICES_EVERY


def _refresh_signals(db, esi: EsiClient, now: datetime) -> list[str]:
    """Kills, incursions and insurance prices; a problem line if ESI fails."""
    try:
        signals.refresh(db, esi, now)
    except EsiError as exc:
        return [_public_problem("Risk signals", exc)]
    return []


def _refresh_sovereignty(db, esi: EsiClient, now: datetime) -> list[str]:
    """Who holds each system, twice a day; a problem line if ESI fails."""
    if not sovereignty.due(db, now):
        return []
    try:
        sovereignty.refresh(db, esi, now)
    except EsiError as exc:
        return [_public_problem("Sovereignty", exc)]
    return []


def _public_due(db, now: datetime) -> bool:
    return (
        _prices_due(db, now)
        or _freelance_due(db, now)
        or signals.due(db, now)
        or industry.due(db, now)
        or campaigns.due(db, now)
        or sovereignty.due(db, now)
    )


def _refresh_public(db, esi: EsiClient, now: datetime) -> list[str]:
    """Market prices, Freelance Jobs and risk signals, each when it's due."""
    problems = []
    if _prices_due(db, now):
        try:
            goals.update_prices(db, esi)
        except EsiError as exc:
            problems.append(_public_problem("Market prices", exc))
    if _freelance_due(db, now):
        problems.extend(_refresh_freelance(db, esi, now))
    if signals.due(db, now):
        problems.extend(_refresh_signals(db, esi, now))
    if industry.due(db, now):
        try:
            industry.refresh(db, esi, now)
        except EsiError as exc:
            problems.append(_public_problem("Industry cost indices", exc))
    if campaigns.due(db, now):
        try:
            campaigns.refresh(db, esi, now)
        except EsiError as exc:
            problems.append(_public_problem("Military campaigns", exc))
    problems.extend(_refresh_sovereignty(db, esi, now))
    return problems


def _check_static_data(config: Config, db_path, now: datetime) -> list[str]:
    """Reload the static data if a newer loader needs it (from the zip already on
    disk), once a day note which build CCP has published, and load a newer one
    when it's due (by itself when not playing, or when asked on the banner)."""
    db = store.connect(db_path)
    try:
        sde.reload_if_needed(db)
        if sde.check_due(db, now):
            with auth.http_client(config) as http:
                sde.check_for_update(db, http, now)
        playing = bool(sessions.open_sessions(db))
        if sde.update_due(db, now, playing, config.auto_update_static_data):
            with auth.http_client(config) as http:
                sde.update_now(db, http, now)
    except sde.SdeError as exc:
        if exc.unreachable:
            return [health.unreachable_problem(str(exc), exc.status)]
        return [health.own_problem(str(exc), "static data")]
    finally:
        db.close()
    return []


@_one_at_a_time
def auto_refresh_once(
    config: Config,
    secrets: SecretStore,
    db_path: Path | str = store.DEFAULT_DB_PATH,
    now: datetime | None = None,
) -> AutoReport:
    """One background tick: fetch whatever is due for each logged-in character."""
    report = AutoReport()
    now = now or datetime.now(UTC)
    backup = backups.run_if_due(config.backups_dir, db_path, now)
    report.problems.extend(health.own_problem(line, "backup") for line in backup)
    report.problems.extend(_check_static_data(config, db_path, now))
    characters = auth.list_characters(secrets)
    db = store.connect(db_path)
    try:
        report.working |= {health.BACKUP, health.GAME_LOGS}  # unless there's a problem line
        if not sde.update_failed(db):  # it stays failed for hours until the next try
            report.working.add(health.STATIC_DATA)
        refreshed = _refresh_due(config, secrets, db, characters, report, now)
        report.problems.extend(send_alerts(config, secrets, db, report, now, refreshed))
    finally:
        db.close()
    return report


def _refresh_due(
    config: Config, secrets: SecretStore, db, characters: list, report: AutoReport, now: datetime
) -> bool:
    """Fetch what's due into the report. Returns whether it got through it all, so
    there may be something new to alert about."""
    if not characters:
        return False
    logs = read_game_logs(config, db)
    report.problems.extend(health.own_problem(line, "game logs") for line in logs)
    work = []
    for character in characters:
        snapshots.ensure_character(db, character.character_id, character.name)
        refused = _refused(character, now)
        if refused:  # still a problem, so it stays listed and its alert isn't repeated
            report.problems.append(
                health.login_problem(refused, character.character_id, character.name)
            )
            continue
        due = due_kinds(db, character.character_id, now)
        if due:
            work.append((character, due))
    if not work and not _public_due(db, now):
        outcomes.update(db)
        return False
    with auth.http_client(config) as client:
        esi = EsiClient(client, db, token_for=auth.AccessTokens(config, secrets, client).get)
        for character, due in work:
            character_id, name = character.character_id, character.name
            try:
                _line, problems = _snapshot_one(db, esi, character_id, name, due, character.scopes)
            except EsiRateLimited as exc:
                limited = health.esi_problem(_rate_limited(exc), exc, "", character_id, name)
                report.problems.append(limited)
                report.retry_after = exc.retry_after
                return False
            except SSOError as exc:
                report.problems.append(health.login_problem(exc, character_id, name))
                continue
            report.checked[name] = len(due)
            report.problems.extend(problems)
            report.working |= {health.data_key(character_id, k) for k in (*due, "login")}
            report.working |= {health.login_key(character_id), health.APP_REFUSED}
        report.problems.extend(_refresh_public(db, esi, now))
        report.working |= {health.data_key(None, what) for what in PUBLIC_DATA}
    report.asked = True
    outcomes.update(db)
    return True


def send_alerts(
    config: Config, secrets: SecretStore, db, report: AutoReport, now: datetime, refreshed: bool
) -> list[str]:
    """After a tick that refreshed something, the game alerts to Discord; after every
    tick, what's worth saying about the tool's health to its own address (roadmap
    7.1). Returns problem lines about sending."""
    saved = alerts.addresses(secrets)
    # Links point where the owner can open them: the hosted copy's public address.
    dashboard = config.hosted.public_origin if config.hosted else alerts.DEFAULT_DASHBOARD
    problems, undelivered = [], []
    if saved and refreshed:
        found = alerts.game_alerts(db, now)
        with auth.http_client(config) as http:  # carries the descriptive User-Agent
            problems = alerts.send(db, secrets, http, found, dashboard)[1]
        undelivered = [health.own_problem(line, "discord") for line in problems]
        report.working.add(health.DISCORD)
    # Kept even without an address, so whatever is wrong when one is set up is known.
    health.record(db, [*report.problems, *undelivered], report.working, report.asked, now)
    messages = health.messages(db, now) if "ntfy" in saved else []
    if messages:
        with auth.http_client(config) as http:
            problems += alerts.send(db, secrets, http, [m.alert for m in messages], dashboard)[1]
        health.settle(db, messages, now)
    return problems
