import threading
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import respx

from eve_assistant import auth, refresh, store, together
from eve_assistant.esi import sso
from eve_assistant.secrets_store import MemoryStore


@pytest.fixture
def mocked_sso(jwks, make_token):
    with respx.mock as mock:
        mock.get(sso.JWKS_URL).mock(return_value=httpx.Response(200, json=jwks))
        yield mock


def test_login_stores_refresh_token_for_the_character(config, mocked_sso, make_token):
    token_route = mocked_sso.post(sso.TOKEN_URL).mock(
        return_value=httpx.Response(
            200,
            json={"access_token": make_token(), "refresh_token": "refresh-1", "expires_in": 1199},
        )
    )
    opened = []

    def fake_wait(callback_url, state):
        # The browser was sent to EVE with the same state the callback checks.
        assert parse_qs(urlsplit(opened[0]).query)["state"] == [state]
        return "one-time-code"

    store = MemoryStore()
    with httpx.Client() as client:
        character = auth.login_character(config, store, client, opened.append, fake_wait)

    assert character.character_id == 2112000001
    assert store.data["characters"]["2112000001"]["refresh_token"] == "refresh-1"
    sent = parse_qs(token_route.calls.last.request.content.decode())
    challenge = parse_qs(urlsplit(opened[0]).query)["code_challenge"][0]
    assert sso.challenge_for(sent["code_verifier"][0]) == challenge


def test_missing_scopes_are_reported(config, mocked_sso, make_token):
    mocked_sso.post(sso.TOKEN_URL).mock(
        return_value=httpx.Response(200, json={"access_token": make_token(), "refresh_token": "r"})
    )
    with httpx.Client() as client:
        character = auth.login_character(
            config, MemoryStore(), client, lambda url: None, lambda url, state: "c"
        )
    assert "esi-assets.read_assets.v1" in character.missing_scopes
    assert "esi-skills.read_skills.v1" not in character.missing_scopes


def test_access_token_saves_the_rotated_refresh_token(config, mocked_sso, make_token):
    mocked_sso.post(sso.TOKEN_URL).mock(
        return_value=httpx.Response(
            200, json={"access_token": make_token(), "refresh_token": "refresh-2"}
        )
    )
    store = MemoryStore(
        {
            "characters": {
                "2112000001": {
                    "name": "Test Pilot",
                    "refresh_token": "refresh-1",
                    "scopes": [],
                    "added_at": 0,
                }
            }
        }
    )
    with httpx.Client() as client:
        token = auth.access_token(config, store, client, 2112000001)
    assert token
    assert store.data["characters"]["2112000001"]["refresh_token"] == "refresh-2"


def test_refreshed_token_for_another_character_is_refused(config, mocked_sso, make_token):
    mocked_sso.post(sso.TOKEN_URL).mock(
        return_value=httpx.Response(
            200, json={"access_token": make_token(sub="CHARACTER:EVE:999"), "refresh_token": "x"}
        )
    )
    store = MemoryStore(
        {
            "characters": {
                "2112000001": {
                    "name": "P",
                    "refresh_token": "refresh-1",
                    "scopes": [],
                    "added_at": 0,
                }
            }
        }
    )
    with httpx.Client() as client, pytest.raises(sso.SSOError, match="different character"):
        auth.access_token(config, store, client, 2112000001)
    assert store.data["characters"]["2112000001"]["refresh_token"] == "refresh-1"


def test_unknown_character_needs_login(config):
    store = MemoryStore()
    with httpx.Client() as client, pytest.raises(sso.SSOError, match="not logged in"):
        auth.access_token(config, store, client, 1)


def test_list_and_logout():
    store = MemoryStore(
        {
            "characters": {
                "2": {"name": "beta", "refresh_token": "b", "scopes": [], "added_at": 0},
                "1": {"name": "Alpha", "refresh_token": "a", "scopes": [], "added_at": 0},
            }
        }
    )
    assert [c.name for c in auth.list_characters(store)] == ["Alpha", "beta"]
    assert auth.logout(store, 1) is True
    assert auth.logout(store, 1) is False
    assert [c.character_id for c in auth.list_characters(store)] == [2]


def test_the_store_lock_is_held_only_while_saving(config, mocked_sso, make_token):
    mocked_sso.post(sso.TOKEN_URL).mock(
        return_value=httpx.Response(
            200, json={"access_token": make_token(), "refresh_token": "r", "expires_in": 1199}
        )
    )
    lock = threading.Lock()

    def wait(callback_url, state):
        assert not lock.locked()  # the background refresh keeps working meanwhile
        return "code"

    class WatchedStore(MemoryStore):
        def save(self, data):
            assert lock.locked()
            super().save(data)

    store = WatchedStore()
    with httpx.Client() as client:
        auth.login_character(config, store, client, lambda url: None, wait, store_lock=lock)
    assert "2112000001" in store.data["characters"]
    assert not lock.locked()


# --- a login must outlive the login service's bad moments ---------------------

PILOT, OTHER = 2112000001, 2112000002


def stored(**changes):
    entry = {"name": "Test Pilot", "refresh_token": "refresh-1", "scopes": [], "added_at": 0}
    return MemoryStore({"characters": {str(PILOT): entry | changes}})


def saved(secrets, character_id=PILOT):
    return secrets.data["characters"][str(character_id)]


class LoginService:
    """EVE's login service at its strictest: each refresh token works once."""

    def __init__(self, jwks, make_token, *characters):
        self.jwks, self.make_token = jwks, make_token
        self.current = {c: "refresh-1" for c in characters or (PILOT,)}
        self.keys = lambda: httpx.Response(200, json=self.jwks)
        self.before_answering = lambda _character_id: None

    def __call__(self, request):
        if request.method == "GET":
            return self.keys()
        used = parse_qs(request.content.decode())["refresh_token"][0]
        character_id = next((c for c, token in self.current.items() if token == used), None)
        if character_id is None:
            return httpx.Response(400, json={"error": "invalid_grant"})
        self.current[character_id] = f"{character_id}-{used}+"
        self.before_answering(character_id)
        token = self.make_token(sub=f"CHARACTER:EVE:{character_id}")
        return httpx.Response(
            200, json={"access_token": token, "refresh_token": self.current[character_id]}
        )

    def client(self):
        return httpx.Client(transport=httpx.MockTransport(self))


@pytest.mark.parametrize(
    "keys",
    [
        lambda: httpx.Response(503),
        lambda: httpx.Response(200, text="<html>Back soon</html>"),
    ],
)
def test_signing_keys_that_cant_be_read_dont_cost_the_login(config, jwks, make_token, keys):
    eve, secrets = LoginService(jwks, make_token), stored()
    working, eve.keys = eve.keys, keys
    with eve.client() as client:
        with pytest.raises(sso.SSOError, match="signing keys") as failed:
            auth.access_token(config, secrets, client, PILOT)
        assert failed.value.outage
        assert saved(secrets)["refresh_token"] == eve.current[PILOT] == "refresh-1"
        eve.keys = working
        for _ in range(2):  # and the one it's replaced with is kept
            assert auth.access_token(config, secrets, client, PILOT)
            assert saved(secrets)["refresh_token"] == eve.current[PILOT]


def test_an_answer_that_isnt_a_login_is_an_outage(config, mocked_sso):
    mocked_sso.post(sso.TOKEN_URL).mock(return_value=httpx.Response(200, text="<html>Hello</html>"))
    secrets = stored()
    with httpx.Client() as client, pytest.raises(sso.SSOError, match="other than") as failed:
        auth.access_token(config, secrets, client, PILOT)
    assert failed.value.outage
    assert saved(secrets)["refresh_token"] == "refresh-1"


def test_an_expired_login_is_marked_until_it_works_or_is_replaced(config, jwks, make_token):
    eve, secrets = LoginService(jwks, make_token), stored(refresh_token="old")  # noqa: S106
    with eve.client() as client:
        with pytest.raises(sso.SSOError, match="invalid_grant"):
            auth.access_token(config, secrets, client, PILOT)
        (character,) = auth.list_characters(secrets)
        assert character.refused_at is not None
        assert saved(secrets)["refresh_token"] == "old"

        eve.current[PILOT] = "old"  # EVE was wrong after all
        auth.access_token(config, secrets, client, PILOT)
        assert auth.list_characters(secrets)[0].refused_at is None

        secrets = stored(refused_at=1.0)
        eve.current[PILOT] = "refresh-1"
        pending = auth.start_login(config)
        real_exchange = httpx.Response(200, json={"access_token": make_token(),
                                                  "refresh_token": "refresh-9"})  # fmt: skip
        with httpx.Client(transport=httpx.MockTransport(
            lambda r: eve(r) if r.method == "GET" else real_exchange
        )) as login:  # fmt: skip
            auth.finish_login(config, secrets, login, pending, "code")
        assert auth.list_characters(secrets)[0].refused_at is None


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(504),
        httpx.Response(503, json={"error": "invalid_grant"}),
        httpx.Response(401, json={"error": "invalid_client"}),
    ],
)
def test_only_an_expired_login_is_marked(config, mocked_sso, answer):
    mocked_sso.post(sso.TOKEN_URL).mock(return_value=answer)
    secrets = stored()
    before = saved(secrets)
    with httpx.Client() as client, pytest.raises(sso.SSOError):
        auth.access_token(config, secrets, client, PILOT)
    assert saved(secrets) == before


def test_a_login_replaced_or_removed_while_eve_answered_is_left_alone(config, jwks, make_token):
    eve = LoginService(jwks, make_token)
    secrets = stored()

    def log_in_again(_character_id):
        secrets.data["characters"][str(PILOT)]["refresh_token"] = "newer"

    eve.before_answering = log_in_again
    with eve.client() as client:
        auth.access_token(config, secrets, client, PILOT)
        assert saved(secrets)["refresh_token"] == "newer"

        secrets, eve.current[PILOT] = stored(), "refresh-1"
        eve.before_answering = lambda _character_id: auth.logout(secrets, PILOT)
        auth.access_token(config, secrets, client, PILOT)
    assert auth.list_characters(secrets) == []


def test_planning_together_never_refreshes_a_login_beside_another_refresh(
    config, tmp_path, monkeypatch
):
    path = tmp_path / "together.sqlite3"
    store.connect(path).close()
    held = []

    def build(*_args, **_kwargs):
        held.append(refresh.ESI_LOCK.locked())
        return SimpleNamespace(team_id=5)

    monkeypatch.setattr(together, "build", build)
    monkeypatch.setattr(together, "record", lambda _db, team, _options: team)
    assert refresh.team_plan_now(config, MemoryStore(), [PILOT, OTHER], 60, db_path=path) == 5
    assert held == [True]
    assert not refresh.ESI_LOCK.locked()
