"""Health alerts (design 4.7): the real background refresh against a pretend EVE,
minute by minute, and what reaches the health address and Discord."""

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest

from eve_assistant import health, refresh, sde, snapshots, store
from eve_assistant.config import Config
from eve_assistant.esi import SCOPES, sso
from eve_assistant.esi.client import EsiClient, EsiError
from eve_assistant.secrets_store import MemoryStore

HEALTH = "http://relay.example/eve"
WEBHOOK = "https://discord.com/api/webhooks/1/abc"
NAMES = {1: "Ana", 2: "Ben", 3: "Cat", 4: "Dov"}
EVENING = datetime(2026, 12, 22, 17, 0, tzinfo=UTC)
MORNING = datetime(2026, 12, 22, 10, 40, tzinfo=UTC)
OBJECTS = {"skills", "attributes", "clones", "location", "ship", "online"}
OK = httpx.Response(200)


def minutes(count):
    return timedelta(minutes=count)


class World:
    """EVE, its login service, the health relay and Discord, on one clock. `esi`,
    `login`, `relay` and `discord` say how each answers (None: normally)."""

    def __init__(self, tmp_path, monkeypatch, start, names=NAMES):
        self.now, self.path = start, tmp_path / "health.sqlite3"
        self.esi = self.login = self.relay = self.discord = lambda _request: None
        self.data = {}  # ESI kind -> what it answers
        self.sent, self.game = [], []  # messages that arrived: health, Discord
        self.asked = []  # when Ana's login was tried
        self.secrets = MemoryStore({"characters": {
            str(i): {"name": n, "refresh_token": f"r{i}", "scopes": list(SCOPES), "added_at": 0}
            for i, n in names.items()
        }})  # fmt: skip
        self.config = Config("app", "http://localhost", None, "local", backups_dir=tmp_path / "b")
        monkeypatch.setenv("EVE_ASSISTANT_NTFY_URL", HEALTH)
        monkeypatch.setenv("EVE_ASSISTANT_DISCORD_WEBHOOK", WEBHOOK)
        monkeypatch.setattr(refresh.auth, "http_client", lambda _c: httpx.Client(
            transport=httpx.MockTransport(self.answer)))  # fmt: skip
        monkeypatch.setattr(snapshots, "utc_now", lambda: self.now.isoformat(timespec="seconds"))
        monkeypatch.setattr(refresh, "EsiClient", lambda http, db, **kw: EsiClient(
            http, db, clock=self.now.timestamp, **kw))  # fmt: skip
        monkeypatch.setattr(sso, "verify_access_token", lambda token, *_a: SimpleNamespace(
            character_id=int(token), scopes=SCOPES))  # fmt: skip
        clock = SimpleNamespace(time=lambda: self.now.timestamp())
        monkeypatch.setattr(refresh.auth, "time", clock)
        monkeypatch.setattr(sso, "time", clock)
        monkeypatch.setattr(refresh, "_public_due", lambda *_a: self.public)
        monkeypatch.setattr(refresh, "_refresh_public", self.read_public)
        monkeypatch.setattr(refresh.backups, "run_if_due", lambda *_a: list(self.backup))
        self.public, self.backup = False, []
        store.connect(self.path).close()  # migrated once; every tick still opens it afresh
        monkeypatch.setattr(store, "connect", self.open)

    @staticmethod
    def open(path):
        """store.connect without checking the migrations again or waiting for the disk:
        a test is hours of ticks."""
        db = sqlite3.connect(path)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA synchronous = OFF")
        store.attach_market(db, path)
        db.execute("PRAGMA market.synchronous = OFF")
        return db

    def read_public(self, _db, esi, _now):
        try:
            if self.public:
                esi.get("/markets/prices")
        except EsiError as exc:
            return [refresh._public_problem("Market prices", exc)]
        return []

    def answer(self, request):
        url = str(request.url)
        if url == HEALTH:
            answer = self.relay(request) or OK
            if answer.is_success:
                self.sent.append((request.content.decode(), dict(request.headers)))
            return answer
        if url == WEBHOOK:
            answer = self.discord(request) or OK
            if answer.is_success:
                self.game.append(json.loads(request.content)["content"])
            return answer
        if request.url.host == "login.eveonline.com":
            if "refresh_token=r1" in request.content.decode():
                self.asked.append(self.now)
            refused = self.login(request)
            if refused is not None:
                return refused
            token = httpx.QueryParams(request.content.decode()).get("refresh_token", "r0")
            return httpx.Response(200, json={
                "access_token": token[1:], "refresh_token": token, "expires_in": 1200, "keys": []
            })  # fmt: skip
        refused = self.esi(request)
        if refused is not None:
            return refused
        kind = request.url.path.rstrip("/").rpartition("/")[2]
        empty = {} if kind in OBJECTS or kind.isdigit() else []
        return httpx.Response(200, json=self.data.get(kind, empty))

    def log_in_again(self, character_id=1):
        """As finishing a login does: a new entry in place of the old one."""
        self.secrets.data["characters"][str(character_id)] = {
            "name": NAMES[character_id],
            "refresh_token": f"r{character_id}",
            "scopes": list(SCOPES),
            "added_at": self.now.timestamp(),
        }

    def tick(self):
        report = refresh.auto_refresh_once(self.config, self.secrets, self.path, self.now)
        self.now += minutes(1)
        return report

    def run(self, count):
        for _ in range(count):
            self.tick()

    def texts(self):
        return [text for text, _headers in self.sent]

    def problems(self):
        db = store.connect(self.path)
        try:
            return {r["key"]: dict(r) for r in db.execute("SELECT * FROM health_problems")}
        finally:
            db.close()


@pytest.fixture
def world(tmp_path, monkeypatch):
    def make(start=EVENING, names=NAMES):
        found = World(tmp_path, monkeypatch, start, names)
        found.data["skillqueue"] = [{"skill_id": 1, "queue_position": 0}]  # no "queue empty"
        return found

    return make


def failing(*statuses):
    """Answers with these errors in turn."""
    count = iter(range(10**9))
    return lambda _request: httpx.Response(statuses[next(count) % len(statuses)])


def well(_request):
    return None


def refused(request, who="r1", error="invalid_grant", status=400):
    if who in request.content.decode():
        return httpx.Response(status, json={"error": error})
    return None


# --- outages -----------------------------------------------------------------


def test_the_daily_downtime_sends_nothing(world):
    eve = world(MORNING)
    eve.run(20)  # until 11:00
    eve.esi, eve.login = failing(502, 503, 504), failing(502)
    eve.run(18)
    eve.esi = eve.login = well
    eve.run(70)
    assert eve.sent == []
    assert eve.problems() == {}


def test_a_downtime_that_runs_long_is_one_message_and_one_recovery(world):
    eve = world(MORNING)
    eve.run(20)
    eve.esi = failing(503)
    eve.run(30)
    assert eve.sent == []  # still 11:29
    eve.run(50)
    assert len(eve.sent) == 1
    eve.esi = well
    eve.run(70)
    first, second = eve.texts()
    assert first.startswith("EVE's servers have been failing for 3")
    assert "(503). 4 characters affected. Nothing to do: the app keeps retrying." in first
    assert second.startswith("EVE's servers are working again, after failing for 1 hour ")


def test_an_outage_already_under_way_at_downtime_waits_until_after_it(world):
    eve = world(MORNING)
    eve.esi = failing(503)
    eve.run(49)  # 10:40 to 11:28
    assert eve.sent == []
    eve.run(8)
    assert len(eve.sent) == 1


def test_a_70_minute_outage_is_one_message_and_one_recovery(world):
    eve = world()
    eve.run(35)  # a check is due, so it is seen as it starts
    eve.esi, eve.login = failing(503, 504), failing(504)
    eve.run(71)
    eve.esi = eve.login = well
    eve.run(70)
    assert len(eve.sent) == 2
    (first, headers), (second, later_headers) = eve.sent
    assert first == (
        "EVE's login service has been failing for 30 minutes (504). 4 characters affected. "
        "Nothing to do: the app keeps retrying."
    )
    assert second == "EVE's login service is working again, after failing for 1 hour 10 minutes."
    for sent in (headers, later_headers):
        assert sent["title"] == "EVE Assistant"
        assert sent["click"] == "http://127.0.0.1:8700/today"
        assert "priority" not in sent


def test_an_outage_that_comes_and_goes_is_still_one_outage(world):
    eve = world()
    for _ in range(9):  # 6 bad minutes, then 6 good ones
        eve.esi = failing(504)
        eve.run(6)
        eve.esi = well
        eve.run(6)
    eve.run(20)
    assert [text.partition(" for ")[0] for text in eve.texts()] == [
        "EVE's servers have been failing",
        "EVE's servers are working again, after failing",
    ]


def test_short_failures_send_nothing(world):
    eve = world()
    eve.run(3)
    eve.esi = failing(504)
    eve.run(5)  # a five-minute blip
    eve.esi = well
    eve.run(30)
    eve.login = failing(504)
    eve.run(1)  # one bad answer from the login service
    eve.login = well
    eve.run(90)
    assert eve.sent == []
    assert eve.problems() == {}


def test_blips_dont_add_up(world):
    eve = world()
    for _ in range(4):
        eve.esi = failing(504)
        eve.run(2)
        eve.esi = well
        eve.run(43)
    assert eve.sent == []


def test_hours_of_outage_are_still_two_messages(world):
    """Data read hourly has by then failed several times: that isn't news of its own."""
    eve = world()
    eve.esi = failing(503)
    eve.run(200)
    eve.esi = well
    eve.run(70)
    assert ["failing for" in t for t in eve.texts()] == [True, True]
    assert "working again" in eve.texts()[1]
    assert eve.problems() == {}


def test_a_restart_in_an_outage_neither_repeats_nor_forgets(world):
    # Every tick opens the database afresh, so what a restart changes is the gap.
    eve = world()
    eve.esi = failing(503)
    eve.run(40)
    assert len(eve.sent) == 1
    eve.now += minutes(25)  # off for a while
    eve.run(20)
    assert len(eve.sent) == 1
    eve.now += minutes(15)
    eve.esi = well
    eve.run(20)
    assert len(eve.sent) == 2
    assert "working again" in eve.texts()[1]


def test_stopping_between_sending_and_noting_it_keeps_the_recovery(world, monkeypatch):
    eve = world()
    eve.esi = failing(503)
    with monkeypatch.context() as stopped:
        stopped.setattr(health, "settle", lambda *_a: None)
        eve.run(34)
        assert len(eve.sent) == 1  # sent_alerts knows it went
    eve.esi = well
    eve.run(20)
    assert "working again" in eve.texts()[1]
    assert len(eve.sent) == 2


def test_time_with_the_tool_off_isnt_counted_as_failing(world):
    eve = world()
    eve.esi = failing(503)
    eve.run(5)
    eve.now += timedelta(hours=9)
    eve.run(5)
    assert eve.sent == []


def test_a_recovery_that_couldnt_be_delivered_is_tried_again(world):
    eve = world()
    eve.esi = failing(503)
    eve.run(40)
    eve.esi, eve.relay = well, failing(500)
    eve.run(20)
    assert len(eve.sent) == 1
    eve.relay = well
    eve.run(3)
    assert "working again" in eve.texts()[1]
    assert len(eve.sent) == 2


def test_no_answer_at_all_could_be_this_end(world):
    eve = world()

    def unreachable(request):
        raise httpx.ConnectError("no route", request=request)

    eve.esi = eve.login = unreachable
    eve.run(35)
    assert len(eve.sent) == 1
    assert "(no connection). Either they're down or this server's internet is." in eve.texts()[0]


def test_only_public_data_failing_says_so(world):
    eve = world()
    eve.public = True
    eve.esi = lambda r: httpx.Response(500) if "/markets/" in r.url.path else None
    eve.run(35)
    assert len(eve.sent) == 1
    assert "(500). Only public data, such as prices, is affected." in eve.texts()[0]


def test_a_rate_limit_that_lasts_is_told_and_a_short_one_isnt(world):
    eve = world()
    eve.esi = lambda _r: httpx.Response(429, headers={"Retry-After": "60"})
    eve.run(10)
    assert eve.sent == []
    eve.run(25)
    assert len(eve.sent) == 1
    assert "(rate limit)" in eve.texts()[0]


# --- what the owner has to do ------------------------------------------------


def test_an_expired_login_is_one_prompt_message_even_in_an_outage(world):
    eve = world()
    eve.run(3)
    eve.esi = lambda r: None if r.headers.get("authorization") == "Bearer 1" else failing(503)(r)
    eve.login = refused
    eve.run(6)
    assert len(eve.sent) == 1
    text, headers = eve.sent[0]
    assert text.startswith("Ana's EVE login has expired or been revoked")
    assert "Log Ana in again" in text
    assert headers["priority"] == "high"
    assert headers["click"].endswith("/characters")
    eve.run(170)  # hours later: only the outage is new
    assert [t.partition(" ")[0] for t in eve.texts()] == ["Ana's", "EVE's"]


def test_an_expired_login_in_the_downtime_isnt_held_back(world):
    eve = world(MORNING + minutes(25))
    eve.login = refused
    eve.run(3)
    assert len(eve.sent) == 1


def test_logging_in_again_ends_it_so_a_later_expiry_is_told(world):
    eve = world()
    eve.login = refused
    eve.run(5)
    eve.login = well
    eve.log_in_again()
    eve.run(5)
    assert eve.problems() == {}
    eve.login = refused
    eve.run(10)
    assert len(eve.sent) == 2


def test_an_expired_login_is_tried_hourly_and_stays_listed(world):
    eve = world(names={1: "Ana", 2: "Ben"})
    eve.login = refused
    listed = [any(p.startswith("Ana: ") for p in eve.tick().problems) for _ in range(150)]
    assert all(listed)
    assert eve.asked == [EVENING, EVENING + minutes(60), EVENING + minutes(120)]
    assert len(eve.sent) == 1
    assert eve.problems().keys() == {"login:1"}  # Ben is still read


def test_logging_in_again_is_noticed_at_once(world):
    eve = world(names={1: "Ana"})
    eve.login = refused
    eve.run(10)
    eve.login = well
    eve.log_in_again()
    assert eve.tick().problems == []
    assert eve.asked[-1] == EVENING + minutes(10)
    assert eve.problems() == {}
    assert len(eve.sent) == 1


def test_an_expired_login_found_by_a_button_is_still_told(world):
    """The Refresh button finds it first, so the background doesn't ask again yet."""
    eve = world(names={1: "Ana"})
    eve.login = refused
    refresh.refresh_all(eve.config, eve.secrets, eve.path)
    assert eve.sent == []
    eve.run(5)
    assert len(eve.asked) == 1
    assert len(eve.sent) == 1
    refresh.refresh_all(eve.config, eve.secrets, eve.path)
    assert len(eve.asked) == 2  # a person asking is always tried


def test_an_expired_login_is_told_once_the_relay_is_back(world):
    eve = world(names={1: "Ana"})
    eve.login, eve.relay = refused, failing(502)
    eve.run(20)
    assert eve.sent == []
    eve.relay = well
    eve.run(100)
    assert len(eve.sent) == 1


def test_a_login_service_outage_doesnt_repeat_an_expired_login(world):
    eve = world()
    eve.login = refused
    eve.run(50)
    eve.login = failing(503)  # down when the hour is up
    eve.run(60)
    eve.login = refused
    eve.run(90)
    assert [t.partition(" ")[0] for t in eve.texts()] == ["Ana's", "EVE's", "EVE's"]
    assert eve.problems().keys() == {"login:1"}


def test_logins_that_expire_together_are_one_message(world):
    eve = world()
    eve.login = lambda r: refused(r, "refresh_token")
    eve.run(90)
    assert len(eve.sent) == 1
    assert eve.texts()[0].startswith("The EVE logins of Ana, Ben, Cat and Dov have expired")


def test_an_app_eve_doesnt_accept_is_one_message(world):
    eve = world()
    eve.login = lambda r: refused(r, "refresh_token", "invalid_client", 401)
    eve.run(90)
    assert len(eve.sent) == 1
    assert "doesn't accept this app (invalid_client)" in eve.texts()[0]
    assert eve.sent[0][1]["priority"] == "high"


@pytest.mark.parametrize(
    "answer, outage, refusal",
    [
        (httpx.Response(400, json={"error": "invalid_grant"}), False, "invalid_grant"),
        (httpx.Response(401, json={"error": "invalid_client"}), False, "invalid_client"),
        (httpx.Response(400, text="<html>Bad Request</html>"), True, ""),
        (httpx.Response(404), True, ""),
        (httpx.Response(429), True, ""),
        (httpx.Response(503, json={"error": "invalid_grant"}), True, ""),
    ],
)
def test_the_login_service_failing_is_told_from_it_saying_no(answer, outage, refusal):
    http = httpx.Client(transport=httpx.MockTransport(lambda _r: answer))
    with http, pytest.raises(sso.SSOError) as error:
        sso.refresh(http, "app", "token")
    assert (error.value.outage, error.value.refusal) == (outage, refusal)
    assert error.value.status == answer.status_code


def test_unreachable_signing_keys_are_an_outage():
    http = httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(502)))
    with http, pytest.raises(sso.SSOError) as error:
        sso.fetch_jwks(http)
    assert (error.value.outage, error.value.status) == (True, 502)


# --- one kind of data --------------------------------------------------------


def test_one_kind_of_data_failing_for_hours_is_told_once(world):
    eve = world()
    eve.esi = lambda r: httpx.Response(504) if r.url.path.endswith("/2/assets") else None
    eve.run(115)
    assert eve.sent == []
    eve.run(200)
    assert len(eve.sent) == 1
    assert eve.texts()[0] == (
        "EVE has failed to send some data for 2 hours, though the rest works: Ben's assets (504)."
    )
    eve.esi = well
    eve.run(70)
    assert len(eve.sent) == 1
    assert eve.problems() == {}


def test_refused_data_names_who_to_log_in_even_in_an_outage(world):
    eve = world()

    def esi(request):
        if request.url.path.endswith("/3/wallet"):
            return httpx.Response(403)
        return httpx.Response(503) if request.url.path.endswith("/online") else None

    eve.esi = esi
    eve.run(130)
    outage, stuck = eve.sent
    assert outage[0].startswith("EVE's servers have been failing for 30 minutes")
    assert "Cat's wallet (403)" in stuck[0]
    assert "logging Cat in again (Characters page) may fix that" in stuck[0]
    assert "online" not in stuck[0]  # part of the outage
    assert stuck[1]["priority"] == "high"


# --- the tool's own side -----------------------------------------------------


def test_a_failed_backup_is_told_once_while_it_lasts_downtime_or_not(world):
    eve = world(MORNING + minutes(25))
    eve.backup = ["Daily backup failed: disk full"]
    eve.run(120)
    assert eve.texts() == ["Daily backup failed: disk full"]
    eve.backup = []
    eve.run(2)
    eve.backup = ["Daily backup failed: disk full"]
    eve.run(2)
    assert len(eve.sent) == 2


def test_a_failed_backup_is_told_with_nobody_logged_in(world):
    eve = world(names={})
    eve.backup = ["Daily backup failed: disk full"]
    eve.run(3)
    assert len(eve.sent) == 1


@pytest.mark.real_static_data_check
def test_static_data_that_wont_load_is_told_once_until_it_does(world, monkeypatch):
    # The next try is hours away; until then nothing fails, but it's still wrong.
    eve = world()

    def load(*_args, **_kwargs):
        if broken:
            raise sde.SdeError("The download is damaged.")
        return sde.SdeBuild(1, "x"), True

    broken = True
    monkeypatch.setattr(sde, "latest_build", lambda _http: sde.SdeBuild(1, "x"))
    monkeypatch.setattr(sde, "update", load)
    monkeypatch.setattr(sde, "datetime", SimpleNamespace(
        now=lambda _tz: eve.now, fromisoformat=datetime.fromisoformat))  # fmt: skip
    eve.run(40)
    assert len(eve.sent) == 1
    assert eve.texts()[0].startswith("Static data update failed: The download is damaged.")
    eve.now += timedelta(hours=6)
    eve.run(3)  # tried again, failed again: the same problem
    assert len(eve.sent) == 1
    broken = False
    eve.now += timedelta(hours=6)
    eve.run(2)
    assert "app:static data" not in eve.problems()


@pytest.mark.real_static_data_check
def test_the_static_data_check_not_answering_is_an_outage(world):
    eve = world()
    eve.config = Config("app", "http://localhost", None, "local", auto_update_static_data=False)
    eve.esi = lambda r: httpx.Response(503) if "static-data" in str(r.url) else None
    eve.run(20)
    assert eve.sent == []
    eve.run(15)
    assert len(eve.sent) == 1
    assert "(503)" in eve.texts()[0]


def test_a_failed_discord_delivery_is_told_if_it_fails_again(world):
    eve = world(names={1: "Ana"})
    eve.data["skillqueue"] = []  # an in-game alert to send
    eve.discord = failing(500)
    eve.run(1)
    eve.discord = well
    eve.run(10)
    assert len(eve.game) == 1  # one bad answer: delivered next time, nothing said
    assert eve.sent == []

    eve.data["jobs"] = [{"job_id": 5, "status": "active", "end_date": "2026-12-22T17:00:00Z"}]
    eve.discord = failing(500)
    eve.run(130)
    assert eve.texts() == ["Alert to Discord failed: HTTPStatusError"]


# --- everything around it ----------------------------------------------------


def test_in_game_alerts_are_as_they_were(world):
    """The same Discord messages, whatever the servers are doing."""
    eve = world(MORNING)
    eve.data["jobs"] = [{"job_id": 5, "status": "active", "end_date": "2026-12-22T11:05:00Z"}]
    eve.data["skillqueue"] = []
    eve.run(20)
    link = "\n<http://127.0.0.1:8700/skills>"
    assert eve.game == [f"{n}: the skill queue is empty.{link}" for n in NAMES.values()]
    eve.esi = failing(503)
    eve.run(20)  # the job finishes in the downtime
    assert eve.game[4:] == [  # one job, seen once
        "Ana: an industry job has finished. Deliver it in game.\n<http://127.0.0.1:8700/today>"
    ]
    assert eve.sent == []


def test_without_a_health_address_nothing_is_sent_but_the_state_is_kept(world, monkeypatch):
    eve = world()
    monkeypatch.delenv("EVE_ASSISTANT_NTFY_URL")
    eve.esi = failing(503)
    eve.run(40)
    assert eve.sent == []
    assert eve.problems()["outage"]["reported_at"] is None
    monkeypatch.setenv("EVE_ASSISTANT_NTFY_URL", HEALTH)  # switched back on, still failing
    eve.run(6)
    assert len(eve.sent) == 1


def test_an_outage_nobody_was_told_about_ends_silently(world, monkeypatch):
    eve = world()
    monkeypatch.delenv("EVE_ASSISTANT_NTFY_URL")
    eve.esi = failing(503)
    eve.run(40)
    eve.esi = well
    eve.run(20)
    monkeypatch.setenv("EVE_ASSISTANT_NTFY_URL", HEALTH)
    eve.run(20)
    assert eve.sent == []


def test_an_undelivered_recovery_is_dropped_after_a_day(world):
    eve = world()
    eve.esi = failing(503)
    eve.run(40)
    eve.esi, eve.relay = well, failing(500)
    eve.run(20)
    eve.now += timedelta(days=2)
    eve.relay = well
    eve.run(3)
    assert len(eve.sent) == 1


def test_the_page_still_lists_every_problem_at_once(world):
    eve = world()
    eve.esi = failing(503)
    lines = eve.tick().problems
    assert "Ana, wallet: ESI returned 503 for /characters/1/wallet." in lines
    assert all(isinstance(line, str) for line in lines)


@pytest.mark.parametrize(
    "length, said",
    [
        (timedelta(seconds=20), "1 minute"),
        (minutes(60), "1 hour"),
        (minutes(70), "1 hour 10 minutes"),
        (timedelta(days=2, hours=3, minutes=9), "2 days 3 hours"),
    ],
)
def test_durations_in_words(length, said):
    assert health._duration(length) == said


def test_old_health_rows_are_left_alone(world):
    eve = world()
    db = store.connect(eve.path)
    old = ("health:2026-12-22T17:abc", "ntfy", "Ana, wallet: ESI returned 503.", "x")
    db.execute("INSERT INTO sent_alerts (key, channel, text, sent_at) VALUES (?, ?, ?, ?)", old)
    db.commit()
    eve.esi = failing(503)
    eve.run(35)
    kept = [tuple(r) for r in db.execute("SELECT key, channel, text, sent_at FROM sent_alerts")]
    db.close()
    assert kept[0] == old
    assert len(kept) == 2
