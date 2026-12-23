"""The tool's own health: what is wrong, and which of it is worth a message.

A background refresh ends in problem lines. Most are EVE's servers being down
for a few minutes, which nobody can do anything about, so they are sorted into:

- an outage: EVE's servers (or its login service) don't answer or fail. One
  message once it has lasted OUTAGE_AFTER, however many characters and kinds of
  data it touches, and one when it's over. Nothing during EVE's daily downtime.
- a login that expired or was revoked, or an app EVE's login service doesn't
  accept: only the owner can fix it, so it's sent at once, whatever else is down.
- one kind of data that fails every time while the rest works: sent once it has
  lasted STUCK_AFTER.
- the tool's own side (a backup, static data, a Discord delivery): sent at once.

Each is sent once while it lasts. What is wrong now is kept in health_problems,
so a restart neither repeats a message nor forgets the "working again" one.
"""

import hashlib
import json
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta

from eve_assistant import alerts
from eve_assistant.esi.client import EsiError, EsiRateLimited
from eve_assistant.esi.sso import EXPIRED, SSOError

# EVE's daily downtime starts at 11:00 UTC and is normally over well before this ends.
DOWNTIME = (time(11, 0), time(11, 30))
OUTAGE_AFTER = timedelta(minutes=30)
# An outage is over once nothing has failed for this long. With everyone offline a
# refresh asks EVE something every 5 minutes, so one lucky answer doesn't end it.
CALM_AFTER = timedelta(minutes=10)
# Most data is read once an hour, so this is three failures in a row.
STUCK_AFTER = timedelta(hours=2)
STUCK_TRIES = 3
# An unreported outage with nothing known for this long (the tool was off) starts afresh.
FORGET_AFTER = timedelta(hours=1)
# A "working again" that couldn't be delivered for this long is no longer news.
STALE_AFTER = timedelta(days=1)
LISTED = 8  # how many stuck kinds of data one message names

OUTAGE = "outage"
DISCORD = "app:discord"
BACKUP, STATIC_DATA, GAME_LOGS = "app:backup", "app:static data", "app:game logs"
APP_REFUSED = "login:app"
NO_ANSWER = "no connection"
SLOW_DOWN = "rate limit"
REFUSED_ACCESS = ("401", "403")
WORDS = {"public": "public record", "online": "online status"}  # the rest read well as they are


class Problem(str):
    """A problem line, shown as it is, that also says what it's about.

    It stays a plain string wherever problems are listed. key names what failed
    (empty when the failure says nothing about one thing, such as a rate limit)."""

    key: str
    what: str
    who: str  # the character's name, or ""
    cause: str  # "esi:503", "login:no connection"
    outage: bool

    def __new__(
        cls,
        text: str,
        key: str = "",
        what: str = "",
        who: str = "",
        cause: str = "",
        outage: bool = False,
    ) -> "Problem":
        line = super().__new__(cls, text)
        line.key, line.what, line.who, line.cause, line.outage = key, what, who, cause, outage
        return line


def login_key(character_id: int) -> str:
    return f"login:{character_id}"


def data_key(character_id: int | None, kind: str) -> str:
    return f"data:{character_id or 'public'}:{kind}"


def _cause(service: str, status: int | None) -> str:
    return f"{service}:{status or NO_ANSWER}"


def esi_problem(
    text: str, error: EsiError, kind: str, character_id: int | None = None, who: str = ""
) -> Problem:
    """ESI failing to give one kind of data (a character's, or public)."""
    if isinstance(error, EsiRateLimited):
        return Problem(text, who=who, cause=f"esi:{SLOW_DOWN}", outage=True)
    # Without a status there was no answer at all.
    outage = error.status is None or error.status >= 500
    what = WORDS.get(kind, kind.replace("_", " ").lower())
    return Problem(
        text, data_key(character_id, kind), what, who, _cause("esi", error.status), outage
    )


def login_problem(error: SSOError, character_id: int, who: str) -> Problem:
    text = f"{who}: {error}"
    if error.outage:
        return Problem(text, who=who, cause=_cause("login", error.status), outage=True)
    if error.refusal == EXPIRED:
        return Problem(text, login_key(character_id), "login", who)
    if error.refusal:
        return Problem(text, APP_REFUSED, "app", cause=f"login:{error.refusal}")
    return Problem(text, data_key(character_id, "login"), "login", who, "login:not accepted")


def unreachable_problem(text: str, status: int | None) -> Problem:
    """CCP's static-data server not answering: an outage too."""
    return Problem(text, cause=_cause("static data", status), outage=True)


def own_problem(text: str, what: str) -> Problem:
    """Something on the tool's own side; the line itself is what to say about it."""
    return Problem(text, f"app:{what}", text)


# --- what is wrong now -------------------------------------------------------


@dataclass(frozen=True)
class _Row:
    key: str
    kind: str
    what: str
    characters: tuple[str, ...]
    causes: tuple[str, ...]
    since: datetime
    last_failed: datetime
    tries: int
    reported: bool

    @property
    def lasted(self) -> timedelta:
        return self.last_failed - self.since


def _row(record: sqlite3.Row) -> _Row:
    kept = dict(record)
    return _Row(
        kept["key"],
        kept["kind"],
        kept["what"],
        tuple(json.loads(kept["characters"])),
        tuple(json.loads(kept["causes"])),
        datetime.fromisoformat(kept["since"]),
        datetime.fromisoformat(kept["last_failed"]),
        kept["tries"],
        kept["reported_at"] is not None,
    )


def _get(db: sqlite3.Connection, key: str) -> _Row | None:
    found = db.execute("SELECT * FROM health_problems WHERE key = ?", (key,)).fetchone()
    return _row(found) if found else None


def _delete(db: sqlite3.Connection, keys: Iterable[str]) -> None:
    db.executemany("DELETE FROM health_problems WHERE key = ?", [(key,) for key in keys])


def _stamp(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="seconds")


def _failed(
    db: sqlite3.Connection, key: str, what: str, problems: list[Problem], now: datetime
) -> None:
    """Note that something failed: a new problem, or one that goes on."""
    before = _get(db, key)
    who = {p.who for p in problems if p.who} | set(before.characters if before else ())
    causes = {p.cause for p in problems if p.cause} | set(before.causes if before else ())
    db.execute(
        "INSERT INTO health_problems "
        "(key, kind, what, characters, causes, since, last_failed, tries) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, 1) ON CONFLICT(key) DO UPDATE SET what = excluded.what, "
        "characters = excluded.characters, causes = excluded.causes, "
        "last_failed = excluded.last_failed, tries = tries + 1",
        (
            key,
            key.partition(":")[0],
            what,
            json.dumps(sorted(who)),
            json.dumps(sorted(causes)),
            _stamp(now),
            _stamp(now),
        ),
    )


def _calm(db: sqlite3.Connection, now: datetime) -> None:
    """EVE answered and nothing failed: the outage is over if that has lasted. A
    reported one leaves a "working again" owed until it's sent."""
    outage = _get(db, OUTAGE)
    if outage is None or now - outage.last_failed < CALM_AFTER:
        return
    # Asking sent_alerts too covers a stop between sending the message and noting it.
    if outage.reported or alerts.was_sent(db, _outage_message(outage).alert.key):
        db.execute(
            "UPDATE health_problems SET key = ?, kind = 'recovered', reported_at = NULL "
            "WHERE key = ?",
            (f"recovered:{_stamp(outage.since)}", OUTAGE),
        )
    else:
        _delete(db, [OUTAGE])


def record(
    db: sqlite3.Connection, problems: list[str], working: set[str], asked: bool, now: datetime
) -> None:
    """Keep what one background refresh found. working: keys of what it checked
    and got; asked: whether it asked EVE anything."""
    found = [p for p in problems if isinstance(p, Problem)]
    failing: dict[str, list[Problem]] = {}
    for problem in found:
        if problem.key:
            failing.setdefault(problem.key, []).append(problem)
    for key, lines in failing.items():
        _failed(db, key, lines[0].what, lines, now)
    _delete(db, working - failing.keys())

    outages = [p for p in found if p.outage]
    if outages:
        before = _get(db, OUTAGE)
        if before and not before.reported and now - before.last_failed > FORGET_AFTER:
            _delete(db, [OUTAGE])
        _failed(db, OUTAGE, "EVE's servers", outages, now)
    elif asked:
        _calm(db, now)
    db.execute(
        "DELETE FROM health_problems WHERE kind = 'recovered' AND last_failed < ?",
        (_stamp(now - STALE_AFTER),),
    )
    db.commit()


# --- what to say about it ----------------------------------------------------


@dataclass(frozen=True)
class Message:
    alert: alerts.Alert
    keys: tuple[str, ...]  # the problems it reports


def _listed(items: Iterable[str]) -> str:
    """ "A", "A and B", "A, B and C"."""
    items = list(items)
    return " and ".join([", ".join(items[:-1]), items[-1]] if len(items) > 1 else items)


def _count(number: int, what: str) -> str:
    """ "1 hour", "2 hours"."""
    return f"{number} {what}" if number == 1 else f"{number} {what}s"


def _duration(length: timedelta) -> str:
    """ "35 minutes", "1 hour 10 minutes", "2 days 3 hours"."""
    minutes = max(1, round(length.total_seconds() / 60))
    days, rest = divmod(minutes, 24 * 60)
    parts = [(days, "day"), (rest // 60, "hour"), (rest % 60, "minute")]
    said = [_count(number, unit) for number, unit in parts if number]
    return " ".join(said[:2])


def _codes(causes: Iterable[str]) -> list[str]:
    """What went wrong, without which service it was: numbers first."""
    return sorted({c.partition(":")[2] for c in causes}, key=lambda c: (not c.isdigit(), c))


def _servers(row: _Row) -> str:
    only_login = {c.partition(":")[0] for c in row.causes} == {"login"}
    return "EVE's login service" if only_login else "EVE's servers"


def _verb(row: _Row) -> str:
    return "has" if _servers(row) == "EVE's login service" else "have"


def _outage_text(row: _Row) -> str:
    codes = _codes(row.causes)
    numbers = "/".join(c for c in codes if c.isdigit())
    why = ", ".join([*([numbers] if numbers else []), *(c for c in codes if not c.isdigit())])
    affected = "Only public data, such as prices, is affected."
    if row.characters:
        affected = f"{_count(len(row.characters), 'character')} affected."
    # Nothing answering at all could just as well be this end.
    hint = " Either they're down or this server's internet is." if codes == [NO_ANSWER] else ""
    return (
        f"{_servers(row)} {_verb(row)} been failing for {_duration(row.lasted)} ({why}).{hint} "
        f"{affected} Nothing to do: the app keeps retrying."
    )


def _recovered_text(row: _Row) -> str:
    be = "is" if _verb(row) == "has" else "are"
    return f"{_servers(row)} {be} working again, after failing for {_duration(row.lasted)}."


def _expired_text(rows: list[_Row]) -> str:
    names = [name for row in rows for name in row.characters]
    if len(names) == 1:
        return (
            f"{names[0]}'s EVE login has expired or been revoked, so nothing new is read for "
            f"this character. Log {names[0]} in again: Add a character, on the Characters page."
        )
    return (
        f"The EVE logins of {_listed(names)} have expired or been revoked, so nothing new is "
        "read for them. Log each in again: Add a character, on the Characters page."
    )


def _refused_text(row: _Row) -> str:
    return (
        f"EVE's login service doesn't accept this app ({', '.join(_codes(row.causes))}), so no "
        "character can be updated. Check the application at developers.eveonline.com and the "
        "client ID in the app's settings file."
    )


def _access_refused(row: _Row) -> bool:
    return bool(row.characters) and any(c in REFUSED_ACCESS for c in _codes(row.causes))


def _stuck_text(rows: list[_Row]) -> str:
    items = [
        f"{f"{row.characters[0]}'s " if row.characters else ''}{row.what} "
        f"({', '.join(_codes(row.causes))})"
        for row in rows
    ]
    more = [f"{len(items) - LISTED} more"] if len(items) > LISTED else []
    text = (
        f"EVE has failed to send some data for {_duration(min(r.lasted for r in rows))}, though "
        f"the rest works: {_listed(items[:LISTED] + more)}."
    )
    refused = sorted({row.characters[0] for row in rows if _access_refused(row)})
    if refused:
        text += (
            f" EVE refused access to some of it: logging {_listed(refused)} in again "
            "(Characters page) may fix that."
        )
    return text


def _message(name: str, rows: list[_Row], text: str, path: str = "", priority: str = "") -> Message:
    """One message about these problems. Its key is theirs and when they began, so
    the same problems are never sent twice, even if noting that they were is lost."""
    keys = tuple(row.key for row in rows)
    digest = hashlib.sha256("\n".join(keys).encode()).hexdigest()[:16]
    began = min(row.since for row in rows)
    return Message(
        alerts.Alert(
            f"health:{name}:{_stamp(began)}:{digest}", "ntfy", text, path or "/today", priority
        ),
        keys,
    )


def _outage_message(outage: _Row) -> Message:
    return _message(OUTAGE, [outage], _outage_text(outage))


def _stuck(row: _Row, during_outage: bool) -> bool:
    """Whether one kind of data keeps failing by itself. In an outage only what EVE
    answered with a refusal counts: the rest fails with everything else."""
    refused = all(c.startswith("4") for c in _codes(row.causes))
    return row.tries >= STUCK_TRIES and row.lasted >= STUCK_AFTER and (refused or not during_outage)


def _in_downtime(now: datetime) -> bool:
    return DOWNTIME[0] <= now.astimezone(UTC).time() < DOWNTIME[1]


def _login_messages(rows: list[_Row]) -> list[Message]:
    """What only the owner can fix: the app refused, and every expired login in one."""
    found = [
        _message("app-refused", [row], _refused_text(row), "/settings", "high")
        for row in rows
        if row.key == APP_REFUSED
    ]
    expired = [row for row in rows if row.key != APP_REFUSED]
    if expired:
        found.append(_message("login", expired, _expired_text(expired), "/characters", "high"))
    return found


def _own_messages(rows: list[_Row]) -> list[Message]:
    """The tool's own side. A delivery is tried again a minute later, so only one
    that failed twice is worth a message."""
    return [
        _message(row.key, [row], row.what, "/settings")
        for row in rows
        if row.key != DISCORD or row.tries > 1
    ]


def messages(db: sqlite3.Connection, now: datetime) -> list[Message]:
    """What's worth telling the owner now and hasn't been. Call it after record."""
    rows = [_row(r) for r in db.execute("SELECT * FROM health_problems ORDER BY key")]
    just_failed = datetime.fromisoformat(_stamp(now))
    by_kind: dict[str, list[_Row]] = {}
    for row in rows:
        if not row.reported:
            by_kind.setdefault(row.kind, []).append(row)
    outage = next((r for r in rows if r.key == OUTAGE), None)
    long_outage = outage is not None and outage.lasted >= OUTAGE_AFTER

    found = _login_messages([r for r in by_kind.get("login", []) if r.last_failed == just_failed])
    found += _own_messages(by_kind.get("app", []))
    for row in by_kind.get("recovered", []):
        found.append(_message("recovered", [row], _recovered_text(row)))
    if _in_downtime(now):
        return found
    if long_outage and not outage.reported and outage.last_failed == just_failed:
        found.append(_outage_message(outage))
    stuck = [
        r
        for r in by_kind.get("data", [])
        if r.last_failed == just_failed and _stuck(r, long_outage)
    ]
    if stuck:
        priority = "high" if any(_access_refused(r) for r in stuck) else ""
        found.append(_message("data", stuck, _stuck_text(stuck), "/characters", priority))
    return found


def settle(db: sqlite3.Connection, tried: list[Message], now: datetime) -> None:
    """Mark the problems whose message was sent; an unsent one is tried again."""
    for message in tried:
        if not alerts.was_sent(db, message.alert.key):
            continue
        for key in message.keys:
            if key.startswith("recovered:"):
                _delete(db, [key])
            else:
                db.execute(
                    "UPDATE health_problems SET reported_at = ? WHERE key = ?", (_stamp(now), key)
                )
    db.commit()
