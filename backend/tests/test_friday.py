"""Friday: its one sign-in, and nudges sent on to it."""
import json
import time
from datetime import datetime, timezone

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient

from pace import config, friday_sso, worker
from pace.web import create_app

ISSUER = "https://auth.example/oauth2/openid/friday"
KEY = ec.generate_private_key(ec.SECP256R1())


def token(access=("pace",), user="anish"):
    now = time.time()
    return jwt.encode({"iss": ISSUER, "aud": "friday", "sub": "u1", "preferred_username": user,
                       "iat": int(now - 5), "exp": int(now + 3600), "friday_access": list(access)},
                      KEY, algorithm="ES256")


@pytest.fixture
def client(monkeypatch):
    monkeypatch.delenv("PACE_DEV_USER")
    monkeypatch.setenv("PACE_FRIDAY_ISSUER", ISSUER)
    monkeypatch.setenv("PACE_FRIDAY_CLIENT_ID", "friday")
    monkeypatch.setattr(friday_sso, "signing_key", lambda t, i: KEY.public_key())
    config.settings.cache_clear()
    return TestClient(create_app())


def test_a_token_naming_pace_gives_a_session(client):
    r = client.post("/auth/app/friday", json={"id_token": token()})
    assert r.status_code == 200 and r.json()["username"] == "anish"
    me = client.get("/api/me", headers={"Authorization": f"Bearer {r.json()['token']}", "X-Pace": "1"})
    assert me.status_code == 200


def test_without_pace_in_the_claim_no_session(client):
    assert client.post("/auth/app/friday", json={"id_token": token(access=("recipes",))}).status_code == 403


def test_a_new_nudge_goes_to_friday(monkeypatch):
    told = []
    monkeypatch.setattr(worker, "tell_friday", lambda user, title, body: told.append((user, title)))
    monkeypatch.setattr(worker.nudges, "evaluate",
                        lambda *a: [worker.nudges.Nudge("today-left", "warn", "2 h left for today", "Before 21:00.")])
    now = datetime.now(timezone.utc)
    worker.run_nudges("tester", now)
    worker.run_nudges("tester", now)   # the same nudge again: stored once, told once
    assert told == [("tester", "2 h left for today")]
