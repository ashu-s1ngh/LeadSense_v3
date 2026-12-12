"""One short test per defence. Each was checked by switching the defence off and seeing it fail."""
import ast
import asyncio
import importlib.machinery
import json
import os
import re
import runpy
import selectors
import subprocess
import subprocess
import sys
import time
import traceback
import unicodedata
from pathlib import Path
from types import SimpleNamespace

import aiohttp
import pytest
from multidict import CIMultiDict, CIMultiDictProxy
from pydantic import SecretStr, ValidationError
from sqlalchemy.engine import URL as DatabaseURL, make_url
from sqlalchemy.exc import IntegrityError
from uvicorn.main import main as uvicorn_command
from yarl import URL

from datetime import datetime, timedelta

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.testclient import TestClient
from starlette.applications import Starlette
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.cors import CORSMiddleware
from starlette.responses import PlainTextResponse
from starlette.routing import Mount
from starlette.testclient import WebSocketDenialResponse

from app.core.body_limit import BodyLimitMiddleware, BodyTooLarge, BodyTooSlow, JSONDepthGuard
from app.core.config import Settings, settings
from app.core.host_check import LET_IN, HostCheckMiddleware, let_in
from app.core.security_headers import DASHBOARD_SECURITY_HEADERS, SECURITY_HEADERS, SecurityHeadersMiddleware
from app.api.leads import MANUAL_LEAD_RATE_LIMITED, SYNC_RATE_LIMITED, SYNC_TOO_SOON, sync_cooldown
from app.core.uncaught_errors import UncaughtErrorMiddleware
from app.db.models import Lead
from app.db.session import anchored_url, engine, engine_options, get_db
from app.main import DASHBOARD_DIR, DashboardStaticFiles, app, build_scheduler, dashboard_files, docs_urls, hide_input_in_validation_errors, reject_foreign_origin_writes
from app.schemas.lead import TEXT_MAX_LENGTH, LeadCreate, LeadResponse
from app.services.automation import auto_sync_github_gigs
from app.services.github import HEADERS, GitHubProvider, ProviderError, RateLimitError, TokenRefusedError
from app.services.limits import Cooldown, RateLimiter

ALLOWED = settings.CORS_ORIGINS[0]
EVIL = "https://evil.example"
HOST = "127.0.0.1:8000"  # where the API is run, and what the test client calls it
ROOT = Path(__file__).resolve().parents[1]
LEAD = {"title": "Fix my API", "url": "https://example.com/gig/1", "source": "manual"}


@pytest.fixture
def defaults(monkeypatch):
    """Settings as shipped: no environment values, no `.env` file."""
    for name in Settings.model_fields:
        monkeypatch.delenv(name, raising=False)
    return Settings(_env_file=None)


# S1: CORS allow-list

def test_allowed_origin_can_read(client):
    response = client.get("/leads/", headers={"Origin": ALLOWED})
    assert response.headers["access-control-allow-origin"] == ALLOWED
    assert "access-control-allow-credentials" not in response.headers


def test_unknown_origin_gets_no_cors_headers(client):
    response = client.get("/leads/", headers={"Origin": EVIL})
    assert "access-control-allow-origin" not in response.headers


def test_preflight_allows_only_listed_origins_and_methods(client):
    ask = {"Access-Control-Request-Method": "POST"}
    good = client.options("/leads/", headers={"Origin": ALLOWED, **ask})
    assert good.status_code == 200
    allowed_methods = {m.strip() for m in good.headers["access-control-allow-methods"].split(",")}
    assert allowed_methods == {"GET", "POST", "PUT", "PATCH", "DELETE"}
    bad = client.options("/leads/", headers={"Origin": EVIL, **ask})
    assert bad.status_code == 400
    assert "access-control-allow-origin" not in bad.headers


@pytest.mark.parametrize(
    "value",
    [
        "*", "null", "https://*.example.com", "http://a.example/path", "ftp://a.example", "http://u@a.example",
        "http://a.example:99999", "http://a.example:abc", "http://a.example:", "http://.", "http://a.example?",
        "http://a.example\\.evil.example",
    ],
)
def test_cors_setting_refuses_loose_origins(value):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, CORS_ORIGINS=value)


def test_cors_setting_reads_a_comma_list():
    assert Settings(_env_file=None, CORS_ORIGINS="http://A.example:5500/, https://b.example").CORS_ORIGINS == [
        "http://a.example:5500", "https://b.example",
    ]


def test_cors_setting_normalizes_default_ports_and_ipv6():
    assert Settings(
        _env_file=None,
        CORS_ORIGINS="HTTP://a.example:80,https://b.example:443,https://[0:0:0:0:0:0:0:1]:443",
    ).CORS_ORIGINS == ["http://a.example", "https://b.example", "https://[::1]"]


# S39: nothing outside this app is trusted by default. The dashboard shares the API's origin and the development
# server's port 5500 can be added explicitly when used.
# Sorted: each origin is looked up in the list, so their order decides nothing; one listed twice still fails.
def test_cors_origins_default_to_no_cross_origin_pages(defaults):
    assert defaults.CORS_ORIGINS == []


def test_untrusted_development_server_cannot_trigger_sync(client, fake_github, monkeypatch):
    github = fake_github()
    monkeypatch.setattr(settings, "CORS_ORIGINS", [])
    response = client.post("/leads/sync", headers={"Origin": "http://127.0.0.1:5500"})
    assert response.status_code == 403
    assert github.calls == []


def test_same_origin_page_can_write_without_a_cors_allowlist(client, fake_github, monkeypatch):
    fake_github()
    monkeypatch.setattr(settings, "CORS_ORIGINS", [])
    response = client.post("/leads/sync", headers={"Origin": "http://127.0.0.1:8000"})
    assert response.status_code == 200


# S14: other sites cannot trigger writes

@pytest.mark.parametrize("origin", [EVIL, "null"])
def test_foreign_origin_cannot_trigger_sync(client, fake_github, origin):
    github = fake_github()
    response = client.post("/leads/sync", headers={"Origin": origin})
    assert response.status_code == 403
    assert response.json() == {"detail": "Origin not allowed"}
    assert github.calls == []


def test_cross_site_fetch_metadata_cannot_trigger_sync_without_origin(client, fake_github):
    github = fake_github()
    response = client.post("/leads/sync", headers={"Sec-Fetch-Site": "cross-site"})
    assert response.status_code == 403
    assert response.json() == {"detail": "Origin not allowed"}
    assert github.calls == []


def test_foreign_origin_cannot_create_a_lead(client):
    assert client.post("/leads/", json=LEAD, headers={"Origin": EVIL}).status_code == 403
    assert client.get("/leads/").json() == []


@pytest.mark.parametrize("headers", [{"Origin": ALLOWED}, {}])
def test_dashboard_and_scripts_can_still_write(client, fake_github, headers):
    fake_github()
    assert client.post("/leads/sync", headers=headers).status_code == 200
    assert client.post("/leads/", json=LEAD, headers=headers).status_code == 200


# S2: clients never see internal error text

def test_sync_hides_internal_errors(client, fake_github, caplog):
    fake_github(error=RuntimeError("secret internal detail"))
    response = client.post("/leads/sync")
    assert response.status_code == 502
    assert response.json() == {"detail": "Could not fetch leads from GitHub."}
    assert "secret internal detail" in caplog.text


SYNC_FAILED = {"detail": "Could not fetch leads from GitHub."}
RATE_LIMITED = {"detail": "GitHub rate limit reached. Try again later."}


@pytest.mark.parametrize("status, headers, expected", [
    (500, {}, (502, SYNC_FAILED)),
    (403, {}, (502, SYNC_FAILED)),
    (410, {}, (502, SYNC_FAILED)),
    (403, {"X-RateLimit-Remaining": "0"}, (429, RATE_LIMITED)),
    (403, {"Retry-After": "60"}, (429, RATE_LIMITED)),
    (429, {}, (429, RATE_LIMITED)),
])
def test_sync_maps_github_failures_to_fixed_answers(client, fake_github, status, headers, expected):
    fake_github(status=status, headers=headers)
    response = client.post("/leads/sync")
    # The whole answer: each status has its own sentence, and nothing else comes with it.
    assert (response.status_code, response.json()) == expected


# S3: the search keyword cannot carry GitHub search syntax

BAD_KEYWORDS = ['a" repo:x/y', "label:bug", "x" * 51, "", "  ", "fast\napi"]


@pytest.mark.parametrize("keyword", BAD_KEYWORDS)
def test_sync_refuses_unsafe_keywords(client, fake_github, keyword):
    github = fake_github()
    assert client.post("/leads/sync", params={"keyword": keyword}).status_code == 422
    assert github.calls == []


@pytest.mark.parametrize("keyword", BAD_KEYWORDS)
def test_provider_refuses_unsafe_keywords(fake_github, keyword):
    github = fake_github()
    with pytest.raises(ValueError):
        asyncio.run(GitHubProvider().fetch_leads(keyword))
    assert github.calls == []


@pytest.mark.parametrize("keyword", ["fastapi", "c++", "c#", ".net", "aws lambda", "x" * 50])
def test_sync_accepts_plain_keywords(client, fake_github, keyword):
    github = fake_github()
    assert client.post("/leads/sync", params={"keyword": keyword}).status_code == 200
    assert github.calls[0][1]["params"]["q"] == f'"{keyword}" state:open type:issue'


# S4a: GitHub gets ten seconds, not aiohttp's five minutes, and a network error leaves the client as a fixed sentence.
# Its own text names the URL and the host; the job logs whatever text reaches it.
OUTSIDE = "secret-host.example"
REQUEST_FAILED = "GitHub request failed"


@pytest.fixture(params=[
    (asyncio.TimeoutError(OUTSIDE), "get"),
    (aiohttp.ClientConnectionError(f"Cannot connect to host {OUTSIDE}:443"), "get"),
    (aiohttp.ClientPayloadError(f"{OUTSIDE} ended the answer early"), "read"),
], ids=["timeout", "connection", "reading"])
def broken_github(fake_github, request):
    error, raised_by = request.param
    github = fake_github(error=error) if raised_by == "get" else fake_github(body=[b'{"items": [', error])
    return github, error


def test_github_session_has_a_ten_second_limit(fake_github):
    github = fake_github()
    asyncio.run(GitHubProvider().fetch_leads("fastapi"))
    assert github.session_kwargs["timeout"] == aiohttp.ClientTimeout(total=10)


def test_network_error_becomes_a_fixed_provider_error(broken_github):
    github, error = broken_github
    with pytest.raises(ProviderError) as raised:
        asyncio.run(GitHubProvider().fetch_leads("fastapi"))
    assert (type(raised.value), raised.value.args, raised.value.__cause__) == (ProviderError, (REQUEST_FAILED,), error)
    assert len(github.calls) == 1


def job_lines(caplog):
    return [(record.levelname, record.getMessage(), record.exc_info) for record in caplog.records if record.name == "app.services.automation"]


def test_network_error_text_reaches_the_log_only(client, broken_github, caplog, capsys):
    response = client.post("/leads/sync")
    assert (response.status_code, response.json()) == (502, {"detail": "Could not fetch leads from GitHub."})
    assert OUTSIDE in caplog.text  # the cause is logged with the fixed sentence
    assert asyncio.run(auto_sync_github_gigs()) is None
    assert job_lines(caplog) == [("ERROR", f"Background sync failed: {REQUEST_FAILED}", None)] and "".join(capsys.readouterr()) == ""
    assert len(broken_github[0].calls) == 2 and client.get("/leads/").json() == []


# S20a: an error nobody raised on purpose, a mistake in the code or a library's, can repeat in its text what it choked
# on: a lead's field, a piece of GitHub's answer. The job names such a one by its type only.
def test_unexpected_error_is_named_by_the_job_by_its_type_only(client, monkeypatch, caplog, capsys):
    async def broken(self, keyword):
        raise RuntimeError(f"could not read the lead from {OUTSIDE}")
    monkeypatch.setattr(GitHubProvider, "fetch_leads", broken)
    assert asyncio.run(auto_sync_github_gigs()) is None
    assert job_lines(caplog) == [("ERROR", "Background sync failed: RuntimeError", None)]
    assert OUTSIDE not in caplog.text and "".join(capsys.readouterr()) == ""
    assert client.get("/leads/").json() == []


@pytest.mark.parametrize("status, error, message", [
    (500, ProviderError, "Failed to fetch leads from GitHub: 500"),
    (429, RateLimitError, "GitHub rate limit reached: 429"),
])
def test_github_refusals_are_not_wrapped_again(fake_github, status, error, message):
    fake_github(status=status)
    with pytest.raises(ProviderError) as raised:
        asyncio.run(GitHubProvider().fetch_leads("fastapi"))
    assert (type(raised.value), str(raised.value), raised.value.__cause__) == (error, message, None)


# S4b: the request says who asks and which API version it wants, and no redirect is followed: an answer comes from
# the address in the code or it is refused.
# S4c adds the one header a token brings, and nothing when there is none.
TOKEN = "github_pat_made-up_0123456789"


@pytest.mark.parametrize("token, added", [("", {}), (TOKEN, {"Authorization": f"Bearer {TOKEN}"})], ids=["no token", "token"])
def test_github_request_names_itself_and_follows_no_redirect(fake_github, monkeypatch, token, added):
    monkeypatch.setattr(settings, "GITHUB_TOKEN", SecretStr(token))
    github = fake_github()
    asyncio.run(GitHubProvider().fetch_leads("fastapi"))
    assert github.session_kwargs["headers"] == {
        "Accept": "application/vnd.github+json", "User-Agent": "LeadSense", "X-GitHub-Api-Version": "2026-03-10", **added,
    }
    assert "Authorization" not in HEADERS  # what every request shares never holds the token
    ((_, kwargs),) = github.calls
    assert kwargs["allow_redirects"] is False
    # Nothing else is passed, so the TLS checks stay as aiohttp ships them: on.
    assert (set(github.session_kwargs), set(kwargs)) == ({"timeout", "headers"}, {"params", "allow_redirects"})


@pytest.mark.parametrize("status", [301, 302, 307])
def test_redirect_is_refused(client, fake_github, issue, status):
    github = fake_github([issue(1)], status=status, headers={"Location": f"https://{OUTSIDE}/search/issues"})
    with pytest.raises(ProviderError) as raised:
        asyncio.run(GitHubProvider().fetch_leads("fastapi"))
    assert (type(raised.value), str(raised.value)) == (ProviderError, f"Failed to fetch leads from GitHub: {status}")
    response = client.post("/leads/sync")
    assert (response.status_code, response.json()) == (502, {"detail": "Could not fetch leads from GitHub."})
    assert len(github.calls) == 2 and client.get("/leads/").json() == []  # one request for each try, nothing stored


# S4d: at most 1 MB of GitHub's answer is held in memory. An answer that declares more is refused unread; no other
# declared length is believed, the bytes are counted as they arrive. Only an answer that calls itself JSON is read.
ANSWER_LIMIT = 1_000_000
ANSWER_TOO_LARGE = "GitHub answer is too large"
NOT_JSON = "GitHub answer is not JSON"
FLOOD = [b" " * 65_536] * 64  # 4 MB to whoever reads it all, 64 KiB here


def refusal(github):
    """The sentence GitHub's answer is refused with, and how many bytes of the answer were read."""
    with pytest.raises(ProviderError) as raised:
        asyncio.run(GitHubProvider().fetch_leads("fastapi"))
    assert (type(raised.value), raised.value.__cause__) == (ProviderError, None)
    return str(raised.value), github.content.handed_out


@pytest.mark.parametrize("declared", ["1000001", "0001000001", "9" * 5000])  # the last is too long for `int()`
def test_answer_that_declares_too_much_is_refused_unread(fake_github, issue, declared):
    assert refusal(fake_github([issue(1)], headers={"Content-Length": declared})) == (ANSWER_TOO_LARGE, 0)


# The last is seven digits that are not ASCII: a number to `str.isdigit`, and above the limit when compared as text.
@pytest.mark.parametrize("declared", [None, "10", "0000000010", "1000000", "", "-1", "+1000001", "many", "\u0661" * 7])
def test_answer_that_sends_too_much_is_refused_while_it_is_read(fake_github, declared):
    github = fake_github(body=FLOOD, headers={"Content-Length": declared})
    assert refusal(github) == (ANSWER_TOO_LARGE, ANSWER_LIMIT + 1)
    assert github.content.largest_ask <= 2**18  # asked for more at once, aiohttp raises its own buffer limits


@pytest.mark.parametrize("declares, read_when_over", [(False, ANSWER_LIMIT + 1), (True, 0)])
def test_answer_limit_is_exact(fake_github, issue, declares, read_when_over):
    def github(size):
        body = json.dumps({"items": [issue(1)]}).encode().ljust(size)  # JSON allows spaces after the value
        return fake_github(body=body, headers={"Content-Length": str(size) if declares else None})

    at_limit = github(ANSWER_LIMIT)
    assert len(asyncio.run(GitHubProvider().fetch_leads("fastapi"))) == 1
    assert at_limit.content.handed_out == ANSWER_LIMIT
    assert refusal(github(ANSWER_LIMIT + 1)) == (ANSWER_TOO_LARGE, read_when_over)


def test_answer_that_arrives_in_pieces_is_put_together(fake_github, issue):
    body = json.dumps({"items": [issue(1, title="Größe")]}, ensure_ascii=False).encode()
    cut = body.index("ö".encode()) + 1  # between the two bytes of one character
    fake_github(body=[body[:10], body[10:cut], body[cut:]])
    (lead,) = asyncio.run(GitHubProvider().fetch_leads("fastapi"))
    assert lead.title == "Größe"


@pytest.mark.parametrize("content_type", ["application/json", "Application/JSON; charset=utf-8", "application/vnd.github+json"])
def test_json_answer_is_read(fake_github, issue, content_type):
    fake_github([issue(1)], headers={"Content-Type": content_type})
    assert len(asyncio.run(GitHubProvider().fetch_leads("fastapi"))) == 1


@pytest.mark.parametrize("content_type", ["text/html; charset=utf-8", "application/x-json", "xapplication/json", "", None])
def test_answer_that_is_not_json_is_refused_unread(fake_github, issue, content_type):
    assert refusal(fake_github([issue(1)], headers={"Content-Type": content_type})) == (NOT_JSON, 0)


# S4f: an answer that cannot be parsed, or is not an object with a list of `items`, is refused with one fixed sentence.
# The parser's own error holds the whole answer (`doc`, `object`), so it is the cause only; its text names a position.
MALFORMED = "GitHub answer is malformed"
MARKER = "kept-out-of-sight"


@pytest.mark.parametrize("body, headers, sentence", [
    (None, {"Content-Length": "1000001"}, ANSWER_TOO_LARGE),
    (FLOOD, None, ANSWER_TOO_LARGE),
    (None, {"Content-Type": "text/html"}, NOT_JSON),
    (f'{{"items": [{{"title": "{MARKER}'.encode(), None, MALFORMED),
    (f'{{"items": [], "note": "{MARKER} Größe"}}'.encode("latin-1"), None, MALFORMED),
    (f'{{"items": [], "{MARKER}": {"9" * 5000}}}'.encode(), None, MALFORMED),
    (f'{{"message": "{MARKER}"}}'.encode(), None, MALFORMED),
], ids=["declared", "counted", "not json", "cut off", "not utf-8", "number too long", "no items"])
def test_refused_answer_gets_the_fixed_502_and_nothing_is_stored(client, fake_github, issue, caplog, capsys, body, headers, sentence):
    fake_github([issue(1)], body=body, headers=headers)
    response = client.post("/leads/sync", params={"keyword": "fastapi"})
    assert (response.status_code, response.json()) == (502, {"detail": "Could not fetch leads from GitHub."})
    assert sentence in caplog.text
    assert asyncio.run(auto_sync_github_gigs()) is None
    printed = "".join(capsys.readouterr())
    assert job_lines(caplog) == [("ERROR", f"Background sync failed: {sentence}", None)] and printed == ""
    assert MARKER not in response.text + caplog.text + printed
    assert client.get("/leads/").json() == []


# The last is as deep as the size limit allows: a million levels fit no usual stack (about 130,000 fit 16 MB).
@pytest.mark.parametrize("body, cause", [
    (b"<html>Bad gateway</html>", json.JSONDecodeError),
    (b'{"items": [{"title": "cut', json.JSONDecodeError),
    (b"", json.JSONDecodeError),
    ('{"items": [], "note": "Größe"}'.encode("latin-1"), UnicodeDecodeError),
    (b'{"items": [], "total_count": ' + b"9" * 5000 + b"}", ValueError),
    (b"[" * ANSWER_LIMIT, RecursionError),
], ids=["not json", "cut off", "empty", "not utf-8", "number too long", "too deep"])
def test_answer_that_cannot_be_parsed_gets_the_fixed_error(fake_github, body, cause):
    fake_github(body=body)
    with pytest.raises(ProviderError) as raised:
        asyncio.run(GitHubProvider().fetch_leads("fastapi"))
    assert (type(raised.value), raised.value.args, type(raised.value.__cause__)) == (ProviderError, (MALFORMED,), cause)


@pytest.mark.parametrize("body", [
    b"null", b"[]", b"7", b'"items"', b"{}",
    b'{"items": null}', b'{"items": {}}', b'{"items": "none"}', b'{"items": 0}',
])
def test_answer_of_another_shape_gets_the_fixed_error(fake_github, body):
    assert refusal(fake_github(body=body))[0] == MALFORMED


@pytest.mark.parametrize("body, leads", [
    (b'{"total_count": 1, "incomplete_results": false, "items": [%s]}', 1),
    (b'{"items": []}', 0),
    (b'\xef\xbb\xbf{"items": [%s]}', 1),
], ids=["search answer", "no issues", "byte order mark"])
def test_good_answer_still_passes(fake_github, issue, body, leads):
    fake_github(body=body.replace(b"%s", json.dumps(issue(1)).encode()))
    assert len(asyncio.run(GitHubProvider().fetch_leads("fastapi"))) == leads


# B11: unknown `.env` keys are ignored, while invalid known settings still stop start-up without exposing values.
def test_unknown_dotenv_key_is_ignored_and_known_invalid_setting_is_named(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text("GITHUB_TOKN=ghp_SECRETVALUE123\nSYNC_INTERVAL_MINUTES=sixty_SECRETVALUE456\n")
    monkeypatch.delenv("SYNC_INTERVAL_MINUTES")  # the environment wins over the file, and the tests set every known setting there
    with pytest.raises(ValidationError) as raised:
        Settings(_env_file=env_file)
    for shown in (str(raised.value), repr(raised.value)):
        assert "GITHUB_TOKN" not in shown and "SYNC_INTERVAL_MINUTES" in shown and "SECRETVALUE" not in shown


def test_unknown_dotenv_key_alone_does_not_stop_settings_loading(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("GITHUB_TOKN=ghp_SECRETVALUE123\n")
    assert Settings(_env_file=env_file).GITHUB_TOKEN.get_secret_value() == ""


def test_ink_worktrees_are_ignored_by_the_repository_gitignore():
    result = subprocess.run(
        ["git", "check-ignore", "-v", ".ink/worktrees.noindex"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    assert ".gitignore" in result.stdout and ".ink/" in result.stdout


@pytest.mark.parametrize(
    "path",
    [
        ".envrc", "prod.env", "env.local", "uvicorn.log", "nohup.out", "leadsense.db.bak",
        "leads.sqlite-wal", "backup.sql", "id_rsa", "cert.p12", "certificate.pfx", ".DS_Store",
        ".vscode/settings.json", ".ink/worktrees.noindex",
    ],
)
def test_common_secret_log_backup_and_local_files_are_ignored(path):
    result = subprocess.run(
        ["git", "check-ignore", "-q", path],
        cwd=ROOT,
        check=False,
    )
    assert result.returncode == 0


def test_env_example_is_not_ignored():
    result = subprocess.run(["git", "check-ignore", "-q", ".env.example"], cwd=ROOT, check=False)
    assert result.returncode == 1


# S19b: the address of a real database carries its password, so the printed settings leave the address out whole
def test_database_url_is_read_whole_and_left_out_of_the_printed_settings(monkeypatch):
    url = "postgresql+asyncpg://lead:S3cr3tPw@db.example:5432/leads"
    monkeypatch.setenv("DATABASE_URL", url)
    loaded = Settings(_env_file=None)
    assert loaded.DATABASE_URL == url
    for shown in (repr(loaded), str(loaded)):
        assert "S3cr3tPw" not in shown and "db.example" not in shown and "DATABASE_URL" not in shown
        assert "PROJECT_NAME='LeadSense'" in shown  # the other settings are still printed


def test_legacy_database_url_name_is_accepted_from_dotenv(tmp_path, monkeypatch):
    url = "postgresql+asyncpg://lead:S3cr3tPw@db.example:5432/leads"
    env_file = tmp_path / ".env"
    env_file.write_text(f"Database_URL={url}\n")
    monkeypatch.delenv("DATABASE_URL", raising=False)

    assert Settings(_env_file=env_file).DATABASE_URL == url


# S19c: a wrongly typed address is refused by the settings in fixed words; SQLAlchemy's own error repeats a piece of it
@pytest.mark.parametrize("url", [
    "postgresql+asyncpg://lead:S3cr3tPw", "postgresql+asyncpg://db.example:S3cr3tPw/leads", "postgresql+asyncpg//lead:S3cr3tPw@db.example/leads",
], ids=["no host", "password as the port", "no colon after the scheme"])
def test_database_url_that_cannot_be_read_is_refused_and_no_piece_of_it_is_shown(monkeypatch, url):
    monkeypatch.setenv("DATABASE_URL", url)
    with pytest.raises(ValidationError) as raised:
        Settings(_env_file=None)
    for shown in (str(raised.value), repr(raised.value), "".join(traceback.format_exception(raised.value))):
        assert "DATABASE_URL" in shown and "S3cr3tPw" not in shown
    # S19d: holds `from None`; without it SQLAlchemy's error is chained behind ours and printed with the inner error
    assert "S3cr3tPw" not in "".join(traceback.format_exception(raised.value.errors()[0]["ctx"]["error"]))


# S25a: a relative SQLite path means "from the folder the server was started in": started in another folder, the same
# code opens another database without a word. `anchored_url` reads such a path from the repo's folder, whatever the
# working folder, and hands every other address back as read, an absolute path to the letter. Always the URL object:
# its text has `***` for the password. Addresses as text only: no engine is built and no file is opened.
def test_relative_sqlite_path_is_read_from_the_repo_folder_and_every_other_address_comes_back_as_read(monkeypatch):
    for folder in (ROOT, ROOT / "tests"):
        monkeypatch.chdir(folder)
        for name in ["./leadsense.db", "leadsense.db", "data/x.db"]:
            result = anchored_url(f"sqlite+aiosqlite:///{name}")
            assert (type(result), result.drivername, result.database) == (DatabaseURL, "sqlite+aiosqlite", str(ROOT / name))
        for value in [
            f"sqlite+aiosqlite:///{ROOT / 'x.db'}", f"sqlite+aiosqlite:///{ROOT}/./x.db", "sqlite+aiosqlite://", "sqlite+aiosqlite:///:memory:",
            "sqlite+aiosqlite:///file:x.db?uri=true", "postgresql+asyncpg://lead:S3cr3tPw@db.example:5432/leads",
        ]:
            result = anchored_url(value)
            assert type(result) is DatabaseURL and result == make_url(value)
        assert result.password == "S3cr3tPw"


# S25b: the app's engine is built from `anchored_url`, so the server opens the same file from whatever folder it is
# started in. The source holds that line once, as written, and builds no second engine beside it; the tests' own
# address has no file, so the engine's address is compared too and no connection is made.
def test_engine_is_built_from_the_anchored_address_and_no_second_engine_stands_beside_it():
    source = (ROOT / "app" / "db" / "session.py").read_text(encoding="utf-8")
    line = "engine = create_async_engine(anchored_url(settings.DATABASE_URL), **engine_options(settings.DB_ECHO))"
    assert source.split("\n").count(line) == 1 and source.count("create_async_engine(") == 1
    assert engine.url == anchored_url(settings.DATABASE_URL)


# S19e: `.env.example` is the settings as shipped, written out: every name once, in the class's order, each value
# the default and the token's line empty, so a copy of it changes nothing and no name has to be looked up in the code.
def test_env_example_names_every_setting_once_and_holds_the_defaults(defaults):
    lines = (ROOT / ".env.example").read_text(encoding="utf-8").splitlines()
    assert [line.partition("=")[0] for line in lines if not line.startswith("#")] == list(Settings.model_fields)
    assert all(re.fullmatch(r"#.*|\w+=\S*", line) for line in lines)
    assert "GITHUB_TOKEN=" in lines
    assert Settings(_env_file=ROOT / ".env.example") == defaults


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("GREENHOUSE_BOARDS", "  board-one,board-two ,,"),
        ("RSS_FEED_URLS", "https://one.example/feed, https://two.example/rss"),
        ("YOUTUBE_CHANNEL_IDS", " channel-one, channel-two "),
    ],
)
def test_provider_source_settings_parse_comma_separated_values(monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    assert getattr(Settings(_env_file=None), name) == [item.strip() for item in value.split(",") if item.strip()]


# S4c: an optional GITHUB_TOKEN raises GitHub's search limit. It is sent to GitHub's address only, shown nowhere,
# and a value that is not plain token text is refused when the settings are built, without being repeated.
def test_no_token_is_set_by_default_or_in_the_tests(defaults):
    assert defaults.GITHUB_TOKEN.get_secret_value() == settings.GITHUB_TOKEN.get_secret_value() == ""


@pytest.mark.parametrize("value", [TOKEN, f"  {TOKEN}\n", "x" * 255, "   "])
def test_plain_token_is_taken_without_the_whitespace_around_it(monkeypatch, value):
    monkeypatch.setenv("GITHUB_TOKEN", value)
    assert Settings(_env_file=None).GITHUB_TOKEN.get_secret_value() == value.strip()


def test_token_is_shown_nowhere_in_the_settings(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", TOKEN)
    loaded = Settings(_env_file=None)
    assert loaded.GITHUB_TOKEN.get_secret_value() == TOKEN
    assert TOKEN not in f"{loaded!r} {loaded} {loaded.model_dump()} {loaded.model_dump_json()}"


@pytest.mark.parametrize("value", [
    f"{TOKEN}\nX-Other: 1", f"{TOKEN} more", f'"{TOKEN}"', f"Bearer {TOKEN}", f"{TOKEN}é", f"{TOKEN}\x7f", TOKEN * 9,
], ids=["line break", "space", "quotes", "bearer", "not ascii", "control character", "too long"])
def test_token_that_is_not_plain_is_refused_and_not_repeated(value):
    with pytest.raises(ValidationError) as raised:
        Settings(_env_file=None, GITHUB_TOKEN=value)
    shown = f"{raised.value} {raised.value!r} {raised.value.errors()} {raised.value.json()}"
    assert "GITHUB_TOKEN may hold only" in shown and TOKEN not in shown


def test_token_goes_to_github_only_and_follows_no_redirect(fake_github, monkeypatch):
    monkeypatch.setattr(settings, "GITHUB_TOKEN", SecretStr(TOKEN))
    github = fake_github(status=302, headers={"Location": f"https://{OUTSIDE}/search/issues"})
    with pytest.raises(ProviderError, match="302"):
        asyncio.run(GitHubProvider().fetch_leads("fastapi"))
    assert [(url, kwargs["allow_redirects"]) for url, kwargs in github.calls] == [("https://api.github.com/search/issues", False)]


# What aiohttp raises for an answer it will not take. It carries the request, and with it the token.
GITHUB_URL = URL("https://api.github.com/search/issues")
RESPONSE_ERROR = aiohttp.ClientResponseError(
    aiohttp.RequestInfo(GITHUB_URL, "GET", CIMultiDictProxy(CIMultiDict(Authorization=f"Bearer {TOKEN}")), GITHUB_URL),
    (), status=500, message="Server Error",
)


def test_response_error_shows_the_token_in_its_repr_only():
    assert TOKEN in repr(RESPONSE_ERROR) and TOKEN not in str(RESPONSE_ERROR)


@pytest.mark.parametrize("github, status", [
    ({"error": asyncio.TimeoutError()}, 502),
    ({"error": aiohttp.ClientConnectionError("Cannot connect")}, 502),
    ({"body": [b'{"items": [', aiohttp.ClientPayloadError("ended early")]}, 502),
    ({"error": RESPONSE_ERROR}, 502),
    ({"error": RuntimeError("anything else")}, 502),
    ({"status": 401}, 502),
    ({"status": 403, "headers": {"X-RateLimit-Remaining": "0"}}, 429),
    ({"status": 302, "headers": {"Location": f"https://{OUTSIDE}/search/issues"}}, 502),
    ({"body": FLOOD}, 502),
    ({"headers": {"Content-Type": "text/html"}}, 502),
    ({"body": b"<html>Bad gateway</html>"}, 502),
    ({"body": b"[]"}, 502),
], ids=["timeout", "connection", "reading", "response error", "other error", "401", "rate limit", "redirect",
        "too large", "not json", "unparsable", "other shape"])
def test_token_is_in_no_error_answer_log_or_printed_line(client, fake_github, monkeypatch, caplog, capsys, github, status):
    monkeypatch.setattr(settings, "GITHUB_TOKEN", SecretStr(TOKEN))
    github = fake_github(**github)
    with pytest.raises(Exception) as raised:
        asyncio.run(GitHubProvider().fetch_leads("fastapi"))
    response = client.post("/leads/sync")
    assert (response.status_code, response.json()) == (status, RATE_LIMITED if status == 429 else SYNC_FAILED)
    assert asyncio.run(auto_sync_github_gigs()) is None
    assert github.session_kwargs["headers"]["Authorization"] == f"Bearer {TOKEN}" and len(github.calls) == 3
    assert TOKEN not in f"{raised.value} {raised.value!r} {response.text} {caplog.text} {''.join(capsys.readouterr())}"


# S4g: a 401 for a request that carried a token is the token's fault, and the error names the setting: never the
# token, never what GitHub wrote. The log and the job's line say so; the client gets the same fixed 502 as for any
# other failure, so it does not learn that a token exists.
TOKEN_REFUSED = "GITHUB_TOKEN was refused by GitHub"


def test_refused_token_is_named_in_the_log_and_the_job_line_only(client, fake_github, monkeypatch, caplog, capsys):
    monkeypatch.setattr(settings, "GITHUB_TOKEN", SecretStr(TOKEN))
    github = fake_github(status=401, body=f'{{"message": "Bad credentials {MARKER}"}}'.encode())
    with pytest.raises(ProviderError) as raised:
        asyncio.run(GitHubProvider().fetch_leads("fastapi"))
    assert (type(raised.value), raised.value.args, raised.value.__cause__) == (TokenRefusedError, (TOKEN_REFUSED,), None)
    response = client.post("/leads/sync")
    assert (response.status_code, response.json()) == (502, SYNC_FAILED)
    # One line, no traceback: the sentence is the whole story.
    assert [(record.levelname, record.getMessage(), record.exc_info) for record in caplog.records if record.name == "app.api.leads"] == [
        ("ERROR", f"GitHub sync failed: {TOKEN_REFUSED}", None),
    ]
    assert asyncio.run(auto_sync_github_gigs()) is None
    printed = "".join(capsys.readouterr())
    assert job_lines(caplog) == [("ERROR", f"Background sync failed: {TOKEN_REFUSED}", None)] and printed == ""
    shown = f"{raised.value} {raised.value!r} {response.text} {caplog.text} {printed}"
    assert TOKEN not in shown and MARKER not in shown and github.content.handed_out == 0
    assert len(github.calls) == 3 and client.get("/leads/").json() == []  # one request for each try, none repeated without the token


@pytest.mark.parametrize("token, status", [("", 401), (TOKEN, 403), (TOKEN, 500)], ids=["401 without a token", "403", "500"])
def test_other_refusals_do_not_blame_the_token(client, fake_github, monkeypatch, caplog, capsys, token, status):
    monkeypatch.setattr(settings, "GITHUB_TOKEN", SecretStr(token))
    fake_github(status=status)
    with pytest.raises(ProviderError) as raised:
        asyncio.run(GitHubProvider().fetch_leads("fastapi"))
    assert (type(raised.value), str(raised.value)) == (ProviderError, f"Failed to fetch leads from GitHub: {status}")
    response = client.post("/leads/sync")
    assert (response.status_code, response.json()) == (502, SYNC_FAILED)
    assert asyncio.run(auto_sync_github_gigs()) is None
    assert TOKEN_REFUSED not in f"{response.text} {caplog.text} {''.join(capsys.readouterr())}"


# S5: the scheduled job cannot hammer GitHub

def test_sync_job_runs_hourly_without_overlap(defaults, monkeypatch):
    assert (defaults.SCHEDULER_ENABLED, defaults.SYNC_INTERVAL_MINUTES) == (True, 60)
    monkeypatch.setattr("app.main.settings", defaults)
    (job,) = build_scheduler().get_jobs()
    assert job.trigger.interval == timedelta(minutes=60)
    assert job.misfire_grace_time == defaults.SYNC_INTERVAL_MINUTES * 60
    assert (job.max_instances, job.coalesce) == (1, True)


@pytest.mark.parametrize("minutes", ["0", "0.5", "4", "-60"])
def test_sync_interval_has_a_floor(minutes):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, SYNC_INTERVAL_MINUTES=minutes)


def test_sync_interval_has_a_ceiling():
    assert Settings(_env_file=None, SYNC_INTERVAL_MINUTES=10_080).SYNC_INTERVAL_MINUTES == 10_080
    with pytest.raises(ValidationError):
        Settings(_env_file=None, SYNC_INTERVAL_MINUTES=10_081)


def test_scheduler_can_be_switched_off(monkeypatch):
    monkeypatch.setattr(settings, "SCHEDULER_ENABLED", False)
    assert build_scheduler().get_jobs() == []
    with TestClient(app, base_url=f"http://{HOST}") as running:  # full start-up and shutdown, with no job to fire
        assert running.get("/").status_code == 200


# S6: SQL statements and their values are not printed

def test_sql_echo_is_off(defaults):
    assert defaults.DB_ECHO is False
    assert engine.echo is False


# S42: the error of a failed statement does not repeat the statement's values. SQLAlchemy puts them into the error's
# text, and the server writes that with the traceback into its log. `DB_ECHO` is the one switch that shows values.
def test_database_error_holds_no_lead_values(client, session_factory):
    lead = {**LEAD, "title": MARKER, "url": "https://example.com/hidden-twin"}
    assert client.post("/leads/", json=lead).status_code == 200
    duplicate = client.post("/leads/", json=lead)
    assert (duplicate.status_code, duplicate.json()) == (409, {"detail": "A lead with this URL already exists."})
    assert MARKER not in duplicate.text and "hidden-twin" not in duplicate.text
    with pytest.raises(IntegrityError) as by_session:
        # A line break inside the value: the route refuses that since S40a, a session of our own does not.
        store(session_factory, title=f"{MARKER}\nline2", url=lead["url"])
    written = f"{by_session.value} {by_session.value!r} {''.join(traceback.format_exception(by_session.value))}"
    assert "INSERT INTO leads" in written and MARKER not in written and "hidden-twin" not in written
    assert [row["title"] for row in client.get("/leads/").json()] == [lead["title"]]


@pytest.mark.parametrize("author", ["", "  "])
def test_empty_manual_author_is_stored_as_null(client, author):
    lead = {**LEAD, "url": f"https://example.com/author/{len(author)}", "author": author}

    response = client.post("/leads/", json=lead)

    assert response.status_code == 200
    assert response.json()["author"] is None


def test_manual_lead_rate_limit_returns_a_fixed_429_per_client(client, monkeypatch):
    limiter = RateLimiter(2, 60, clock=lambda: 1_000)
    monkeypatch.setattr("app.api.leads.manual_lead_rate_limiter", limiter)

    responses = [
        client.post("/leads/", json={**LEAD, "url": f"https://example.com/manual/{number}"})
        for number in (1, 2, 3)
    ]

    assert [response.status_code for response in responses] == [200, 200, 429]
    assert responses[2].json() == {"detail": MANUAL_LEAD_RATE_LIMITED}
    assert responses[2].headers["retry-after"] == "60"
    assert "example.com/manual/3" not in responses[2].text
    assert len(client.get("/leads/").json()) == 2


def test_rate_limiter_separates_clients_and_expires_requests():
    now = [0.0]
    limiter = RateLimiter(2, 60, clock=lambda: now[0])

    assert [limiter.claim("first"), limiter.claim("first"), limiter.claim("first")] == [0, 0, 60]
    assert limiter.claim("second") == 0
    now[0] = 59
    assert limiter.claim("first") == 1
    now[0] = 60
    assert limiter.claim("first") == 0


def test_statement_values_are_shown_only_with_echo_on(defaults):
    assert engine_options(defaults.DB_ECHO) == {"echo": False, "hide_parameters": True}
    assert (engine.echo, engine.sync_engine.hide_parameters) == (False, True)
    # Echo is there to show the values: hiding them in the errors of that mode would hide nothing and help nobody.
    assert engine_options(True) == {"echo": True, "hide_parameters": False}


# S34 + B7: one over-long URL must not take the lead list down

LONG_URL = "https://github.com/acme/" + "é" * 400  # 424 characters as typed, over 2,400 once percent-encoded


def store(session_factory, **fields):
    """Put a row straight into the database, past all input checks."""

    async def add():
        async with session_factory() as db:
            db.add(Lead(**{"title": "Old row", "source": "manual", **fields}))
            await db.commit()

    asyncio.run(add())


def test_overlong_encoded_url_is_refused_and_not_stored(client):
    response = client.post("/leads/", json={**LEAD, "url": LONG_URL})
    assert response.status_code == 422
    assert [error["type"] for error in response.json()["detail"]] == ["url_too_long"]
    assert client.get("/leads/").json() == []


@pytest.mark.parametrize("length, status", [(255, 200), (256, 422)])
def test_url_limit_is_the_column_size(client, length, status):
    url = "https://example.com/".ljust(length, "a")
    assert client.post("/leads/", json={**LEAD, "url": url}).status_code == status


def test_stored_rows_are_listed_without_input_checks(client, session_factory):
    store(session_factory, url="x" * 3000, title="t" * 300)
    response = client.get("/leads/")
    assert response.status_code == 200
    assert [len(lead["url"]) for lead in response.json()] == [3000]


def test_lead_response_reads_a_row_without_fastapi():
    row = Lead(
        id=1,
        title="t",
        url="not a url",
        source="s",
        tech_stack=[],
        comfort_score=0,
        category="ai_dev",
        confidence_tier="medium_fit",
        score_rationale=[],
        status="new",
        mx_verified=False,
        created_at=datetime(2026, 1, 1),
    )
    assert LeadResponse.model_validate(row).url == "not a url"


def test_tech_stack_column_default_returns_independent_lists():
    default = Lead.__table__.c.tech_stack.default
    assert default.is_callable
    first, second = default.arg(None), default.arg(None)
    first.append("python")
    assert second == []


def test_job_skips_items_with_overlong_urls(client, fake_github, issue, caplog):
    fake_github([issue(1), {**issue(2), "html_url": LONG_URL}, issue(3)])
    with caplog.at_level("WARNING", logger="app.services.github"):
        asyncio.run(auto_sync_github_gigs())
    assert sorted(lead["url"][-1] for lead in client.get("/leads/").json()) == ["1", "3"]
    assert "skipped 1 item" in caplog.text
    assert "acme" not in caplog.text


# S8: no scratch scripts
def test_repo_root_holds_no_importable_files():
    # A script at the root runs its code on any import or `python file.py`; app code lives in packages.
    assert sorted(path.name for path in ROOT.glob("*.py")) == []
    # S11u: the root comes first on the import path, so `apscheduler.pyc` there, without its source, is found before
    # the installed package, and a compiled extension (`.so`) the same way. The endings are Python's own, for the
    # machine the tests run on: `.pyd` is seen on Windows, not here. S11w: names and endings are compared in small
    # letters, as Python itself compares them when `PYTHONCASEOK` is set: `apscheduler.PYC` is imported then. What it
    # cannot see: such a file inside `tests/`.
    endings = tuple(ending.lower() for ending in importlib.machinery.all_suffixes())
    assert sorted(path.name for path in ROOT.iterdir() if path.name.lower().endswith(endings)) == []


# S7a: size limits on lead text
@pytest.mark.parametrize("field, value", [
    ("title", ""), ("title", "   "), ("title", "x" * 256),
    ("source", ""), ("source", "x" * 256),
    ("author", "x" * 256),
    ("tech_stack", ["x"] * 21), ("tech_stack", [""]), ("tech_stack", ["x" * 51]),
])
def test_empty_or_oversized_lead_fields_are_refused(client, field, value):
    assert client.post("/leads/", json={**LEAD, field: value}).status_code == 422
    assert client.get("/leads/").json() == []


def test_lead_fields_at_the_limit_are_stored_without_outer_spaces(client):
    lead = {**LEAD, "title": "  " + "x" * 255 + " ", "author": "a" * 255, "tech_stack": [" " + "t" * 50] * 20}
    created = client.post("/leads/", json=lead)
    assert created.status_code == 200
    assert created.json()["title"] == "x" * 255
    assert created.json()["tech_stack"] == ["t" * 50] * 20
    provider_lead = LeadCreate.model_validate({**LEAD, "source": "s" * 255})
    assert provider_lead.source == "s" * 255


def test_text_limit_is_the_column_size():
    columns = Lead.__table__.c
    assert {columns.title.type.length, columns.source.type.length, columns.author.type.length} == {TEXT_MAX_LENGTH}


def test_long_github_text_is_cut_not_dropped(client, fake_github, issue):
    fake_github([issue(1, title="T" * 300, login="L" * 300)])
    asyncio.run(auto_sync_github_gigs())
    (lead,) = client.get("/leads/").json()
    assert (lead["title"], lead["author"]) == ("T" * 255, "L" * 255)


# S7b: no user name or password in a lead URL
@pytest.mark.parametrize("url", [
    "https://user:secret@example.com/4",
    "https://github.com@evil.example/a",  # the host is evil.example; github.com is only the user name
    "https://:secret@example.com/4",
])
def test_url_with_credentials_is_refused_and_not_stored(client, url):
    response = client.post("/leads/", json={**LEAD, "url": url})
    assert response.status_code == 422
    assert [error["type"] for error in response.json()["detail"]] == ["url_has_credentials"]
    assert client.get("/leads/").json() == []


@pytest.mark.parametrize("url, stored", [
    ("https://example.com/a@b", "https://example.com/a@b"),
    ("https://example.com/?to=a@b.c", "https://example.com/?to=a@b.c"),
    ("https://@example.com/x", "https://example.com/x"),  # an empty user part is dropped by the URL parser
])
def test_at_sign_without_credentials_is_allowed(client, url, stored):
    created = client.post("/leads/", json={**LEAD, "url": url})
    assert (created.status_code, created.json()["url"]) == (200, stored)


def test_job_skips_items_with_credentials_in_the_url(client, fake_github, issue, caplog):
    fake_github([issue(1), {**issue(2), "html_url": "https://user:secret@github.com/acme/repo/issues/2"}, issue(3)])
    with caplog.at_level("WARNING", logger="app.services.github"):
        asyncio.run(auto_sync_github_gigs())
    assert sorted(lead["url"][-1] for lead in client.get("/leads/").json()) == ["1", "3"]
    assert "skipped 1 item" in caplog.text
    assert "secret" not in caplog.text


# S7d: unknown fields in a lead are refused, not dropped
@pytest.mark.parametrize("field, value", [("comfort_score", 5), ("id", 7), ("created_at", "2020-01-01T00:00:00Z"), ("titel", "typo")])
def test_unknown_lead_fields_are_refused_and_nothing_is_stored(client, field, value):
    response = client.post("/leads/", json={**LEAD, field: value})
    assert response.status_code == 422
    assert [(error["type"], error["loc"]) for error in response.json()["detail"]] == [("extra_forbidden", ["body", field])]
    assert client.get("/leads/").json() == []


def test_known_lead_fields_are_all_still_accepted(client):
    created = client.post("/leads/", json={**LEAD, "author": "octocat", "tech_stack": ["python"]})
    assert created.status_code == 200
    assert (created.json()["author"], created.json()["tech_stack"]) == ("octocat", ["python"])


# S7e: a lead URL must use https
NOT_HTTPS = {"type": "url_not_https", "loc": ["body", "url"], "msg": "URL should use the https scheme"}


@pytest.mark.parametrize("url", [
    "http://example.com/x",
    "HTTP://example.com/x",
    "http://localhost/x",
    "http://example.com:443/x",
    "http://user:secret@example.com/x",  # the scheme is checked before the credentials
    "http://example.com/".ljust(300, "a"),  # and before the length
])
def test_url_without_https_is_refused_and_not_stored(client, url):
    response = client.post("/leads/", json={**LEAD, "url": url})
    assert response.status_code == 422
    assert response.json()["detail"] == [NOT_HTTPS]
    assert client.get("/leads/").json() == []


@pytest.mark.parametrize("url, stored", [
    ("https://example.com/x", "https://example.com/x"),
    ("HTTPS://Example.com/x", "https://example.com/x"),
    ("https://example.com/?next=http://a.example/", "https://example.com/?next=http://a.example/"),
])
def test_https_url_is_still_stored(client, url, stored):
    created = client.post("/leads/", json={**LEAD, "url": url})
    assert (created.status_code, created.json()["url"]) == (200, stored)
    assert [lead["url"] for lead in client.get("/leads/").json()] == [stored]


def test_job_skips_items_without_https(client, fake_github, issue, caplog):
    # Port 443 written out: without it the item would also fail the provider's own rule (S41), which asks for that
    # port, and this test would no longer show that the scheme is what refuses it.
    fake_github([issue(1), {**issue(2), "html_url": "http://github.com:443/acme/repo/issues/2"}, issue(3)])
    with caplog.at_level("WARNING", logger="app.services.github"):
        asyncio.run(auto_sync_github_gigs())
    assert sorted(lead["url"] for lead in client.get("/leads/").json()) == [f"https://github.com/acme/repo/issues/{n}" for n in (1, 3)]
    assert "skipped 1 item" in caplog.text


# S36: a 422 answer names the field and the fault, and repeats nothing that was sent
AS_JSON = {"Content-Type": "application/json"}


@pytest.mark.parametrize("path, sent, error", [
    ("/leads/", {"json": {**LEAD, "title": "SENT" * 15_000}}, ("string_too_long", ["body", "title"], "String should have at most 255 characters")),
    ("/leads/", {"json": {**LEAD, "url": "https://user:secret@example.com/x"}}, ("url_has_credentials", ["body", "url"], "URL should not contain a user name or password")),
    ("/leads/", {"json": {**LEAD, "url": "SENT not a url"}}, ("url_parsing", ["body", "url"], "Input should be a valid URL, relative URL without a base")),
    ("/leads/", {"json": {**LEAD, "tech_stack": ["SENT"] * 21}}, ("too_long", ["body", "tech_stack"], "List should have at most 20 items after validation, not 21")),
    ("/leads/", {"content": '{"title": "SENT", oops}', "headers": AS_JSON}, ("json_invalid", ["body", 18], "JSON decode error")),
    ("/leads/sync", {"params": {"keyword": 'SENT" repo:x/y'}}, ("string_pattern_mismatch", ["query", "keyword"], "Invalid value")),
    # S37, case 2: this was a 500, because `NaN` could not be written into the answer
    ("/leads/", {"content": '{"title": NaN, "url": "https://example.com/1", "source": "manual"}', "headers": AS_JSON}, ("string_type", ["body", "title"], "Input should be a valid string")),
])
def test_validation_error_names_the_fault_and_repeats_nothing(client, fake_github, path, sent, error):
    fake_github()
    response = client.post(path, **sent)
    assert response.status_code == 422
    assert response.json() == {"detail": [dict(zip(("type", "loc", "msg"), error))]}  # no `input`, no `ctx`
    assert not any(text in response.text for text in ("SENT", "secret", "A-Za-z"))
    assert len(response.content) < 200


def test_unlisted_error_types_get_a_fixed_message():
    error = {"type": "value_error", "loc": ("body", "x"), "msg": "Value error, SENT", "input": "SENT", "ctx": {"error": ValueError("SENT")}}
    response = asyncio.run(hide_input_in_validation_errors(None, RequestValidationError([error])))
    assert json.loads(response.body) == {"detail": [{"type": "value_error", "loc": ["body", "x"], "msg": "Invalid value"}]}


# S36b: the name of an unknown key comes back in `loc`, so a long one is cut to its first 64 characters
@pytest.mark.parametrize("name, named", [
    ("a" * 60_000, "a" * 64),  # fits under the body limit: the answer was about 60 KB
    ("b" * 64, "b" * 64),
    ("c" * 65, "c" * 64),
    ("d" * 63 + "😀" + "d" * 9, "d" * 63 + "😀"),  # cut by characters: the emoji is the 64th and stays whole
], ids=["60,000 characters", "64 stay whole", "65 are cut", "emoji as the 64th"])
def test_long_unknown_key_name_is_cut_in_the_answer(client, name, named):
    response = client.post("/leads/", json={**LEAD, name: 1})
    assert response.status_code == 422
    answer = json.loads(response.content.decode("utf-8"))  # the bytes themselves, read strictly
    assert answer == {"detail": [{"type": "extra_forbidden", "loc": ["body", named], "msg": "Extra inputs are not permitted"}]}
    assert len(response.content) < 200


def test_every_name_of_every_error_is_cut():
    # Called directly: a request of today puts a long name only in the second place of an `extra_forbidden` error.
    errors = [{"type": "missing", "loc": ("body", letter * 70, 3, letter.upper() * 70), "msg": "Field required"} for letter in "km"]
    response = asyncio.run(hide_input_in_validation_errors(None, RequestValidationError(errors)))
    assert [error["loc"] for error in json.loads(response.body)["detail"]] == [["body", "k" * 64, 3, "K" * 64], ["body", "m" * 64, 3, "M" * 64]]


# S36c: every unknown key is an error of its own, so an answer lists the first 32 errors and then says that there were more
@pytest.mark.parametrize("lead, unknown, more", [
    (LEAD, 5_000, True),  # a body of 55 KB: the answer was 440 KB
    (LEAD, 32, False),
    (LEAD, 33, True),
    ({}, 30, True),  # with the three fields that are missing: 33 errors, the missing ones first
    ({}, 0, False),
], ids=["5,000 unknown keys", "32 are all listed", "33 are cut", "33 of two kinds", "3 are all listed"])
def test_answer_lists_the_first_32_errors_and_says_when_there_were_more(client, lead, unknown, more):
    names = [f"{n:04}" for n in range(unknown)]
    response = client.post("/leads/", json={**lead, **dict.fromkeys(names, 1)})
    assert response.status_code == 422
    errors = [{"type": "missing", "loc": ["body", field], "msg": "Field required"} for field in LEAD if field not in lead]
    errors += [{"type": "extra_forbidden", "loc": ["body", name], "msg": "Extra inputs are not permitted"} for name in names]
    assert response.json() == {"detail": errors[:32] + [{"type": "more_errors", "loc": [], "msg": "Further errors are not listed"}] * more}
    assert len(response.content) < 6_000


# S37, case 1: shallow invalid nesting is a normal validation error; the new S16c limit refuses deeper JSON first.
def nested(depth, key="title"):
    return json.dumps({**LEAD, key: None}).replace("null", "[" * depth + "]" * depth)


@pytest.mark.parametrize("depth, key, expected", [
    (50, "title", (422, {"detail": [{"type": "string_type", "loc": ["body", "title"], "msg": "Input should be a valid string"}]})),
    (63, "title", (422, {"detail": [{"type": "string_type", "loc": ["body", "title"], "msg": "Input should be a valid string"}]})),
    (2_000, "title", (400, {"detail": "JSON nesting depth exceeded"})),
    (2_000, "tech_stack", (400, {"detail": "JSON nesting depth exceeded"})),
    (2_000, "unknown", (400, {"detail": "JSON nesting depth exceeded"})),
])
def test_deeply_nested_body_is_refused_not_a_crash(client, depth, key, expected):
    response = client.post("/leads/", content=nested(depth, key), headers=AS_JSON)
    assert (response.status_code, response.json()) == expected
    listed = client.get("/leads/")
    assert (listed.status_code, listed.json()) == (200, [])


def test_body_too_deep_for_the_json_parser_gets_a_fixed_400(client, monkeypatch):
    # This body is larger than the normal limit, so raise it to prove the depth guard runs before the JSON parser.
    monkeypatch.setattr(settings, "MAX_BODY_BYTES", 4_000_000)
    response = client.post("/leads/", content=nested(1_000_000), headers=AS_JSON)
    assert (response.status_code, response.json()) == (400, {"detail": "JSON nesting depth exceeded"})
    listed = client.get("/leads/")
    assert (listed.status_code, listed.json()) == (200, [])


def test_body_is_not_parsed_where_no_body_is_expected(client, fake_github):
    # Parsed, this body would be a 422. (It was a 2 MB nested one until S16a, which now answers that with 413.)
    fake_github()
    assert client.post("/leads/sync", content="{oops", headers=AS_JSON).status_code == 200
    assert client.request("GET", "/leads/", content="{oops", headers=AS_JSON).status_code == 200


# S37b: half of a UTF-16 pair (a lone surrogate) is refused like any other wrong value.
# It was a 500 while the 422 answer repeated the input: the half cannot be written as UTF-8.
# Sent as bytes, because the test client cannot write it either. An unknown key is not named in `loc`.
def lone_surrogate(**fields):
    return json.dumps({**LEAD, **fields}).replace("HALF", "\\ud800").encode()


@pytest.mark.parametrize("fields, loc", [
    ({"title": "HALF"}, ["body", "title"]),
    ({"author": "HALF"}, ["body", "author"]),
    ({"tech_stack": ["python", "HALF"]}, ["body", "tech_stack", 1]),
    ({"url": "https://example.com/HALF"}, ["body", "url"]),
    ({"HALF": 1}, ["body"]),
])
def test_lone_surrogate_is_refused_not_a_crash(client, fields, loc):
    response = client.post("/leads/", content=lone_surrogate(**fields), headers=AS_JSON)
    assert response.status_code == 422
    assert response.json() == {"detail": [{"type": "string_unicode", "loc": loc, "msg": "Invalid value"}]}
    listed = client.get("/leads/")
    assert (listed.status_code, listed.json()) == (200, [])


# S40a: no control or invisible formatting character in lead text (Unicode categories Cc, Cf, Zl, Zp). A direction
# override shows a title reversed, a zero-width space makes one that looks empty, and a NUL, a terminal escape or a
# line break reaches whatever prints the text. Refused, not removed. The outer spaces and line ends go first.
NOT_PLAIN = {
    "direction override": "\u202eevil\u202c",
    "zero-width space alone": "\u200b",
    "NUL, escape and line break": "a\x00b\x1b[2J\r\nINJECT",
    "tab inside": "a\tb",
    "line separator inside": "a\u2028b",
    "paragraph separator inside": "a\u2029b",
    # S40b: the two joiners pass between two other characters and nowhere else, judged once the text is trimmed.
    "joiner alone": "\u200d",
    "both joiners alone": "\u200c\u200d",
    "joiner first once trimmed": " \u200dab",
    "non-joiner first": "\u200cab",
    "joiner last": "ab\u200d",
    "non-joiner last once trimmed": "ab\u200c\n",
    "two joiners in a row": "a\u200d\u200db",
    "joiner next to non-joiner": "a\u200c\u200db",
    # S40b: the rest of the format characters stays refused, also between two others.
    "byte order mark": "a\ufeffb",
    "direction mark": "a\u200eb",
    "tag character": "a\U000e0067b",
    "zero-width space next to a joiner": "a\u200d\u200bb",
}
CONTROL = {"type": "text_has_control_characters", "msg": "Text should not contain control or invisible formatting characters"}


@pytest.mark.parametrize("text", NOT_PLAIN.values(), ids=NOT_PLAIN)
@pytest.mark.parametrize("field, loc", [("title", ["title"]), ("source", ["source"]), ("author", ["author"]), ("tech_stack", ["tech_stack", 1])])
def test_control_characters_are_refused_in_every_lead_text_and_not_repeated(client, field, loc, text):
    response = client.post("/leads/", json={**LEAD, field: ["python", text] if field == "tech_stack" else text})
    assert response.status_code == 422
    # No `input`, no `ctx`, and a sentence that is the same for every value: neither the text nor the character.
    assert response.json() == {"detail": [{**CONTROL, "loc": ["body", *loc]}]}
    assert client.get("/leads/").json() == []


def test_control_character_error_itself_holds_no_value():
    # As the sync meets it, without the route's filter for 422 answers.
    with pytest.raises(ValidationError) as refused:
        LeadCreate(**{**LEAD, "title": "\u202eevil\u202c"})
    assert refused.value.errors(include_input=False, include_url=False) == [{**CONTROL, "loc": ("title",)}]


@pytest.mark.parametrize("sent, stored", [
    ("Se\u00f1or \u00c5sa \u65e5\u672c\u8a9e \N{ROCKET} \N{HEAVY BLACK HEART}\ufe0f", None),  # the last: a variation selector, a mark
    ("title\n", "title"),
    ("\t title\u2028\r\n", "title"),
    # S40b: a joiner between two other characters is part of the text. In the flag it follows a variation selector.
    ("\N{MAN}\u200d\N{WOMAN}\u200d\N{GIRL}", None),
    ("\N{WAVING WHITE FLAG}\ufe0f\u200d\N{RAINBOW}", None),
    ("\u0645\u06cc\u200c\u062e\u0648\u0627\u0647\u0645", None),
], ids=["accents, other scripts and emoji", "line end", "tab and line ends around", "family emoji", "rainbow flag", "Persian word"])
def test_plain_text_is_stored_and_outer_line_ends_are_removed_before_the_rule(client, sent, stored):
    stored = stored or sent
    created = client.post("/leads/", json={**LEAD, "title": sent, "author": sent, "tech_stack": [sent]})
    assert created.status_code == 200
    (lead,) = client.get("/leads/").json()
    assert (lead["title"], lead["source"], lead["author"], lead["tech_stack"]) == (stored, "manual", stored, [stored])
    provider_lead = LeadCreate.model_validate({**LEAD, "title": sent, "source": sent, "author": sent, "tech_stack": [sent]})
    assert (provider_lead.title, provider_lead.source, provider_lead.author, provider_lead.tech_stack) == (
        stored, stored, stored, [stored],
    )


def test_rows_stored_before_the_rule_are_still_listed(client, session_factory):
    old = "".join(NOT_PLAIN.values())
    store(session_factory, url="https://example.com/old", title=old, source=old, author=old, tech_stack=[old])
    listed = client.get("/leads/")
    assert listed.status_code == 200
    assert [(lead["title"], lead["source"], lead["author"], lead["tech_stack"]) for lead in listed.json()] == [(old, old, old, [old])]


# S40d: text that draws nothing but is made of letters, symbols or marks is accepted. A choice, not an oversight: a
# blank-looking title is a nuisance and none of the threats of S40a, and no list of such characters can be complete
# (fonts decide it). The categories are pinned, so a Unicode version that moves one into a refused one is noticed.
LOOKS_BLANK = {
    "Hangul filler": ("\u3164", "Lo"),
    "Hangul choseong filler": ("\u115f", "Lo"),
    "Hangul jungseong filler": ("\u1160", "Lo"),
    "halfwidth Hangul filler": ("\uffa0", "Lo"),
    "blank Braille pattern": ("\u2800", "So"),
    "combining grapheme joiner": ("\u034f", "Mn"),
    "variation selector": ("\ufe0f", "Mn"),
}


@pytest.mark.parametrize("character, category", LOOKS_BLANK.values(), ids=LOOKS_BLANK)
def test_text_that_looks_blank_but_is_a_letter_symbol_or_mark_is_accepted(client, character, category):
    assert unicodedata.category(character) == category
    created = client.post("/leads/", json={**LEAD, "title": character})
    assert (created.status_code, created.json()["title"]) == (200, character)
    assert [lead["title"] for lead in client.get("/leads/").json()] == [character]


# S9a: the lead list is read a page at a time, `limit` leads from `offset` on, never the whole table in one answer.
# The order is total (newest first, then the higher id), so pages neither repeat a lead nor leave one out. The answer
# is still a bare list: a full page is how a caller learns that there may be more.
MOMENT = datetime(2026, 1, 1)


def seed(session_factory, *moments):
    """One row for each `created_at` given, with the ids 1, 2, 3 and so on, straight into the database."""

    async def add():
        async with session_factory() as db:
            db.add_all(
                Lead(id=number, title="Old row", url=f"https://example.com/{number}", source="manual", tech_stack=[], created_at=moment)
                for number, moment in enumerate(moments, 1)
            )
            await db.commit()

    asyncio.run(add())


def page(client, query=""):
    response = client.get(f"/leads/?{query}")
    assert response.status_code == 200, response.text
    return [lead["id"] for lead in response.json()]


# Lead 1 is the newest; leads 2 to 6 are of one moment, as the leads of one sync are.
ORDER = [1, 6, 5, 4, 3, 2]


@pytest.mark.parametrize("query, ids", [
    ("", ORDER),
    ("limit=2", ORDER[:2]),
    ("limit=2&offset=2", ORDER[2:4]),
    ("limit=1&offset=5", ORDER[5:]),
    ("offset=4", ORDER[4:]),
    ("limit=500", ORDER),
    ("offset=6", []),  # past the end: an empty page, not an error
    ("offset=1000000", []),
    ("limit=1&limit=2", ORDER[:2]),  # sent twice: the last one counts
    ("LIMIT=1&page=2", ORDER),  # a name the route does not know is not read
])
def test_lead_list_is_one_page_of_a_total_order(client, session_factory, query, ids):
    seed(session_factory, MOMENT + timedelta(days=1), *[MOMENT] * 5)
    assert page(client, query) == ids


def test_pages_of_leads_from_one_moment_hold_every_lead_once(client, session_factory):
    seed(session_factory, *[MOMENT] * 7)
    pages = [page(client, f"limit=3&offset={offset}") for offset in (0, 3, 6)]
    assert pages == [[7, 6, 5], [4, 3, 2], [1]] and sum(pages, []) == page(client)


def test_lead_list_holds_100_leads_unless_asked_and_500_at_most(client, session_factory):
    seed(session_factory, *[MOMENT] * 501)
    assert page(client) == list(range(501, 401, -1))
    assert page(client, "limit=500") == list(range(501, 1, -1))


MANY_DIGITS = "9" * 40  # a whole number, and more than SQLite can hold: unbounded it was an `OverflowError`, a 500


@pytest.mark.parametrize("query, error", [
    ("limit=0", ("greater_than_equal", "limit", "Input should be greater than or equal to 1")),
    ("limit=-1", ("greater_than_equal", "limit", "Input should be greater than or equal to 1")),
    ("limit=501", ("less_than_equal", "limit", "Input should be less than or equal to 500")),
    (f"limit={MANY_DIGITS}", ("less_than_equal", "limit", "Input should be less than or equal to 500")),
    ("offset=-1", ("greater_than_equal", "offset", "Input should be greater than or equal to 0")),
    ("offset=1000001", ("less_than_equal", "offset", "Input should be less than or equal to 1000000")),
    (f"offset={MANY_DIGITS}", ("less_than_equal", "offset", "Input should be less than or equal to 1000000")),
    ("limit=abc", ("int_parsing", "limit", "Invalid value")),
    ("limit=2.5", ("int_parsing", "limit", "Invalid value")),
    ("limit=", ("int_parsing", "limit", "Invalid value")),
    ("offset=", ("int_parsing", "offset", "Invalid value")),
    ("limit=" + "9" * 5_000, ("int_parsing_size", "limit", "Invalid value")),  # too long for Python to read as a number
])
def test_page_outside_its_bounds_is_refused_and_the_value_is_not_repeated(client, session_factory, query, error):
    seed(session_factory, MOMENT)
    response = client.get(f"/leads/?{query}")
    assert response.status_code == 422
    # The whole answer: no `input`, no `ctx`. The sentence of a bound names the bound, which is ours, not what was sent.
    kind, name, sentence = error
    assert response.json() == {"detail": [{"type": kind, "loc": ["query", name], "msg": sentence}]}


# S16a: a request that declares a body above MAX_BODY_BYTES gets a fixed 413 before the body is read
LIMIT = 65_536
TOO_LARGE = {"detail": "Request body too large"}


def padded(size):
    """A valid lead of exactly `size` bytes: JSON allows spaces after the value."""
    return json.dumps(LEAD).ljust(size)


@pytest.mark.parametrize("method, path", [("POST", "/leads/"), ("POST", "/leads/sync"), ("GET", "/leads/"), ("PUT", "/no-such-path")])
def test_oversized_body_is_refused_on_every_route(client, fake_github, method, path):
    github = fake_github()
    response = client.request(method, path, content=padded(LIMIT + 1), headers=AS_JSON)
    assert (response.status_code, response.json()) == (413, TOO_LARGE)
    assert len(response.content) < 100
    assert github.calls == []
    assert client.get("/leads/").json() == []


def test_body_limit_is_exact(client):
    assert client.post("/leads/", content=padded(LIMIT), headers=AS_JSON).status_code == 200
    assert client.post("/leads/", content=padded(LIMIT + 1), headers=AS_JSON).status_code == 413
    assert len(client.get("/leads/").json()) == 1


def test_json_nesting_above_the_fixed_limit_is_refused(client):
    nested = "[" * 65 + "0" + "]" * 65
    response = client.post("/leads/", content=nested, headers=AS_JSON)
    assert (response.status_code, response.json()) == (400, {"detail": "JSON nesting depth exceeded"})


def test_json_depth_guard_carries_string_escape_state_across_chunks():
    guard = JSONDepthGuard(maximum=1)
    assert guard.feed(b'{"x":"' + bytes([0x5C]))
    assert guard.feed(b'"[[{')
    assert guard.feed(b'"}')

    guard = JSONDepthGuard(maximum=2)
    assert guard.feed(b'[[')
    assert not guard.feed(b'[')


def test_brackets_inside_a_json_string_do_not_count_toward_nesting(client):
    response = client.post(
        "/leads/",
        json={"title": 'a' + '[{}]' * 40, "url": "https://example.com/gig/1", "source": "manual"},
    )
    assert response.status_code == 200


@pytest.mark.parametrize("declared, status, body_asked_for", [(LIMIT + 1, 413, False), (LIMIT, 422, True)])
def test_oversized_body_is_never_read(client, declared, status, body_asked_for):
    # Straight to the app, with only a declared length: the test client would hand the body over unasked.
    asked, sent = [], []

    async def receive():
        asked.append("body")
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "scheme": "http",
        "path": "/leads/", "raw_path": b"/leads/", "query_string": b"", "root_path": "",
        "headers": [(b"host", HOST.encode()), (b"content-type", b"application/json"), (b"content-length", str(declared).encode())],
        "client": ("127.0.0.1", 50_000), "server": ("127.0.0.1", 8000),
    }
    asyncio.run(app(scope, receive, send))
    assert (sent[0]["status"], bool(asked)) == (status, body_asked_for)


def test_oversized_body_keeps_the_origin_rules(client):
    # Another site's write still gets its 403, and the dashboard's browser may read the 413.
    assert client.post("/leads/", content=padded(LIMIT + 1), headers={**AS_JSON, "Origin": EVIL}).status_code == 403
    allowed = client.post("/leads/", content=padded(LIMIT + 1), headers={**AS_JSON, "Origin": ALLOWED})
    assert (allowed.status_code, allowed.headers["access-control-allow-origin"]) == (413, ALLOWED)


@pytest.mark.parametrize("declared, status", [
    ("0065537", 413), ("9" * 5_000, 413), ("0065536", 200),
    # Not a plain number: not judged here, and never a crash. Counting the bytes that really arrive is S16b.
    ("abc", 200), ("-1", 200), ("+65537", 200), ("65537, 65537", 200), ("", 200),
])
def test_declared_length_is_judged_only_when_it_is_a_plain_number(client, declared, status):
    assert client.post("/leads/", content=json.dumps(LEAD), headers={**AS_JSON, "Content-Length": declared}).status_code == status


def test_body_limit_defaults_to_64_kb(defaults):
    assert defaults.MAX_BODY_BYTES == settings.MAX_BODY_BYTES == LIMIT


@pytest.mark.parametrize(("field", "maximum"), [
    ("BODY_TIMEOUT_SECONDS", 300),
    ("MAX_BODY_BYTES", 10_485_760),
    ("SYNC_COOLDOWN_SECONDS", 3_600),
    ("MANUAL_LEADS_PER_MINUTE", 300),
])
def test_settings_enforce_upper_bounds_without_echoing_input(field, maximum):
    assert getattr(Settings(_env_file=None, **{field: maximum}), field) == maximum

    with pytest.raises(ValidationError) as refused:
        Settings(_env_file=None, **{field: maximum + 1})

    shown = f"{refused.value} {refused.value!r}"
    assert field in shown and str(maximum + 1) not in shown


def test_manual_lead_rate_limit_defaults_to_30_per_minute(defaults):
    assert defaults.MANUAL_LEADS_PER_MINUTE == settings.MANUAL_LEADS_PER_MINUTE == 30


@pytest.mark.parametrize("size", ["0", "-1", "64", "32767", "64KB"])
def test_body_limit_has_a_floor(size):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, MAX_BODY_BYTES=size)


def test_body_limit_floor_still_fits_the_fullest_lead(client, monkeypatch):
    floor = Settings.model_fields["MAX_BODY_BYTES"].metadata[0].ge
    monkeypatch.setattr(settings, "MAX_BODY_BYTES", floor)
    fullest = {"title": "😀" * 255, "source": "manual", "author": "😀" * 255, "tech_stack": ["😀" * 50] * 20, "url": "https://example.com/".ljust(255, "a")}
    body = json.dumps(fullest)  # the longest spelling: every character as two `\uXXXX`
    assert len(body) < floor
    assert client.post("/leads/", content=body, headers=AS_JSON).status_code == 200


# S16b: the bytes that really arrive are counted too, so a body without a usable `Content-Length` meets the same limit
def pieces(size, each=16_384):
    """A valid lead of `size` bytes, cut up the way a chunked body arrives."""
    body = padded(size).encode()
    return [body[start:start + each] for start in range(0, size, each)]


class SkippedWaits(selectors.DefaultSelector):
    """For a test's event loop: instead of waiting for the next timer, the clock is moved to it."""
    clock = 0.0

    def select(self, timeout=None):
        self.clock += timeout or 0
        return super().select(0 if timeout else timeout)


def skipping_loop():
    skipped = SkippedWaits()
    loop = asyncio.SelectorEventLoop(skipped)
    loop.time = lambda: skipped.clock
    return loop


# 1.5b: seconds of real time the app has to answer a call that gives no `waits`. Below the limit that ends the whole
# run (`faulthandler_timeout` in `pytest.ini`), so a call that hangs fails its own test, with a sentence.
ANSWER_WITHIN = 5


def call_app(body, headers=None, method="POST", path="/leads/", target=app, waits=None):
    """Call the app as a server does, one piece of the body per `receive`. The test client always declares a length.

    `waits` holds the seconds before each piece is handed over (None: never), on a clock that skips the waiting.
    Without `waits` the clock is the real one, and a call not ended within `ANSWER_WITHIN` seconds fails here.
    `.raw` is the answer's header list as it was sent: a header that is there twice is there twice. `.body` is its bytes.
    A header given as None is left out: `Host` is sent unless it is.
    `.error` is what the app raised after it had sent something. With nothing sent, that error is raised here.
    """
    headers = {"Host": HOST, **AS_JSON, **(headers or {})}
    asked, sent, cancelled, left = [], [], [], []
    guard = None

    async def receive():
        asked.append("piece")
        wait = waits[len(asked) - 1] if waits and len(asked) <= len(waits) else 0
        try:
            await (asyncio.Event().wait() if wait is None else asyncio.sleep(wait))
        except asyncio.CancelledError:
            cancelled.append("read")
            raise
        if len(asked) > len(body):
            return {"type": "http.disconnect"}
        return {"type": "http.request", "body": body[len(asked) - 1], "more_body": len(asked) < len(body)}

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method, "scheme": "http",
        "path": path, "raw_path": path.encode(), "query_string": b"", "root_path": "",
        "headers": [(name.lower().encode(), value.encode()) for name, value in headers.items() if value is not None],
        "client": ("127.0.0.1", 50_000), "server": ("127.0.0.1", 8000),
    }
    async def run():
        nonlocal guard
        try:
            if waits:
                await asyncio.wait_for(target(scope, receive, send), 3_600)  # a broken deadline fails a test, not hangs it
            else:
                async with asyncio.timeout(ANSWER_WITHIN) as guard:
                    await target(scope, receive, send)
        finally:
            left.extend(asyncio.all_tasks() - {asyncio.current_task()})

    with asyncio.Runner(loop_factory=skipping_loop if waits else None) as runner:
        try:
            runner.run(run())
            error = None
        except Exception as raised:
            error = raised
        clock = runner.get_loop().time()
    if guard is not None and guard.expired():  # the guard's own end, not a `TimeoutError` of the app: that one is `.error`
        pytest.fail(f"the app did not answer within {ANSWER_WITHIN} seconds")
    if not sent:  # 1.6: no answer to build a result from; the app's own error leaves as it came, the reason a test needs
        if error is not None:
            raise error
        pytest.fail("the app sent nothing")
    answer = b"".join(message.get("body", b"") for message in sent[1:])
    return SimpleNamespace(
        status=sent[0]["status"], headers=dict(sent[0]["headers"]), json=json.loads(answer) if answer.startswith(b"{") else None,
        asked=len(asked), messages=len(sent), error=error, clock=clock, cancelled=cancelled, left=len(left),
        connection=[value for name, value in sent[0]["headers"] if name.lower() == b"connection"],
        raw=list(sent[0]["headers"]), body=answer,
    )


def test_call_app_fails_by_itself_when_the_app_does_not_answer_in_time(monkeypatch, pytestconfig):
    async def never_answers(scope, receive, send):
        await asyncio.Event().wait()

    async def answers_and_runs_out_of_time_itself(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        raise TimeoutError(MARKER)

    assert ANSWER_WITHIN < float(pytestconfig.getini("faulthandler_timeout"))  # the call fails before the run is ended
    monkeypatch.setitem(globals(), "ANSWER_WITHIN", 0.05)
    with pytest.raises(pytest.fail.Exception, match="the app did not answer within 0.05 seconds"):
        call_app([], target=never_answers)
    assert str(call_app([], target=answers_and_runs_out_of_time_itself).error) == MARKER  # the app's own: handed back


# 1.6: a result is built from the first message sent. With none, the `IndexError` of the empty list used to come out
# in place of the reason; now the app's own error does, the very object, and an app that only returned gets a sentence.
def test_call_app_raises_the_apps_own_error_when_nothing_was_sent():
    first = RuntimeError(MARKER)

    async def raises_before_it_sends(scope, receive, send):
        raise first

    with pytest.raises(RuntimeError) as raised:
        call_app([], target=raises_before_it_sends)
    assert raised.value is first and (first.__cause__, first.__context__, first.__suppress_context__) == (None, None, False)


def test_call_app_fails_with_a_sentence_when_the_app_sent_nothing_and_raised_nothing():
    async def only_returns(scope, receive, send):
        pass

    with pytest.raises(pytest.fail.Exception, match="the app sent nothing"):
        call_app([], target=only_returns)


@pytest.mark.parametrize("headers, size, status, asked, stored", [
    ({}, 2 * LIMIT, 413, 5, 0),  # stopped at the piece that passes the limit: the last three are never asked for
    ({}, LIMIT + 1, 413, 5, 0),
    ({}, LIMIT, 200, 4, 1),
    ({"Content-Length": "10"}, 2 * LIMIT, 413, 5, 0),  # a declared length is not believed
    ({"Content-Length": "abc"}, 2 * LIMIT, 413, 5, 0),
    ({"Content-Length": "-1"}, 2 * LIMIT, 413, 5, 0),
    ({"Content-Length": "abc"}, 100, 200, 1, 1),
    ({"Content-Length": "100"}, 100, 200, 1, 1),
])
def test_body_is_counted_as_it_arrives(client, headers, size, status, asked, stored):
    answer = call_app(pieces(size), headers)
    assert (answer.status, answer.asked, answer.error) == (status, asked, None)
    assert (answer.json == TOO_LARGE) == (status == 413)
    assert len(client.get("/leads/").json()) == stored


@pytest.mark.parametrize("method, path", [("POST", "/leads/sync"), ("GET", "/leads/")])
def test_undeclared_body_is_left_unread_where_none_is_expected(client, fake_github, method, path):
    fake_github()
    answer = call_app(pieces(2 * LIMIT), method=method, path=path)
    assert (answer.status, answer.asked) == (200, 0)


def test_counted_body_keeps_the_origin_rules(client):
    foreign = call_app(pieces(2 * LIMIT), {"Origin": EVIL})
    assert (foreign.status, foreign.asked) == (403, 0)
    allowed = call_app(pieces(2 * LIMIT), {"Origin": ALLOWED})
    assert (allowed.status, allowed.headers[b"access-control-allow-origin"]) == (413, ALLOWED.encode())


@pytest.mark.parametrize("catches, messages", [(False, 1), (True, 2)])
def test_limit_passed_after_the_answer_began_cannot_become_a_413(catches, messages):
    # No route here answers before it has read the body. For one that did, the reading still stops; the error
    # goes on to the server, which closes the connection, or the route catches it and ends its own answer.
    async def answers_first(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        try:
            while (await receive()).get("more_body"):
                pass
        except BodyTooLarge:
            if not catches:
                raise
        await send({"type": "http.response.body", "body": b"done"})

    answer = call_app(pieces(2 * LIMIT), target=BodyLimitMiddleware(answers_first))
    assert (answer.status, answer.messages, answer.asked) == (200, messages, 5)
    assert isinstance(answer.error, BodyTooLarge) is not catches


# S16d: the 413 closes the connection. Left open, uvicorn takes in and throws away the rest of the refused body,
# however long, and the connection loses its idle timeout (seen by driving both of its HTTP classes with no socket).
@pytest.mark.parametrize("body, headers, status, closes", [
    ([], {"Content-Length": str(LIMIT + 1)}, 413, True),  # declared too large
    (pieces(2 * LIMIT), {}, 413, True),  # counted too large
    (pieces(100), {}, 200, False),
    ([b"{}"], {}, 422, False),
    (pieces(100), {"Origin": EVIL}, 403, True),  # S16h, below
    (pieces(100), {"Host": "evil.example"}, 400, True),  # S10b, at the end
])
def test_only_the_413_the_foreign_403_and_the_wrong_host_400_close_the_connection(client, body, headers, status, closes):
    answer = call_app(body, headers)
    assert (answer.status, answer.headers.get(b"connection")) == (status, b"close" if closes else None)


# S16e: the whole body must be read within BODY_TIMEOUT_SECONDS of the first read, or the request is ended with 408.
# Nothing in uvicorn ends a request whose body trickles in: its only timer is for idle keep-alive connections.
TOO_SLOW = {"detail": "Request body took too long"}
SMALL = pieces(100, each=20)  # a valid lead in five pieces


@pytest.mark.parametrize("waits, asked", [
    ([0, None], 2),  # stalls after the first piece
    ([None], 1),  # never sends any of it
    ([12] * 5, 3),  # each piece comes soon enough, the whole does not: one deadline for the body, not one per piece
])
def test_body_that_takes_too_long_is_ended(client, waits, asked):
    answer = call_app(SMALL, waits=waits)
    assert (answer.status, answer.json, answer.headers.get(b"connection")) == (408, TOO_SLOW, b"close")
    assert (answer.asked, answer.clock, answer.error) == (asked, 30, None)
    assert (answer.cancelled, answer.left) == (["read"], 0)  # the waiting read is ended and no task is left behind
    assert client.get("/leads/").json() == []


def test_body_deadline_is_read_for_each_request(client, monkeypatch):
    monkeypatch.setattr(settings, "BODY_TIMEOUT_SECONDS", 7)
    answer = call_app(SMALL, waits=[0, None])
    assert (answer.status, answer.clock) == (408, 7)


def test_slow_body_inside_the_deadline_is_read_to_its_end(client):
    answer = call_app([b"{", b"}"], waits=[10, 10])
    assert (answer.status, answer.asked, answer.clock, answer.cancelled) == (422, 2, 20, [])


def test_body_deadline_ends_with_the_body():
    # Once the last piece is read, waiting on `receive` is waiting for the client to hang up: that is not timed.
    async def waits_for_the_hang_up(scope, receive, send):
        while (await receive())["type"] != "http.disconnect":
            pass
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"done"})

    answer = call_app([b"{}"], target=BodyLimitMiddleware(waits_for_the_hang_up), waits=[0, 100])
    assert (answer.status, answer.clock, answer.error) == (200, 100, None)


def test_body_deadline_defaults_to_30_seconds(defaults):
    assert defaults.BODY_TIMEOUT_SECONDS == settings.BODY_TIMEOUT_SECONDS == 30


@pytest.mark.parametrize("seconds", ["0", "-1", "4", "soon"])
def test_body_deadline_has_a_floor(seconds):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, BODY_TIMEOUT_SECONDS=seconds)


# S16f: any answer that goes out while a request body is unread closes the connection, as the 413 and 408 do.
# A route that never reads gives the size limit and the deadline nothing to act on, and uvicorn would take in the rest.
CHUNKED = {"Transfer-Encoding": "chunked"}
CLOSE = [b"close"]


@pytest.mark.parametrize("method, path, headers, body, status, asked, connection", [
    # a body the route never reads
    ("GET", "/leads/", CHUNKED, pieces(2 * LIMIT), 200, 0, CLOSE),
    ("POST", "/leads/sync", CHUNKED, pieces(2 * LIMIT), 200, 0, CLOSE),
    ("GET", "/leads/", {"Content-Length": "5"}, [b"{   }"], 200, 0, CLOSE),  # small, but it may not have arrived yet
    ("GET", "/leads/", {"Content-Length": "abc"}, [], 200, 0, CLOSE),  # not a number: unsure, so close
    ("GET", "/leads/", {"Content-Length": ""}, [], 200, 0, CLOSE),
    ("GET", "/leads/", {"Content-Length": "0", **CHUNKED}, [], 200, 0, CLOSE),  # both: the server follows `chunked`
    # no body: the dashboard's page load and its sync keep their connection
    ("GET", "/leads/", {}, [], 200, 0, []),
    ("POST", "/leads/sync", {}, [], 200, 0, []),
    ("POST", "/leads/sync", {"Content-Length": "0"}, [], 200, 0, []),
    ("GET", "/leads/", {"Content-Length": "00"}, [], 200, 0, []),
    # a body read to its end
    ("POST", "/leads/", {"Content-Length": "100"}, pieces(100), 200, 1, []),
    ("POST", "/leads/", CHUNKED, SMALL, 200, 5, []),
    ("POST", "/leads/", {"Content-Length": "2"}, [b"{}"], 422, 1, []),
    # the refusals: still one header, not two
    ("POST", "/leads/", {"Content-Length": str(LIMIT + 1)}, [], 413, 0, CLOSE),
    ("POST", "/leads/", CHUNKED, pieces(2 * LIMIT), 413, 5, CLOSE),
])
def test_answer_closes_the_connection_only_while_a_body_is_unread(client, fake_github, method, path, headers, body, status, asked, connection):
    fake_github()
    answer = call_app(body, headers, method=method, path=path)
    assert (answer.status, answer.asked, answer.connection) == (status, asked, connection)


def test_slow_body_refusal_closes_the_connection_once(client):
    answer = call_app(SMALL, waits=[0, None])
    assert (answer.status, answer.connection) == (408, CLOSE)


@pytest.mark.parametrize("own", [None, b"keep-alive", b"close"])
def test_answer_after_part_of_the_body_closes_with_one_header(own):
    async def reads_one_piece(scope, receive, send):
        await receive()
        headers = [(b"content-length", b"4")] + ([(b"Connection", own)] if own else [])
        await send({"type": "http.response.start", "status": 200, "headers": headers})
        await send({"type": "http.response.body", "body": b"done"})

    answer = call_app(SMALL, target=BodyLimitMiddleware(reads_one_piece))
    assert (answer.status, answer.asked, answer.connection) == (200, 1, CLOSE)


# S16h: the 403 for another site's write is given outside the layer that closes for an unread body, so it closes
# the connection itself. That site's page can make the browser send a body of any length behind the request.
@pytest.mark.parametrize("method, headers, body", [
    ("POST", CHUNKED, pieces(2 * LIMIT)),
    ("POST", {"Content-Length": "100"}, pieces(100)),
    ("POST", {"Content-Length": str(LIMIT + 1)}, []),  # the 403 comes before the 413
    ("POST", {}, []),  # no body: closed all the same, a refused origin gains nothing from a kept connection
    ("DELETE", {}, []),
])
def test_refused_foreign_write_closes_the_connection_and_reads_nothing(client, method, headers, body):
    answer = call_app(body, {"Origin": EVIL, **headers}, method=method)
    assert (answer.status, answer.asked, answer.connection) == (403, 0, CLOSE)
    assert client.get("/leads/").json() == []


@pytest.mark.parametrize("method, origin, body", [
    ("POST", ALLOWED, pieces(100)),
    ("GET", ALLOWED, []),
    ("GET", EVIL, []),  # a safe method is not refused
])
def test_allowed_origin_and_safe_methods_keep_their_connection(client, method, origin, body):
    answer = call_app(body, {"Origin": origin}, method=method)
    assert (answer.status, answer.asked, answer.connection) == (200, len(body), [])


# S16g, S17: neither the app nor uvicorn ends a connection that is slow before the body, and the API has no login.
# How the server is run decides both, so the README's run advice is checked, and it may name only options uvicorn has.
def test_readme_run_advice_names_only_real_uvicorn_options():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    run_section = readme.split("### 3. Run the API Engine")[1].split("\n##")[0]
    commands = [line for line in readme.splitlines() if line.strip().startswith("uvicorn ")]
    named = set(re.findall(r"--[a-z][a-z0-9-]*", "\n".join([run_section, *commands])))
    real = {name for option in uvicorn_command.params for name in (*option.opts, *option.secondary_opts)}
    assert named - real == set()
    assert {"--reload", "--host", "--limit-concurrency"} <= named
    assert "127.0.0.1" in run_section and "reverse proxy" in run_section
    assert "0.0.0.0" in run_section and not any("0.0.0.0" in command for command in commands)


# S10a: the API answers only under the names in `ALLOWED_HOSTS`. A hostile site can point a name of its own at this
# machine (DNS rebinding): its page then counts as same-origin, and neither CORS nor the origin check stands in its way.
WRONG = {"Host": "evil.example"}
HOST_REFUSED = {"detail": "Invalid host header"}

# S10c, at the end: the five headers every answer carries, written out here so that a changed value fails a test.
TABLE = {
    b"x-content-type-options": b"nosniff",
    b"x-frame-options": b"DENY",
    b"content-security-policy": b"frame-ancestors 'none'; base-uri 'none'; object-src 'none'; form-action 'self'",
    b"referrer-policy": b"no-referrer",
    b"cache-control": b"no-store",
}
DASHBOARD_TABLE = {
    **TABLE,
    b"content-security-policy": DASHBOARD_SECURITY_HEADERS["Content-Security-Policy"].encode(),
}


def carried(raw):
    """Every header of the table in a raw header list, with each value it has there: twice if it is there twice."""
    return sorted((name.lower(), value) for name, value in raw if name.lower() in TABLE)


def host_refused(response):
    """One fixed answer, JSON like every other refusal, and the connection is closed (S10b)."""
    answer = (response.status_code, response.headers.get("content-type"), response.text, response.headers.get("connection"))
    return answer == (400, "application/json", '{"detail":"Invalid host header"}', "close")


def behind():
    """Stands in for the app behind the host check: reads the body to its end, answers 200, and counts its calls."""
    calls = []

    async def inner(scope, receive, send):
        calls.append(scope["type"])
        while (await receive()).get("more_body"):
            pass
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    return inner, calls


def test_wrong_host_reads_nothing_stores_nothing_and_starts_no_sync(client, fake_github):
    github = fake_github()
    assert client.post("/leads/", json=LEAD).status_code == 200
    assert host_refused(client.get("/leads/", headers=WRONG))
    assert host_refused(client.post("/leads/", json={**LEAD, "url": "https://example.com/gig/2"}, headers=WRONG))
    assert host_refused(client.post("/leads/sync", headers=WRONG))
    assert github.calls == []
    assert [lead["url"] for lead in client.get("/leads/").json()] == [LEAD["url"]]


@pytest.mark.parametrize("host", [None, ""], ids=["no header", "empty header"])
@pytest.mark.parametrize("method, body", [("GET", []), ("POST", [json.dumps(LEAD).encode()])])
def test_missing_host_is_refused(client, method, body, host):
    answer = call_app(body, {"Host": host}, method=method)
    assert (answer.status, answer.asked) == (400, 0)
    assert client.get("/leads/").json() == []


@pytest.mark.parametrize("host", ["127.0.0.1", "127.0.0.1:8000", "localhost", "localhost:8000", "localhost:5500"])
def test_each_allowed_name_passes_with_and_without_a_port(client, host):
    assert client.get("/leads/", headers={"Host": host}).status_code == 200


@pytest.mark.parametrize("host", [
    "evil.example:8000", "127.0.0.1.evil.example", "localhost.evil.example", "evil.example.localhost", "xlocalhost",
    "localhost.",  # the same machine to a resolver, another name to the comparison
    "LOCALHOST", "Localhost:8000",  # compared as sent: browsers send lower case, a name typed in capitals is refused
    "127.1", "2130706433", "0.0.0.0", "[::1]", "[::ffff:127.0.0.1]",  # other spellings of this machine: not listed
    "127.0.0.1@evil.example", "evil.example@127.0.0.1", "localhost,evil.example", "localhost evil.example",
    "localhost/", "http://localhost", "localhost:8000:8000", "localhost:", "*",
])
def test_look_alike_host_is_refused(client, host):
    assert host_refused(client.get("/leads/", headers={"Host": host}))


# An IPv6 address is listed in its brackets, the form the comparison is handed. The default list does not hold one.
@pytest.mark.parametrize("host, status", [
    ("[::1]", 200), ("[::1]:8000", 200), ("::1", 400), ("[::1", 400), ("[0:0:0:0:0:0:0:1]", 400), ("localhost", 400),
])
def test_ipv6_host_is_listed_and_compared_in_its_brackets(host, status):
    (added,) = [layer for layer in app.user_middleware if layer.cls is HostCheckMiddleware]
    listed = Settings(_env_file=None, ALLOWED_HOSTS="[::1]").ALLOWED_HOSTS
    check = added.cls(behind()[0], **{**added.kwargs, "allowed_hosts": listed})
    assert call_app([], {"Host": host}, method="GET", target=check).status == status


# Without the check the router answered `/leads` with a 307 to `http://evil.example/leads/`: built from the header.
@pytest.mark.parametrize("method", ["GET", "POST"])
def test_slash_redirect_is_built_from_an_allowed_host_only(client, method):
    wrong = client.request(method, "/leads", headers=WRONG, follow_redirects=False)
    assert host_refused(wrong) and "location" not in wrong.headers
    for host in ["127.0.0.1:8000", "localhost"]:
        good = client.request(method, "/leads", headers={"Host": host}, follow_redirects=False)
        assert (good.status_code, good.headers["location"]) == (307, f"http://{host}/leads/")


def test_layers_are_in_their_order_and_the_host_check_has_no_www_redirect(client):
    # Outermost first. The headers layer (S10c) only adds to answers; of the layers that judge a request, the host
    # check is the first, then the origin check, CORS and the body limit. Innermost, the layer that answers an error
    # nobody caught (S44b): its 500 leaves through all the others.
    assert [(layer.cls, layer.args, layer.kwargs) for layer in app.user_middleware] == [
        (SecurityHeadersMiddleware, (), {}),
        (HostCheckMiddleware, (), {"allowed_hosts": settings.ALLOWED_HOSTS}),
        (BaseHTTPMiddleware, (), {"dispatch": reject_foreign_origin_writes}),
        (CORSMiddleware, (), app.user_middleware[3].kwargs),
        (BodyLimitMiddleware, (), {}),
        (UncaughtErrorMiddleware, (), {}),
    ]
    # Seen from outside: CORS has added nothing to the refusal, and the origin check has not answered in its place.
    read = client.get("/leads/", headers={**WRONG, "Origin": ALLOWED})
    assert host_refused(read) and "access-control-allow-origin" not in read.headers
    assert host_refused(client.post("/leads/", json=LEAD, headers={**WRONG, "Origin": EVIL}))
    # A name whose `www` form is listed is refused like any other, not sent on to that form. The library is told so,
    # and is the judge the layer asks; were it to redirect all the same, the layer would refuse (see S10b below).
    inner, calls = behind()
    www = HostCheckMiddleware(inner, allowed_hosts=["www.example.test"])
    assert (type(www.judge), www.judge.www_redirect, www.judge.allowed_hosts) == (TrustedHostMiddleware, False, ["www.example.test"])
    bare = call_app([], {"Host": "example.test"}, method="GET", target=www)
    assert (bare.status, bare.json, b"location" in bare.headers, calls) == (400, HOST_REFUSED, False, [])
    assert call_app([], {"Host": "www.example.test"}, method="GET", target=www).status == 200


def test_allowed_hosts_default_to_the_two_names_of_this_machine(defaults):
    assert defaults.ALLOWED_HOSTS == settings.ALLOWED_HOSTS == ["127.0.0.1", "localhost"]


def test_allowed_hosts_setting_reads_a_comma_list(monkeypatch):
    monkeypatch.setenv("ALLOWED_HOSTS", " LeadSense.Local , [::1],,127.0.0.1 ,")
    assert Settings(_env_file=None).ALLOWED_HOSTS == ["leadsense.local", "[::1]", "127.0.0.1"]
    assert Settings(_env_file=None, ALLOWED_HOSTS=["LOCALHOST ", ""]).ALLOWED_HOSTS == ["localhost"]


@pytest.mark.parametrize("value, entry", [
    ("*", "*"), ("localhost,*.example.com", "*.example.com"), ("lead*", "lead*"),
    ("127.0.0.1:8000", "127.0.0.1:8000"), ("[::1]:8000", "[::1]:8000"), ("::1", "::1"), ("[::1", "[::1"),
    ("http://127.0.0.1", "http://127.0.0.1"), ("localhost/", "localhost/"), ("localhost/leads", "localhost/leads"),
    ("local host", "local host"), ("user@localhost", "user@localhost"), ("local\nhost", "local\nhost"),
    ("", None), (" , ", None), ([], None),
])
def test_allowed_hosts_setting_refuses_what_is_not_a_plain_name(value, entry):
    with pytest.raises(ValidationError, match="ALLOWED_HOSTS needs") as refused:
        Settings(_env_file=None, ALLOWED_HOSTS=value)
    assert entry is None or f"got {entry!r}" in str(refused.value)


# S10b: the host check answers before every other layer, the body-limit layer included, so its refusal closes the
# connection itself, body or none: left open, the server would take in whatever that sender still sends.
@pytest.mark.parametrize("host", ["evil.example", None], ids=["wrong host", "no host"])
@pytest.mark.parametrize("method, headers, body", [
    ("POST", CHUNKED, pieces(2 * LIMIT)),
    ("POST", {"Content-Length": "100"}, pieces(100)),
    ("POST", {"Content-Length": str(LIMIT + 1)}, []),  # the 400 comes before the 413
    ("POST", {"Origin": EVIL}, pieces(100)),  # and before the 403
    ("GET", {}, []),  # no body: closed all the same
])
def test_refused_host_gets_one_answer_that_closes_the_connection_and_reads_nothing(client, method, headers, body, host):
    answer = call_app(body, {"Host": host, **headers}, method=method)
    assert (answer.status, answer.json, answer.asked, answer.connection) == (400, HOST_REFUSED, 0, CLOSE)
    assert (answer.messages, answer.headers[b"content-type"]) == (2, b"application/json")
    assert client.get("/leads/").json() == []


def test_host_check_calls_the_app_once_for_a_name_it_lets_in_and_never_for_another():
    inner, calls = behind()
    layer = HostCheckMiddleware(inner, allowed_hosts=["127.0.0.1"])
    allowed = call_app(SMALL, target=layer)  # the app reads the body and answers; the layer adds nothing
    assert (allowed.status, allowed.asked, allowed.messages, allowed.headers, calls) == (200, len(SMALL), 2, {}, ["http"])
    refused = call_app(SMALL, WRONG, target=layer)
    assert (refused.status, refused.asked, refused.messages, refused.connection, calls) == (400, 0, 2, CLOSE, ["http"])


async def says_nothing(scope, receive, send):
    pass


async def lets_in_twice(scope, receive, send):
    await send(LET_IN)
    await send(LET_IN)


async def lets_in_and_answers(scope, receive, send):
    await send(LET_IN)
    await PlainTextResponse("made up")(scope, receive, send)


async def says_one_other_thing(scope, receive, send):
    await send({"type": "http.response.start", "status": 200, "headers": []})


async def says_a_copy_of_the_word(scope, receive, send):
    await send(dict(LET_IN))  # the same content, another object: only the layer's own stand-in holds the word itself


# The library's check either lets in or sends its own 400; with its `www` redirect on it can also send a 307. Whatever
# it sends stays off the wire, and only its plain "let in" opens the door.
@pytest.mark.parametrize("judge", [
    TrustedHostMiddleware(let_in, allowed_hosts=["www.127.0.0.1"], www_redirect=True),  # redirects 127.0.0.1 there
    says_nothing, lets_in_twice, lets_in_and_answers, says_one_other_thing, says_a_copy_of_the_word,
], ids=["www redirect", "says nothing", "lets in twice", "lets in and answers", "says one other thing", "says a copy of the word"])
def test_anything_but_a_plain_let_in_from_the_library_is_our_refusal(judge):
    inner, calls = behind()
    layer = HostCheckMiddleware(inner, allowed_hosts=["127.0.0.1"])
    layer.judge = judge
    answer = call_app(SMALL, target=layer)
    assert (answer.status, answer.json, answer.asked, answer.messages, answer.connection, calls) == (400, HOST_REFUSED, 0, 2, CLOSE, [])
    assert b"location" not in answer.headers


# The library's check reads no body today. Should it ever try, it is handed nothing to read with, and says so loudly.
def test_host_check_gives_the_library_no_way_to_read_the_body():
    asked = []

    async def receive():
        asked.append("piece")
        return {"type": "http.disconnect"}

    async def reads(scope, receive, send):
        await receive()

    inner, calls = behind()
    layer = HostCheckMiddleware(inner, allowed_hosts=["127.0.0.1"])
    layer.judge = reads
    with pytest.raises(RuntimeError, match="must not read"):
        asyncio.run(layer({"type": "http"}, receive, None))
    assert (asked, calls) == ([], [])


# The app serves no websocket. One under a wrong name is refused by the same check, before it is accepted.
def test_websocket_under_a_wrong_host_is_refused_the_same_way(client):
    with pytest.raises(WebSocketDenialResponse) as refused, client.websocket_connect("/leads/", headers=WRONG):
        pass
    assert (refused.value.status_code, refused.value.json()) == (400, HOST_REFUSED)
    assert carried(refused.value.headers.raw) == sorted(TABLE.items())  # S10c: an answer like any other


# S10c: every answer carries the same five security headers, each exactly once and with our value: the refusals of
# every layer too, because the layer that adds them is the outermost. Not in the table on purpose: HSTS (plain http on
# one machine), X-XSS-Protection, Permissions-Policy and a fuller Content-Security-Policy (pages: S23), Cross-Origin-*.
PREFLIGHT = {"Access-Control-Request-Method": "POST"}


@pytest.mark.parametrize("method, path, headers, body, waits, status", [
    ("GET", "/leads/", {}, [], None, 200),
    ("POST", "/leads/", {}, [json.dumps(LEAD).encode()], None, 200),
    ("GET", "/health", {}, [], None, 200),
    ("GET", "/", {"Origin": ALLOWED}, [], None, 307),  # CORS adds its own headers to this one
    ("GET", "/docs", {}, [], None, 404),  # a page and its schema until S17b; off as shipped, they are a 404 like any other
    ("GET", "/openapi.json", {}, [], None, 404),
    ("OPTIONS", "/leads/", {"Origin": ALLOWED, **PREFLIGHT}, [], None, 200),
    ("OPTIONS", "/leads/", {"Origin": EVIL, **PREFLIGHT}, [], None, 400),
    ("GET", "/leads", {}, [], None, 307),
    ("GET", "/leads/", WRONG, [], None, 400),
    ("POST", "/leads/", {"Host": None}, pieces(100), None, 400),
    ("POST", "/leads/", {"Origin": EVIL}, pieces(100), None, 403),
    ("GET", "/no-such-path", {}, [], None, 404),
    ("DELETE", "/leads/", {}, [], None, 405),
    ("POST", "/leads/", {}, SMALL, [0, None], 408),
    ("POST", "/leads/", {"Content-Length": str(LIMIT + 1)}, [], None, 413),
    ("POST", "/leads/", {}, pieces(2 * LIMIT), None, 413),
    ("POST", "/leads/", {}, [b"{}"], None, 422),
])
def test_every_answer_carries_the_security_headers_once_each(client, method, path, headers, body, waits, status):
    answer = call_app(body, headers, method=method, path=path, waits=waits)
    assert (answer.status, carried(answer.raw)) == (status, sorted(TABLE.items()))


def test_sync_answers_carry_the_security_headers_too(client, fake_github):
    for github, status in [({}, 200), ({"status": 500}, 502), ({"status": 429}, 429)]:
        fake_github(**github)
        answer = client.post("/leads/sync")
        assert (answer.status_code, carried(answer.headers.raw)) == (status, sorted(TABLE.items()))


def test_the_table_is_the_five_headers_and_no_other():
    assert {name.lower().encode(): value.encode() for name, value in SECURITY_HEADERS.items()} == TABLE
    assert len(SECURITY_HEADERS) == 5


def test_content_security_policy_blocks_base_objects_and_external_form_targets():
    assert SECURITY_HEADERS["Content-Security-Policy"] == (
        "frame-ancestors 'none'; base-uri 'none'; object-src 'none'; form-action 'self'"
    )


# One layer, one value: a header of the table that an answer brings along is replaced, in any spelling and however
# often it is there, so no route or library can weaken it or send it twice. The rest is left alone, in its order.
def test_own_value_of_a_header_in_the_table_is_replaced_and_the_others_are_untouched():
    async def brings_its_own(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": (
            (b"content-type", b"text/html"), (b"X-Frame-Options", b"SAMEORIGIN"), (b"set-cookie", b"a=1"),
            (b"x-frame-options", b"ALLOWALL"), (b"Cache-Control", b"public, max-age=31536000"), (b"Set-Cookie", b"b=2"),
            (b"content-security-policy", b"default-src *"), (b"x-cache-control", b"kept"), (b"connection", b"close"),
            (b"Referrer-Policy", b"no-referrer"),  # our own value: still not sent twice
        )})
        await send({"type": "http.response.body", "body": b""})

    answer = call_app([], method="GET", target=SecurityHeadersMiddleware(brings_its_own))
    assert answer.raw == [
        (b"content-type", b"text/html"), (b"set-cookie", b"a=1"), (b"Set-Cookie", b"b=2"), (b"x-cache-control", b"kept"),
        (b"connection", b"close"), *TABLE.items(),
    ]


# The table is on an answer whatever its status: the layer does not look at it.
def test_the_table_does_not_depend_on_the_status():
    started = []

    async def send(message):
        started.append((message["status"], carried(message["headers"])))

    async def answers(scope, receive, send):
        await send({"type": "http.response.start", "status": scope["status"], "headers": []})

    for status in range(100, 600):
        asyncio.run(SecurityHeadersMiddleware(answers)({"type": "http", "status": status}, None, send))
    assert started == [(status, sorted(TABLE.items())) for status in range(100, 600)]


# What S16 and S10b rely on: the layer reads nothing and holds nothing back. An answer in several pieces goes on
# piece by piece, each as it was sent; only the message that starts the answer is another, and the app's own is not
# written into.
def test_headers_layer_passes_an_answer_on_piece_by_piece_and_reads_nothing():
    asked, sent, sent_so_far = [], [], []
    start = {"type": "http.response.start", "status": 200}  # no header list at all: the table is the whole of it
    body = [{"type": "http.response.body", "body": b"a", "more_body": True}, {"type": "http.response.body", "body": b"b"}]

    async def receive():
        asked.append("piece")
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    async def answers_in_pieces(scope, receive, send):
        for message in (start, *body):
            await send(message)
            sent_so_far.append(len(sent))

    asyncio.run(SecurityHeadersMiddleware(answers_in_pieces)({"type": "http"}, receive, send))
    assert (sent_so_far, asked, start) == ([1, 2, 3], [], {"type": "http.response.start", "status": 200})
    assert sent[0] == {**start, "headers": list(TABLE.items())} and sent[1] is body[0] and sent[2] is body[1]


# Start-up and shutdown are no answers: that scope goes to the app as it came. (The lifespan itself is run through
# every layer by `test_scheduler_can_be_switched_off`.)
def test_headers_layer_hands_the_lifespan_on_untouched():
    handed = []

    async def inner(*call):
        handed.append(call)

    call = ({"type": "lifespan"}, object(), object())
    asyncio.run(SecurityHeadersMiddleware(inner)(*call))
    assert len(handed) == 1 and all(got is given for got, given in zip(handed[0], call, strict=True))


# S44b: Starlette puts its own error layer outside every layer an app adds, so its 500 for an error nobody caught
# passed none of ours: plain text, no table, no `Connection: close`. A layer of our own, the innermost, now answers
# first, and its 500 leaves through all the others. It says one fixed sentence, written out here, and raises the
# error again: the server logs it, and a test sees it.
UNCAUGHT = {"detail": "Internal Server Error"}


def test_uncaught_error_gets_one_fixed_500_through_every_layer_and_is_raised_again(client, monkeypatch):
    async def broken():
        raise RuntimeError(MARKER)
        yield

    monkeypatch.setitem(app.dependency_overrides, get_db, broken)
    unread = call_app(pieces(100), {**CHUNKED, "Origin": ALLOWED}, method="GET")  # a body nobody reads
    plain = call_app([], method="GET")
    for answer, connection, allowed in [(unread, CLOSE, ALLOWED.encode()), (plain, [], None)]:
        assert (answer.status, answer.json, answer.headers[b"content-type"]) == (500, UNCAUGHT, b"application/json")
        assert (carried(answer.raw), answer.connection) == (sorted(TABLE.items()), connection)
        assert (answer.asked, answer.messages, answer.headers.get(b"access-control-allow-origin")) == (0, 3, allowed)
        assert (type(answer.error), str(answer.error)) == (RuntimeError, MARKER)
        assert MARKER.encode() not in answer.body + b"".join(name + value for name, value in answer.raw)
    with pytest.raises(RuntimeError, match=MARKER):  # the test client hands the server's error on, as its own type
        client.get("/leads/")


# The layer alone, on a stand-in for what is below it. It answers once or not at all, and the error that leaves it is
# always the one that came: `BodyRefused` is the body limit's to answer, after an answer has begun nothing more can
# be said, a request that is called off is no error, and what is not an HTTP request gets no HTTP answer. It writes
# nothing to the log: the server does, once.
@pytest.mark.parametrize("kind, error, begins, sent", [
    ("http", Exception(MARKER), False, [("http.response.start", 500), ("http.response.body", None)]),  # any error at all
    ("http", RuntimeError(MARKER), True, [("http.response.start", 200)]),
    ("http", BodyTooLarge(), False, []),
    ("http", BodyTooSlow(), False, []),
    ("http", asyncio.CancelledError(), False, []),
    ("websocket", RuntimeError(MARKER), False, []),
    ("lifespan", RuntimeError(MARKER), False, []),
], ids=["answered", "answer had begun", "body too large", "body too slow", "called off", "websocket", "lifespan"])
def test_uncaught_error_layer_answers_once_or_not_at_all_and_raises_the_same_error(caplog, kind, error, begins, sent):
    said = []

    async def below(scope, receive, send):
        if begins:
            await send({"type": "http.response.start", "status": 200, "headers": []})
        raise error

    async def send(message):
        said.append(message)

    with pytest.raises(type(error)) as raised:
        asyncio.run(UncaughtErrorMiddleware(below)({"type": kind}, None, send))
    assert raised.value is error and [(message["type"], message.get("status")) for message in said] == sent
    assert MARKER.encode() not in b"".join(message.get("body", b"") for message in said) and caplog.records == []


def test_uncaught_error_layer_hands_on_what_is_not_http_once_and_untouched():
    handed = []

    async def below(*call):
        handed.append(call)

    call = ({"type": "lifespan"}, object(), object())
    asyncio.run(UncaughtErrorMiddleware(below)(*call))
    assert len(handed) == 1 and all(got is given for got, given in zip(handed[0], call, strict=True))


# S44d: when the layer's own 500 cannot be sent (the client has gone), that failure is what leaves, and the first
# error stays with it as its context, so the server's log shows both. Neither is swallowed, and nothing is tried twice.
def test_uncaught_error_layer_whose_500_cannot_be_sent_raises_that_failure_with_the_first_error_as_its_context():
    first, gone, tried = RuntimeError(MARKER), OSError("the client has gone"), []

    async def below(scope, receive, send):
        raise first

    async def send(message):
        tried.append(message["type"])
        raise gone

    with pytest.raises(OSError) as raised:
        asyncio.run(UncaughtErrorMiddleware(below)({"type": "http"}, None, send))
    assert raised.value is gone and gone.__context__ is first and not gone.__suppress_context__
    assert tried == ["http.response.start"]


# S44c: what the layer cannot answer for, by its place. An error raised in a layer outside it never comes by: here the
# origin check is made to fail at its own line. Starlette's error layer, outside all of ours, then answers as before
# S44b: plain text, no table, no `Connection: close` although a body is unread. Not every 500 carries the headers.
# The body is held to the letter: with `debug` on, Starlette would send the traceback, the error's text in it.
def test_error_in_a_layer_outside_the_uncaught_error_layer_still_gets_starlettes_plain_500(monkeypatch):
    class Broken(list):
        def __contains__(self, origin):
            raise RuntimeError(MARKER)

    monkeypatch.setattr(settings, "CORS_ORIGINS", Broken(settings.CORS_ORIGINS))
    answer = call_app(pieces(100), {**CHUNKED, "Origin": ALLOWED})
    assert (answer.status, answer.body, answer.headers[b"content-type"]) == (500, b"Internal Server Error", b"text/plain; charset=utf-8")
    assert (carried(answer.raw), answer.connection, answer.asked, answer.messages) == ([], [], 0, 2)
    assert (type(answer.error), str(answer.error)) == (RuntimeError, MARKER)
    assert MARKER.encode() not in answer.body + b"".join(name + value for name, value in answer.raw)


# S10d: the API serves the dashboard page itself, below `/dashboard/`: opened there, the page needs no second server.
# `DashboardStaticFiles` keeps Starlette's containment checks and normalizes Windows `EINVAL` for invalid paths. The
# page is the frontend's: it is read here to compare bytes, and nothing in it is pinned.
PAGE = ROOT / "frontend" / "index.html"
NOT_FOUND = {"detail": "Not Found"}
NOT_ALLOWED = {"detail": "Method Not Allowed"}


@pytest.mark.parametrize("path", ["/dashboard/", "/dashboard/index.html"])
def test_dashboard_page_is_served_as_html_with_the_security_headers(path):
    page = PAGE.read_bytes()
    got = call_app([], method="GET", path=path)
    assert (got.status, got.body, got.headers[b"content-type"]) == (200, page, b"text/html; charset=utf-8")
    head = call_app([], method="HEAD", path=path)
    assert (head.status, head.body, head.headers[b"content-length"]) == (200, b"", str(len(page)).encode())
    assert carried(got.raw) == carried(head.raw) == sorted(DASHBOARD_TABLE.items())


# The router sends `/dashboard` on to `/dashboard/`, at the name that was asked for: one the host check has let in.
@pytest.mark.parametrize("host", [HOST, "localhost"])
def test_dashboard_without_its_slash_is_sent_on_at_the_allowed_host_that_was_asked(host):
    answer = call_app([], {"Host": host}, method="GET", path="/dashboard")
    assert (answer.status, answer.headers[b"location"], answer.body) == (307, f"http://{host}/dashboard/".encode(), b"")
    assert carried(answer.raw) == sorted(DASHBOARD_TABLE.items())


# What is, pinned and not changed: Starlette's file answer offers an `ETag`, a `Last-Modified` and byte ranges. Beside
# our `Cache-Control: no-store` the first two are idle: a browser keeps no copy, so it has nothing to ask about. A
# client that asks all the same gets Starlette's answer, with the table and without one byte too many.
def test_dashboard_answers_about_a_kept_copy_or_a_part_carry_the_table(client):
    first = client.get("/dashboard/")
    assert (first.status_code, first.content, carried(first.headers.raw)) == (200, PAGE.read_bytes(), sorted(DASHBOARD_TABLE.items()))
    for asked, status, body in [
        ({"If-None-Match": first.headers["etag"]}, 304, b""),
        ({"If-None-Match": "*"}, 304, b""),
        ({"If-Modified-Since": first.headers["last-modified"]}, 304, b""),
        ({"If-None-Match": '"another"'}, 200, first.content),
        ({"Range": "bytes=0-9"}, 206, first.content[:10]),
        ({"Range": "bytes=999999999-"}, 416, b""),
    ]:
        again = client.get("/dashboard/", headers=asked)
        assert (again.status_code, again.content, carried(again.headers.raw)) == (status, body, sorted(DASHBOARD_TABLE.items())), asked


# Files of the repo that a request must never get, each there today, so that a 404 says something.
BESIDE = ["README.md", "app/main.py", "tests/conftest.py", "requirements.txt", ".gitignore", "pytest.ini"]
OUTSIDE_PATHS = [
    *BESIDE, ".env", ".git/config",  # as if the repo itself were the folder
    *[f"../{name}" for name in BESIDE], "../.env", "../.git/config", "..", "../", "../../",
    "./../README.md", "index.html/../../README.md", "x/../../README.md", "....//README.md", ".../README.md",
    "..%2fREADME.md", "%2e%2e/README.md", "%2e%2e%2fREADME.md",  # as they arrive when sent encoded twice
    "..\\README.md", "\\..\\README.md", "\\README.md", "..\\..\\README.md",
    "/README.md", "//README.md", str(ROOT / "README.md"), "/" + str(ROOT / "README.md"), "file://" + str(ROOT / "README.md"),
    "../README.md\x00", "\x00", "index.html\x00", "../README.md\x00.html", "index.html\x00/../../README.md",
    "~/README.md", "a" * 5_000, "a/" * 3_000, "../" * 3_000 + "README.md",
]


def test_files_the_outside_paths_reach_for_are_there():
    assert all((ROOT / name).is_file() for name in BESIDE)


@pytest.mark.parametrize("path", OUTSIDE_PATHS, ids=[ascii(path[:40]) for path in OUTSIDE_PATHS])
def test_no_spelling_of_a_path_gets_a_file_outside_the_folder(path):
    answer = call_app([], method="GET", path=f"/dashboard/{path}")  # as a server hands it over: decoded, dots and all
    assert (answer.status, answer.json, answer.error) == (404, NOT_FOUND, None)
    expected_headers = DASHBOARD_TABLE if path in {"/dashboard", "/dashboard/", "/dashboard/index.html"} else TABLE
    assert carried(answer.raw) == sorted(expected_headers.items())


@pytest.mark.parametrize("path", [
    "%2e%2e/README.md", "..%2fREADME.md", "%2e%2e%2fREADME.md", "..%5cREADME.md", "%5c..%5cREADME.md", "%00", "index.html%00",
    "%252e%252e/README.md", "..%252fREADME.md",
])
def test_no_encoded_spelling_gets_a_file_outside_the_folder(client, path):
    answer = client.get(f"/dashboard/{path}")
    assert answer.request.url.raw_path == f"/dashboard/{path}".encode()  # sent as written, not tidied by the client
    assert (answer.status_code, answer.json()) == (404, NOT_FOUND)


# The layers stand in front of the page as of every route, and the mount itself answers reads only.
@pytest.mark.parametrize("method, path, headers, body, status, said, asked, connection", [
    ("GET", "/dashboard/", WRONG, [], 400, HOST_REFUSED, 0, CLOSE),
    ("GET", "/dashboard/index.html", {"Host": None}, [], 400, HOST_REFUSED, 0, CLOSE),
    ("POST", "/dashboard/", {"Origin": EVIL, **CHUNKED}, pieces(2 * LIMIT), 403, {"detail": "Origin not allowed"}, 0, CLOSE),
    ("POST", "/dashboard/", {"Content-Length": str(LIMIT + 1)}, [], 413, TOO_LARGE, 0, CLOSE),
    ("POST", "/dashboard/", CHUNKED, pieces(2 * LIMIT), 405, NOT_ALLOWED, 0, CLOSE),  # refused unread, so it closes
    ("POST", "/dashboard/index.html", {"Origin": ALLOWED}, [], 405, NOT_ALLOWED, 0, []),
    ("PUT", "/dashboard/index.html", {}, [], 405, NOT_ALLOWED, 0, []),
    ("PATCH", "/dashboard/index.html", {}, [], 405, NOT_ALLOWED, 0, []),
    ("DELETE", "/dashboard/index.html", {}, [], 405, NOT_ALLOWED, 0, []),
    ("OPTIONS", "/dashboard/", {}, [], 405, NOT_ALLOWED, 0, []),  # with an `Origin` and a method asked for, CORS answers
])
def test_layers_stand_in_front_of_the_dashboard_and_it_answers_reads_only(method, path, headers, body, status, said, asked, connection):
    page = PAGE.read_bytes()
    answer = call_app(body, headers, method=method, path=path)
    assert (answer.status, answer.json, answer.asked, answer.connection) == (status, said, asked, connection)
    assert carried(answer.raw) == sorted(DASHBOARD_TABLE.items()) and PAGE.read_bytes() == page


# The mount is a route, not a layer (the order of the layers is pinned above), and the last route: it stands in
# front of no other, and no other is below `/dashboard`.
def test_dashboard_mount_is_the_last_route_and_serves_the_one_folder(client, monkeypatch, tmp_path):
    *others, mount = app.routes
    assert (type(mount), mount.path, mount.name, type(mount.app)) == (Mount, "/dashboard", "dashboard", DashboardStaticFiles)
    assert not any(isinstance(route, Mount) or getattr(route, "path", "").startswith("/dashboard") for route in others)
    served = mount.app
    assert DASHBOARD_DIR == ROOT / "frontend" and DASHBOARD_DIR.is_absolute()
    assert (served.directory, served.all_directories, served.packages) == (DASHBOARD_DIR, [DASHBOARD_DIR], None)
    assert (served.html, served.follow_symlink) == (True, False)
    monkeypatch.chdir(tmp_path)
    assert client.get("/dashboard/").content == PAGE.read_bytes()


# A server may be started in any folder. The module is read anew from another one, as such a server reads it: a
# folder taken from where the server stands would not be there, and the mount would refuse to be built.
def test_dashboard_folder_is_found_from_the_code_whatever_the_working_folder(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    again = runpy.run_path(str(ROOT / "app" / "main.py"))
    assert again["DASHBOARD_DIR"] == again["app"].routes[-1].app.directory == ROOT / "frontend"


# Starlette's defaults, kept: a folder that is not there stops the start, and a link that leads out of the folder is
# not followed, to a file or to a folder. Shown on a folder of the test's own, built the way the app builds its own.
def test_dashboard_files_need_their_folder_and_follow_no_link_out_of_it(tmp_path):
    with pytest.raises(RuntimeError, match="does not exist"):
        dashboard_files(tmp_path / "missing")
    served, secret = tmp_path / "served", tmp_path / "secret.txt"
    served.mkdir()
    (served / "page.txt").write_text("page")
    secret.write_text("secret")
    symlink_or_skip(served / "link.txt", secret)
    symlink_or_skip(served / "folder", tmp_path, target_is_directory=True)
    symlink_or_skip(served / "inside.txt", served / "page.txt")
    inside = TestClient(Starlette(routes=[Mount("/dashboard", app=dashboard_files(served))]))
    assert [inside.get(f"/dashboard/{name}").text for name in ("page.txt", "inside.txt")] == ["page", "page"]
    assert [inside.get(f"/dashboard/{name}").status_code for name in ("link.txt", "folder/secret.txt", "folder/")] == [404, 404, 404]


# S45: whatever lies in the folder is published the moment it lies there, to anyone who can reach the API: a note, a
# backup copy, an `.env`. So a new file goes onto this list on purpose, or not into the folder at all. The folder is
# read from the disk, not from Git, which is told to overlook just such files. The test guards at test time only: a
# file dropped into a running deployment is not seen by it.
PUBLISHED = ["app.js", "index.html", "styles.css", "tailwind.css"]


def entries(folder):
    """Every file and folder below `folder`, dot files included, as a path relative to it. A link is named, not followed."""
    return sorted(
        Path(here, name).relative_to(folder).as_posix()
        for here, folders, files in os.walk(folder) for name in folders + files
    )


def test_dashboard_folder_holds_the_published_files_and_nothing_else():
    assert entries(DASHBOARD_DIR) == sorted(PUBLISHED)


# The real folder holds one file, so it cannot show what the walk sees: a made-up one does.
def symlink_or_skip(link, target, *, target_is_directory=False):
    try:
        link.symlink_to(target, target_is_directory=target_is_directory)
    except OSError as error:
        if os.name == "nt" and getattr(error, "winerror", None) == 1314:
            pytest.skip("Windows symlink creation requires a privilege unavailable to this user")
        raise


def test_entries_are_dot_files_subfolders_empty_folders_and_links_too(tmp_path):
    (tmp_path / "sub" / "deeper").mkdir(parents=True)
    (tmp_path / "empty").mkdir()
    for name in ("index.html", ".env", "sub/note.txt", "sub/deeper/.hidden"):
        (tmp_path / name).write_text("")
    symlink_or_skip(tmp_path / "link", tmp_path / "sub", target_is_directory=True)
    assert entries(tmp_path) == [".env", "empty", "index.html", "link", "sub", "sub/deeper", "sub/deeper/.hidden", "sub/note.txt"]
    assert entries(tmp_path / "missing") == []  # a folder that is not there is not the list either


# S11a: the cooldown by itself; nothing uses it yet (the route is S11c). A claim is let through (0) and starts the
# window, or is refused with the seconds left of it and changes nothing. The clock is moved by hand: nothing sleeps.
# Each step is the clock's time and what the claim made then returns.
@pytest.mark.parametrize("seconds, steps", [
    (10, [(100, 0), (100, 10), (104, 6), (109.5, 0.5), (110, 0), (110, 10), (115, 5), (130, 0), (139, 1)]),
    (10, [(-50, 0), (-45, 5), (-40, 0)]),  # the first claim is let through whatever the clock says
    (0.5, [(7, 0), (7.25, 0.25), (7.5, 0)]),
    (0, [(5, 0), (5, 0), (6, 0)]),  # no cooldown
], ids=["refused claims do not move the end, and at the end the window is over", "clock below zero", "half a second", "none"])
def test_cooldown_lets_one_claim_through_and_says_how_long_the_others_wait(seconds, steps):
    now = [None]
    cooldown = Cooldown(seconds, clock=lambda: now[0])
    for now[0], left in steps:
        assert cooldown.claim() == left, (now[0], left)


def test_cooldowns_share_no_window_and_count_on_a_clock_that_cannot_be_set_back():
    first, second = Cooldown(3_600), Cooldown(3_600)
    assert first.clock is second.clock is time.monotonic
    assert (first.claim(), second.claim()) == (0, 0) and 3_599 < first.claim() <= 3_600 and 3_599 < second.claim() <= 3_600


@pytest.mark.parametrize("seconds", [-1, -0.001, float("nan")])
def test_cooldown_shorter_than_nothing_is_refused_when_it_is_made(seconds):
    with pytest.raises(ValueError, match="0 seconds or more"):
        Cooldown(seconds)


# S11b: the cooldown's length is a setting: 10 seconds as shipped, and 0 switches it off. The tests run with it off
# (`conftest.py`), since they share one app and call the sync route many times.
def test_sync_cooldown_defaults_to_10_seconds_and_is_off_in_the_tests(defaults):
    assert (defaults.SYNC_COOLDOWN_SECONDS, settings.SYNC_COOLDOWN_SECONDS) == (10, 0)


@pytest.mark.parametrize("seconds", ["-1", "0.5", "soon"])
def test_sync_cooldown_is_a_whole_number_of_seconds_and_not_negative(seconds):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, SYNC_COOLDOWN_SECONDS=seconds)


# S11c: the sync route claims the cooldown before anything else. Inside the window it answers 429 with a sentence of
# its own (not the one for GitHub's rate limit) and says in `Retry-After` how long to wait, in whole seconds rounded
# up; GitHub is not asked, and nothing is logged. The route's cooldown is replaced by one with a clock moved by hand.
# S11ab: the sentence is the same however little of the window is left; the last step has a hundredth of a second.
TOO_SOON = {"detail": "Sync was started a moment ago. Try again shortly."}


def test_sync_inside_the_cooldown_is_refused_and_github_is_not_asked(client, fake_github, monkeypatch, caplog):
    now = [1_000]
    monkeypatch.setattr("app.api.leads.sync_cooldown", Cooldown(10, clock=lambda: now[0]))
    caplog.set_level("DEBUG")
    github = fake_github()
    assert client.post("/leads/sync").status_code == 200
    caplog.clear()
    for now[0], retry_after in [(1_000, "10"), (1_000.5, "10"), (1_009.75, "1"), (1_009.99, "1")]:
        refused = client.post("/leads/sync")
        assert (refused.status_code, refused.json(), refused.headers["retry-after"]) == (429, TOO_SOON, retry_after)
        assert carried(refused.headers.raw) == sorted(TABLE.items())
    assert len(github.calls) == 1 and [record for record in caplog.records if record.name.startswith("app")] == []
    now[0] = 1_010
    assert client.post("/leads/sync").status_code == 200 and len(github.calls) == 2


# S11k: the page shows the sentence it reads from this 429's body (S11d). Served from port 5500 it is another origin
# than the API, and the browser hands it the body only if the answer carries `Access-Control-Allow-Origin` for it.
# The route's refusal passes the CORS layer like any answer; one made by a layer outside it would not, and the page
# would say that the backend is not running. `Retry-After` is not exposed to the page and need not be: the page does
# not read it. S11ac: asked from each allowed origin, since the page may be opened on any of them, not only the first.
@pytest.mark.parametrize("origin", settings.CORS_ORIGINS)
def test_the_cooldowns_refusal_can_be_read_by_the_page_on_its_own_origin(client, fake_github, monkeypatch, origin):
    monkeypatch.setattr("app.api.leads.sync_cooldown", Cooldown(10, clock=lambda: 1_000))
    github = fake_github()
    let_through, refused = [client.post("/leads/sync", headers={"Origin": origin}) for _ in range(2)]
    assert let_through.status_code == 200
    assert (refused.status_code, refused.json(), refused.headers["access-control-allow-origin"]) == (429, TOO_SOON, origin)
    assert len(github.calls) == 1


# S11aa: the same for the other 429, GitHub's rate limit, whose sentence the page shows since S11h. It carries no
# `Retry-After`, so a header taken off only such answers would leave the test above green. S11ad: asked from each
# allowed origin as well; the tests' list names more than one, or both tests would quietly hold the first only.
@pytest.mark.parametrize("origin", settings.CORS_ORIGINS)
def test_the_rate_limits_refusal_can_be_read_by_the_page_on_its_own_origin(client, fake_github, origin):
    assert len(settings.CORS_ORIGINS) > 1
    github = fake_github(status=429)
    refused = client.post("/leads/sync", headers={"Origin": origin})
    assert (refused.status_code, refused.json(), refused.headers["access-control-allow-origin"]) == (429, RATE_LIMITED, origin)
    assert "retry-after" not in refused.headers and len(github.calls) == 1


def test_the_routes_own_cooldown_is_built_from_the_setting_and_counts_on_the_default_clock():
    assert (sync_cooldown.seconds, sync_cooldown.clock) == (settings.SYNC_COOLDOWN_SECONDS, time.monotonic)


# S11z: the page's test reads the two sentences from the route's names, and the tests here hold what the route answers
# with copies written to the letter. This line ties the two: a route that answered with a bare text while a name held
# another sentence would leave the page following a sentence the API never says.
def test_the_two_429s_the_sync_route_answers_with_are_the_named_sentences():
    assert (TOO_SOON, RATE_LIMITED) == ({"detail": SYNC_TOO_SOON}, {"detail": SYNC_RATE_LIMITED})


# S11e: where the claim stands in the route. A keyword that is refused never gets to it: its 422 starts no window, and
# inside a window it is still a 422. A sync whose fetch fails has started its window all the same: a failing GitHub is
# when a loop of presses costs most. The two 429s stand side by side here; only the cooldown's carries `Retry-After`.
def test_refused_keyword_starts_no_window_and_is_a_422_inside_one(client, fake_github, monkeypatch):
    monkeypatch.setattr("app.api.leads.sync_cooldown", Cooldown(10, clock=lambda: 1_000))
    github = fake_github()
    refused_keyword = {"keyword": "label:bug"}
    assert client.post("/leads/sync", params=refused_keyword).status_code == 422
    assert client.post("/leads/sync").status_code == 200 and len(github.calls) == 1
    assert client.post("/leads/sync", params=refused_keyword).status_code == 422
    assert client.post("/leads/sync").json() == TOO_SOON and len(github.calls) == 1  # the window was on all along


@pytest.mark.parametrize("github, answer", [
    ({"status": 500}, (502, SYNC_FAILED)),
    ({"status": 429}, (429, RATE_LIMITED)),
    ({"error": RuntimeError("anything")}, (502, SYNC_FAILED)),
    ({"status": 401}, (502, SYNC_FAILED)),
], ids=["GitHub answers 500", "GitHub answers 429", "the fetch raises", "GitHub refuses the token"])
def test_sync_whose_fetch_fails_has_started_its_window_all_the_same(client, fake_github, monkeypatch, github, answer):
    monkeypatch.setattr(settings, "GITHUB_TOKEN", SecretStr(TOKEN))  # with one, a 401 has a branch of its own in the route
    monkeypatch.setattr("app.api.leads.sync_cooldown", Cooldown(10, clock=lambda: 1_000))
    github = fake_github(**github)
    failed, refused = client.post("/leads/sync"), client.post("/leads/sync")
    assert (failed.status_code, failed.json(), failed.headers.get("retry-after")) == (*answer, None)
    assert (refused.status_code, refused.json(), refused.headers["retry-after"]) == (429, TOO_SOON, "10")
    assert len(github.calls) == 1


# S11i: nor does a save that fails give the window back. GitHub has been asked by then, so a loop of presses against
# a failing database would ask it every time. The route's save is replaced by one that raises; the test client hands
# the error on.
def test_sync_whose_save_fails_has_started_its_window_all_the_same(client, fake_github, monkeypatch):
    async def failing_save(db, leads):
        raise RuntimeError("the database is down")

    monkeypatch.setattr("app.api.leads.sync_cooldown", Cooldown(10, clock=lambda: 1_000))
    monkeypatch.setattr("app.api.leads.save_new_leads", failing_save)
    github = fake_github()
    with pytest.raises(RuntimeError, match="the database is down"):
        client.post("/leads/sync")
    refused = client.post("/leads/sync")
    assert (refused.status_code, refused.json(), refused.headers["retry-after"]) == (429, TOO_SOON, "10")
    assert len(github.calls) == 1


# S11f: the window is for callers of the route. The scheduled job calls the service and runs on its schedule whatever
# a user pressed: inside a window it asks GitHub all the same, and it neither starts a window nor moves or ends one.
# The route's own cooldown is set on the object itself, not replaced: a job that held it under a name of its own would
# hold this one. Its clock stands ahead of every real one and the setting says what the object says, as at a real
# start: a job that asked a real clock or the setting first is seen as well.
def test_scheduled_job_is_not_held_back_by_the_cooldown_and_leaves_the_window_alone(client, fake_github, monkeypatch):
    far = 10**12
    monkeypatch.setattr(settings, "SYNC_COOLDOWN_SECONDS", 10)
    for name, value in [("seconds", 10), ("clock", lambda: far), ("ends", None)]:
        monkeypatch.setattr(sync_cooldown, name, value)
    github = fake_github()
    assert client.post("/leads/sync").status_code == 200
    asyncio.run(auto_sync_github_gigs())
    asyncio.run(auto_sync_github_gigs())
    assert len(github.calls) == 3 and sync_cooldown.ends == far + 10
    assert client.post("/leads/sync").json() == TOO_SOON and len(github.calls) == 3
    monkeypatch.setattr(sync_cooldown, "ends", None)
    asyncio.run(auto_sync_github_gigs())
    assert len(github.calls) == 4 and sync_cooldown.ends is None
    assert client.post("/leads/sync").status_code == 200 and len(github.calls) == 5


# S11l: nor has the job a window of its own. One built from the setting when the module is read would never refuse in
# the tests, whose setting says 0: so the module is read anew with an hour in the setting. It is read under its own
# name, so the fresh job logs where the job logs and no logger is left behind; the imported module stays the one in
# place. The fresh job finds its session in its own globals. Run twice in a row, it asks GitHub both times and saves
# what each answer brings.
def test_job_read_anew_with_an_hour_in_the_cooldown_setting_still_runs_twice_in_a_row(client, session_factory, fake_github, issue, monkeypatch):
    monkeypatch.setattr(settings, "SYNC_COOLDOWN_SECONDS", 3_600)
    name = "app.services.automation"
    job = runpy.run_path(str(ROOT / "app" / "services" / "automation.py"), run_name=name)["auto_sync_github_gigs"]
    assert sys.modules[name].auto_sync_github_gigs is auto_sync_github_gigs is not job
    monkeypatch.setitem(job.__globals__, "session_factory", session_factory)
    for number in (1, 2):
        github = fake_github([issue(number)])
        asyncio.run(job())
        assert len(github.calls) == 1 and len(client.get("/leads/").json()) == number


# S11m: the two tests above see a window the job takes from the route or builds from the setting. A number from another
# source or an object kept on another module passes both, and so would the next such way; what each of them needs is
# an import, at the top of the file or inside the job. So the text is held: the import statements of the job's module,
# wherever they stand, are these five, each as written. What it costs: an import added to that file, or a name added
# to one of these, fails this test until the list is changed, openly; S20a added `ProviderError` to the third so.
def test_job_module_imports_only_these_five_wherever_an_import_stands():
    tree = ast.parse((ROOT / "app" / "services" / "automation.py").read_text(encoding="utf-8"))
    imports = [ast.unparse(node) for node in ast.walk(tree) if isinstance(node, (ast.Import, ast.ImportFrom))]
    assert sorted(imports) == sorted([
        "from datetime import datetime, timezone",
        "import logging",
        "from sqlalchemy import select",
        "from sqlalchemy.exc import SQLAlchemyError",
        "from app.db.models import RadarConfig, ScanRun",
        "from app.db.session import AsyncSessionLocal as session_factory",
        "from app.services.github import GitHubProvider, ProviderError",
        "from app.services.leads import save_new_leads",
        "from app.services.providers import ProviderError as SourceProviderError, get_provider",
        "from app.services.radar import apply_radar_scoring, build_radar_search_keywords",
        "from app.services.scorer import ProgressionEngine",
    ])


# S11n: the three tests above pass a second `Cooldown` built where the job needs no new import to reach it, on
# `GitHubProvider` for one, and claimed by the job through it. So the text of the whole app is held: in every `.py`
# file under `app/`, whatever carries the name `Cooldown` (a name, an attribute, an import and the name it is
# imported under, a class or a function) is held with the line on which its statement of the module begins, whole,
# in the order of the files and the statements. A statement that begins with one of these three lines, as written,
# is that statement and nothing more; a node inside a function, a loop or the class gives one more entry or another
# line. What it costs: a second cooldown, wanted one day for another route, or a change to one of the three lines,
# fails this test until the list is changed, openly; a comment or a text that says the word costs nothing. What it
# cannot see: the class reached without its name (`type(sync_cooldown)(...)`, `getattr(limits, "Cooldown")`, a copy
# of the route's object, `leads.py` read a second time by `runpy.run_path`), and a limit kept by hand.
def test_app_names_cooldown_on_these_three_lines_and_nowhere_else():
    named = []
    for path in sorted((ROOT / "app").rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        lines = source.split("\n")  # as Python counts them: `splitlines()` ends a line at a form feed too
        named += [
            (path.relative_to(ROOT).as_posix(), lines[statement.lineno - 1])
            for statement in ast.parse(source).body for node in ast.walk(statement)
            if "Cooldown" in {getattr(node, field, None) for field in ("id", "attr", "name", "asname")}
        ]
    assert named == [
        ("app/api/leads.py", "from app.services.limits import Cooldown, RateLimiter"),
        ("app/api/leads.py", "sync_cooldown = Cooldown(settings.SYNC_COOLDOWN_SECONDS)"),
        ("app/api/leads.py", 'source_cooldowns = {src: Cooldown(settings.SYNC_COOLDOWN_SECONDS) for src in ("show_hn", "product_hunt", "vc_funding", "reddit", "youtube", "rss", "greenhouse")}'),
        ("app/services/limits.py", "class Cooldown:"),
    ]


# S11o: the test above reads the `.py` files under `app/`. A `Cooldown` built in a package outside `app/` and imported
# by the app passes it, wherever Python finds that package, and so does code loaded by name or by path (`importlib`,
# `runpy`); what each of these needs is an import of a module the app does not import today. So the list is held:
# the imports of every `.py` file under `app/`, wherever they stand, name these 27 top-level modules and no other,
# and none is relative. What it costs: every new module the app imports, from the standard library too, fails this
# test until the list is changed, openly. What it cannot see: a module that no import names by its own first name:
# `__import__(...)`, a module that is an attribute of an imported one (`logging.sys`, also written
# `from logging import sys`), `exec` of a text.
def test_app_imports_these_27_top_level_modules_and_none_relatively():
    imports = [
        node for path in sorted((ROOT / "app").rglob("*.py"))
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, (ast.Import, ast.ImportFrom))
    ]
    assert [ast.unparse(node) for node in imports if getattr(node, "level", 0)] == []
    named = [[node.module] if isinstance(node, ast.ImportFrom) else [alias.name for alias in node.names] for node in imports]
    assert sorted({name.split(".")[0] for names in named for name in names}) == [
        "aiohttp", "app", "apscheduler", "asyncio", "collections", "contextlib", "csv", "dataclasses", "datetime",
        "errno", "fastapi", "hmac", "io", "ipaddress", "itertools", "json", "logging", "math", "os", "pathlib",
        "pydantic", "pydantic_core", "pydantic_settings", "re", "sqlalchemy", "starlette", "time", "typing",
        "unicodedata", "urllib", "xml",
    ]


# S11q: the two tests above read the `.py` files under `app/`. Code kept there in a file of another name, a text
# run by `exec` or a compiled `.pyc` beside the sources, is read by neither. So every file under `app/`, at any depth,
# is a `.py` file; a link counts as a file, also one to a folder, which the tests above would not walk into. What
# stands in a `__pycache__` folder is left out: a run without `-B` makes them and Git ignores them. What it costs: a
# data file wanted under `app/` one day changes this test, openly. What it cannot see: code kept in a text inside a
# `.py` file, a file read from outside `app/`, a file put into a `__pycache__` folder and read by hand.
def test_every_file_under_app_is_a_py_file():
    files = [path.relative_to(ROOT) for path in (ROOT / "app").rglob("*") if path.is_symlink() or not path.is_dir()]
    assert sorted(path.as_posix() for path in files if path.suffix != ".py" and "__pycache__" not in path.parts) == []


# S11r: S11o holds the names the app imports, not where Python finds them. The repo root comes first on the import
# path (`pythonpath = .` in `pytest.ini`, the working folder of a server started there), so a folder `apscheduler/`
# at the root is found before the installed package; it can hand on to that one through its own `__path__` and add
# code of its own. So the folders at the root are held: these four and no other. A link to a folder counts, as
# Python imports through it; a name that begins with a dot is left out, as no import can name it. What it costs: a
# new folder at the root, also one a tool leaves there, fails this test until the list is changed on purpose. What
# it cannot see: a file at the root, and a folder inside one of the four. The npm dependency tree is generated locally
# for the optional stylesheet build and is not part of the application tree.
def test_repo_root_holds_these_four_folders_and_no_other():
    ignored = {"node_modules", "_avast_", "docs"}
    folders = [path.name for path in ROOT.iterdir() if path.is_dir() and not path.name.startswith(".") and path.name not in ignored]
    assert sorted(folders) == ["alembic", "app", "frontend", "tests"]


# S11s: S11q leaves the `__pycache__` folders out of what it reads, and Python takes such a folder for a package: a
# compiled `app/__pycache__/window.pyc` with no source beside it is what `from app.__pycache__.window import window`
# imports. That line names `app`, which is on S11o's list, and its code stands in no `.py` file, so S11n does not
# read it. Git ignores the folder, so the file does not come in through the repository; the line can. So no import
# in a `.py` file under `app/`, wherever it stands, has `__pycache__` as a part of its module's name or as a name it
# imports. S11y: the parts are compared in small letters, as Python itself compares them when `PYTHONCASEOK` is set:
# `from app.__PYCACHE__.window import window` imports the file then. What it costs: nothing today, the word stands
# nowhere under `app/`, in any capitals. What it cannot see: the folder reached with no import that names it
# (`__import__("app.__pycache__.window")`), and a compiled file in it that Python runs in place of a source that
# stands beside the folder.
def test_no_import_under_app_goes_through_a_pycache_folder():
    imports = [
        node for path in sorted((ROOT / "app").rglob("*.py"))
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, (ast.Import, ast.ImportFrom))
    ]
    through = [
        ast.unparse(node) for node in imports
        for name in [getattr(node, "module", None) or "", *(alias.name for alias in node.names)]
        if "__pycache__" in name.lower().split(".")
    ]
    assert through == []


# S11t: S11n, S11o and S11q read the files under `app/`. One line in `app/__init__.py`, `__path__.append("outside")`,
# makes a folder outside `app/` part of the package: `from app.window import ...` names `app`, which is on S11o's
# list, and reads `outside/window.py`, which none of the three sees. The same line works from an `__init__.py` in a
# folder under `app/`, where none stands today. So the `__init__.py` files under `app/`, at any depth, are held with
# their bytes: this one, empty. What it costs: a new `__init__.py` under `app/`, empty or not, fails this test until
# it is changed on purpose. What it cannot see: a `__path__` changed from another file of the app.
def test_app_init_files_are_expected_and_root_init_is_empty():
    inits = {path.relative_to(ROOT).as_posix(): path.read_bytes() for path in (ROOT / "app").rglob("__init__.py")}
    assert set(inits) == {"app/__init__.py", "app/services/providers/__init__.py"}
    assert inits["app/__init__.py"] == b""


# S11v: S11t holds the `__init__.py` files; the list they would change is reached from any other file of the app:
# `import app as package; package.__path__.append("tests/outside")` in `app/main.py` makes `from app.window import
# ...` read `tests/outside/window.py`, and `package.__spec__.submodule_search_locations` is the same list by another
# way. So no `.py` file under `app/`, read as bytes, holds either text. `sys.path` is not looked for: `import sys`
# fails S11o's list today. What it costs: a text rule sees a name, an attribute, a string handed to `getattr` and a
# comment alike, so no comment under `app/` may say either word. What it cannot see: the word put together from
# parts (`"__pa" "th__"`), written with a letter Python reads as the same (`__p\u00aath__`, typed as the letter), or
# not written at all (the list picked out of `vars(package)`).
def test_no_file_under_app_holds_the_text_of_a_package_path():
    texts = (b"__path__", b"submodule_search_locations")
    files = [path for path in (ROOT / "app").rglob("*.py") if any(text in path.read_bytes() for text in texts)]
    assert sorted(path.relative_to(ROOT).as_posix() for path in files) == []


# S11x: Python reads a name after bringing its letters to one form, so `package.__p\u00aath__`, typed as the letter,
# is `package.__path__` to Python and another text to S11t and S11v, which read bytes. So every `.py` file under
# `app/` is written in ASCII. What it costs: a text of the app with another letter in it (a name in a message, an
# ellipsis) is written with an escape (`"\u2026"`) until this test is changed on purpose, and no comment holds one.
# What it cannot see: a file that names another encoding in its first lines, whose ASCII bytes are other letters.
def test_every_py_file_under_app_is_written_in_ascii():
    files = [path for path in (ROOT / "app").rglob("*.py") if not path.read_bytes().isascii()]
    assert sorted(path.relative_to(ROOT).as_posix() for path in files) == []


# S11p: Python lets a first- or second-line comment select a different source encoding; the rest of the text checks
# assume ASCII bytes have their usual meaning, so app modules must use the default UTF-8 encoding without a BOM.
def test_app_python_files_have_no_encoding_declaration_or_bom():
    coding_line = re.compile(rb"^[ \t\f]*#.*?coding[:=]\s*([-\w.]+)")
    byte_order_marks = (b"\xef\xbb\xbf", b"\x00\x00\xfe\xff", b"\xff\xfe\x00\x00", b"\xfe\xff", b"\xff\xfe")
    for path in sorted((ROOT / "app").rglob("*.py")):
        source = path.read_bytes()
        shown = path.relative_to(ROOT).as_posix()
        assert not source.startswith(byte_order_marks), shown
        lines = re.split(rb"\r\n|\r|\n", source, maxsplit=2)[:2]
        assert not any(coding_line.search(line) for line in lines), shown


# S17a: the pages at `/docs` and `/redoc` run scripts from a CDN on the API's own origin, and `/openapi.json` describes
# every endpoint. A setting, off as shipped, decides the three arguments `FastAPI(...)` takes for them; the app itself
# is built with them since S17b, below. The whole dict is compared: without the schema both pages answer 404 whatever
# their own arguments say, so answers alone cannot show one left on. The pages are asked of the app only: nothing
# they name is fetched.
DOCS_OFF = {"docs_url": None, "redoc_url": None, "openapi_url": None}
DOCS_ON = {"docs_url": "/docs", "redoc_url": "/redoc", "openapi_url": "/openapi.json"}
DOCS_PATHS = ["/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect"]


def test_api_docs_are_off_by_default_and_in_the_tests(defaults):
    assert defaults.API_DOCS_ENABLED is settings.API_DOCS_ENABLED is False


@pytest.mark.parametrize("enabled, urls", [
    (False, DOCS_OFF), (True, DOCS_ON), (None, DOCS_OFF), (0, DOCS_OFF), (1, DOCS_OFF), ("true", DOCS_OFF), ("false", DOCS_OFF),
])
def test_docs_urls_are_all_off_unless_the_setting_is_true_itself(monkeypatch, enabled, urls):
    monkeypatch.setattr(settings, "API_DOCS_ENABLED", enabled)
    assert docs_urls() == urls


@pytest.mark.parametrize("enabled, status", [(False, 404), (True, 200)])
def test_fresh_app_built_with_docs_urls_has_the_four_docs_paths_only_when_they_are_on(monkeypatch, enabled, status):
    monkeypatch.setattr(settings, "API_DOCS_ENABLED", enabled)
    fresh = TestClient(FastAPI(**docs_urls()))
    assert [fresh.get(path).status_code for path in DOCS_PATHS] == [status] * 4


# S17b: the app is built with `docs_urls()`. With the setting off, as shipped and in the tests, none of the four paths
# is there: each gets the 404 of a path that never was. The app's own three arguments are compared too: answers
# alone cannot see a schema left open at another path, or a page that is off only because the schema is.
def test_app_with_the_docs_setting_off_answers_404_on_each_docs_path(client):
    assert [(answer.status_code, answer.json()) for answer in map(client.get, DOCS_PATHS)] == [(404, NOT_FOUND)] * 4
    assert {name: getattr(app, name) for name in DOCS_OFF} == DOCS_OFF


def test_fastapi_title_uses_the_project_name_setting(monkeypatch):
    monkeypatch.setattr(settings, "PROJECT_NAME", "Agency")
    again = runpy.run_path(str(ROOT / "app" / "main.py"))

    assert again["app"].title == "Agency API"


# S17d: with the setting off, three `None` written by hand in `FastAPI(` answer the same, and the setting would switch
# nothing on. So the module is read anew with the setting on, as a server started with it reads it: the fresh app has
# the four paths and FastAPI's own three arguments. No `with`: the lifespan must not run, or a scheduler would start.
def test_app_read_anew_with_the_docs_setting_on_answers_200_on_each_docs_path(monkeypatch):
    monkeypatch.setattr(settings, "API_DOCS_ENABLED", True)
    again = runpy.run_path(str(ROOT / "app" / "main.py"))
    fresh = TestClient(again["app"], base_url=f"http://{HOST}")
    answers = [fresh.get(path) for path in DOCS_PATHS]
    assert [answer.status_code for answer in answers] == [200] * 4
    assert all(answer.headers["content-security-policy"] == SECURITY_HEADERS["Content-Security-Policy"] for answer in answers)
    assert {name: getattr(again["app"], name) for name in DOCS_ON} == DOCS_ON


# Q18d: the lowest level of the app's own log lines is a setting, INFO as shipped and in the tests. The four names in
# capitals are taken and nothing else: any other value stops the start, named by its setting and not repeated.
def test_log_level_is_one_of_four_names_and_any_other_value_is_refused_and_not_repeated(defaults):
    assert defaults.LOG_LEVEL == settings.LOG_LEVEL == "INFO"
    for name in ["DEBUG", "INFO", "WARNING", "ERROR"]:
        assert Settings(_env_file=None, LOG_LEVEL=name).LOG_LEVEL == name
    for value in ["info", "CRITICAL", "10", "", f"loud-{MARKER}"]:
        with pytest.raises(ValidationError) as raised:
            Settings(_env_file=None, LOG_LEVEL=value)
        shown = f"{raised.value} {raised.value!r}"
        assert "LOG_LEVEL" in shown and MARKER not in shown
