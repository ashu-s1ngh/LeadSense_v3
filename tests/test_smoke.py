import asyncio
import io
import logging
import os
import re
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

import anyio
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.core.config import settings
from app.db.session import SESSION_OPTIONS, AsyncSessionLocal, engine_options, get_db
from app.main import LOG_HANDLER, app, setup_logging, undo_logging
from app.services.automation import auto_sync_github_gigs
from app.services.github import GitHubProvider, ProviderError

ROOT = Path(__file__).resolve().parents[1]
LEAD = {"title": "Fix my API", "url": "https://example.com/gig/1", "source": "manual", "tech_stack": ["python"]}


def test_root_is_alive(client):
    response = client.get("/", follow_redirects=False)
    assert response.status_code == 307
    assert response.headers["location"] == "/dashboard/"


def test_health_reports_a_connected_database(client):
    response = client.get("/health")

    assert (response.status_code, response.json()) == (
        200,
        {"status": "healthy", "database": "connected"},
    )


def test_health_reports_unavailable_when_the_leads_table_is_missing(client, monkeypatch):
    async def database_without_tables():
        blank_engine = create_async_engine(
            "sqlite+aiosqlite://",
            poolclass=StaticPool,
            **engine_options(settings.DB_ECHO),
        )
        try:
            factory = async_sessionmaker(bind=blank_engine, **SESSION_OPTIONS)
            async with factory() as session:
                yield session
        finally:
            await blank_engine.dispose()

    monkeypatch.setitem(app.dependency_overrides, get_db, database_without_tables)
    response = client.get("/health")

    assert (response.status_code, response.json()) == (
        503,
        {"detail": "Database unavailable"},
    )


def test_health_returns_a_fixed_error_when_the_database_query_raises(client, monkeypatch):
    class BrokenSession:
        async def execute(self, statement):
            raise SQLAlchemyError("sensitive database detail")

    async def broken_database():
        yield BrokenSession()

    monkeypatch.setitem(app.dependency_overrides, get_db, broken_database)
    response = client.get("/health")

    assert (response.status_code, response.json()) == (
        503,
        {"detail": "Database unavailable"},
    )
    assert "sensitive database detail" not in response.text


def test_leads_start_empty(client):
    assert client.get("/leads/").json() == []


def test_create_lead_is_stored_and_listed(client):
    created = client.post("/leads/", json=LEAD)
    assert created.status_code == 200
    listed = client.get("/leads/").json()
    assert [lead["url"] for lead in listed] == [LEAD["url"]]
    assert listed[0]["id"] == created.json()["id"]


def test_each_test_gets_its_own_database(client):
    assert client.get("/leads/").json() == []


def test_fetch_leads_maps_github_items(fake_github, issue):
    github = fake_github([issue(7, title="Async bug", login="alice")])
    (lead,) = asyncio.run(GitHubProvider().fetch_leads("fastapi"))
    assert (lead.title, str(lead.url), lead.source, lead.author, lead.tech_stack) == (
        "Async bug", "https://github.com/acme/repo/issues/7", "GitHub", "alice", ["fastapi"],
    )
    url, kwargs = github.calls[0]
    assert url == "https://api.github.com/search/issues"
    assert kwargs["params"]["q"] == '"fastapi" state:open type:issue'


def test_fetch_leads_raises_on_github_error(fake_github):
    fake_github(status=503)
    with pytest.raises(ProviderError) as raised:
        asyncio.run(GitHubProvider().fetch_leads("fastapi"))
    # The type itself, not a subclass, and the whole text: only a `ProviderError` becomes the sync route's fixed 502.
    assert (type(raised.value), str(raised.value)) == (ProviderError, "Failed to fetch leads from GitHub: 503")


def test_scheduled_job_saves_new_leads_once(client, fake_github, issue):
    fake_github([issue(1), issue(2)])
    asyncio.run(auto_sync_github_gigs())
    asyncio.run(auto_sync_github_gigs())
    leads = client.get("/leads/").json()
    assert len(leads) == 2
    assert {lead["comfort_score"] for lead in leads} == {4}


# S20b: a run of the job that goes well tells it in the log, at INFO, under the job's own name: that it started, then
# how many leads it saved or that it found none new. The count is of the leads saved, not fetched: three are
# fetched, one of them a repeat. Nothing of it is printed, where it would stand bare.
def test_scheduled_job_logs_its_start_and_what_it_saved_and_prints_nothing(client, fake_github, issue, caplog, capsys):
    caplog.set_level(logging.INFO, logger="app.services.automation")  # outside the running app INFO is dropped
    fake_github([issue(1), issue(2), issue(2)])
    asyncio.run(auto_sync_github_gigs())
    asyncio.run(auto_sync_github_gigs())
    lines = [(r.levelname, r.getMessage()) for r in caplog.records if r.name == "app.services.automation"]
    assert lines == [("INFO", "Background sync started"), ("INFO", "Background sync saved 2 new leads"),
                     ("INFO", "Background sync started"), ("INFO", "Background sync found no new leads")]
    assert "".join(capsys.readouterr()) == ""


def test_network_is_blocked():
    # One socket, closed first: without the guard nothing can leave it. The real `connect` and `sendto` then raise
    # `OSError`, and `connect_ex` raises nothing and hands back 9. UDP, as `sendto` and (where available) `sendmsg`
    # take an address there; the guard reads the address before the socket, of either kind, open or closed.
    sock = socket.socket(type=socket.SOCK_DGRAM)
    sock.close()
    for call in (sock.connect, sock.connect_ex):
        with pytest.raises(RuntimeError, match="blocked"):
            call(("192.0.2.1", 80))
    for args in ((b"", ("192.0.2.1", 80)), (b"", 0, ("192.0.2.1", 80))):
        with pytest.raises(RuntimeError, match="blocked"):
            sock.sendto(*args)
    if hasattr(socket.socket, "sendmsg"):
        with pytest.raises(RuntimeError, match="blocked"):
            sock.sendmsg([b""], [], 0, ("192.0.2.1", 80))
    # A host in numbers, never a name, `getaddrinfo` always with its numbers-only flag and `getnameinfo` with both of
    # its own: without the guard the real call hands the numbers back and asks no name server. Not so for
    # `gethostbyaddr`: its real call would ask one, so it is only ever called here behind the guard.
    with pytest.raises(RuntimeError, match="blocked"):
        socket.getaddrinfo("192.0.2.1", 443, flags=socket.AI_NUMERICHOST)
    for lookup in (socket.gethostbyname, socket.gethostbyname_ex, socket.gethostbyaddr):
        with pytest.raises(RuntimeError, match="blocked"):
            lookup("192.0.2.1")
    with pytest.raises(RuntimeError, match="blocked"):
        socket.getnameinfo(("192.0.2.1", 80), socket.NI_NUMERICHOST | socket.NI_NUMERICSERV)


PROBE = """\
import socket
from tests.network_guard import block_network
block_network()
sock = socket.socket(type=socket.SOCK_DGRAM)
sock.close()
sock.sendto(b"", ("192.0.2.1", 80))
"""


# 1.4k: a probe script gets the guard with one import and one plain call, with Python's own `setattr`; the suite only
# ever calls it through the fixture. A child, since a fresh Python is what a probe is: it imports neither `conftest.py`
# nor `app`, and nothing the fixture set reaches it. The socket is closed first, so nothing can be sent with or
# without the guard: without it the child ends with `OSError`. The 5 seconds are below `pytest.ini`'s 10.
# 1.4n: the child's environment is written here, a list of names it may take and nothing else: a variable of whoever
# runs the tests (colours, `PYTHONSAFEPATH`, a new one of a later Python) would change what it finds or prints.
# `SYSTEMROOT` alone, as Python does not start on Windows without it.
def test_a_fresh_python_gets_the_guard_with_one_import_and_one_call():
    result = subprocess.run(
        [sys.executable, "-B", "-c", PROBE], cwd=ROOT, capture_output=True, text=True, timeout=5,
        env={name: os.environ[name] for name in ("SYSTEMROOT",) if name in os.environ},
    )
    assert (result.returncode, result.stdout) == (1, "")
    assert result.stderr.splitlines()[-1] == "RuntimeError: network access is blocked in tests: ('192.0.2.1', 80)"


async def running_loop_type():
    return type(asyncio.get_running_loop())


# 1.4d: the guard replaces names of the `socket` module, which a loop with sockets of its own (uvloop) never asks:
# it would go past the guard without a sign. `asyncio.run`'s loop here; the test client's is the next test's.
def test_the_loop_asyncio_run_gives_the_tests_is_asyncios_own():
    assert asyncio.run(running_loop_type()).__module__.startswith("asyncio.")


# 1.4j: the test client opens its own loop for each request, through anyio, with its `async_backend`'s backend and
# options: `use_uvloop` among them brings uvloop's loop with no policy set. The call below is the client's own.
def test_the_loop_the_test_client_opens_is_asyncios_own(client):
    with anyio.from_thread.start_blocking_portal(**client.async_backend) as portal:
        assert portal.call(running_loop_type).__module__.startswith("asyncio.")


def test_temp_files_stay_inside_the_repo(tmp_path):
    assert Path(tempfile.gettempdir()).resolve().is_relative_to(ROOT)
    assert tmp_path.resolve().is_relative_to(ROOT)


# 1.5a: a test that hangs ends the whole run after 10 seconds, with a traceback that names it. Both are pytest's own
# options, set in `pytest.ini`; without the second the traceback is written and the run hangs on. The limit is below
# the tests' body deadline, so a test that waits for that deadline is still running, and is named, when it ends.
def test_a_test_that_hangs_ends_the_run(pytestconfig):
    limit = float(pytestconfig.getini("faulthandler_timeout"))
    assert limit == 10
    assert limit < settings.BODY_TIMEOUT_SECONDS
    assert pytestconfig.getini("faulthandler_exit_on_timeout") is True


def test_test_sessions_are_built_like_real_ones(session_factory):
    def options(factory):
        return {**factory.kw, "bind": None, "class_": factory.class_}

    def engine_built(factory):
        engine = factory.kw["bind"]
        return {"echo": engine.echo, "hide_parameters": engine.sync_engine.hide_parameters}

    assert options(session_factory) == options(AsyncSessionLocal) == {**SESSION_OPTIONS, "bind": None}
    assert engine_built(session_factory) == engine_built(AsyncSessionLocal) == engine_options(settings.DB_ECHO)


# Q18a: a log line of the app carries time, level and name, and INFO is let through. The one handler is on the `app`
# logger once, however often it is put there, and the undo leaves the logger as it was found.
# Q18c: the same handler is on the `apscheduler` logger from WARNING up, so the scheduler's line about a missed run
# has the same form; its INFO lines stay out. The undo leaves that logger as it was found too.
def test_app_log_line_carries_time_level_and_name_and_the_setup_is_undone(monkeypatch):
    stream, logger, scheduler_logger = io.StringIO(), logging.getLogger("app"), logging.getLogger("apscheduler")
    monkeypatch.setattr(LOG_HANDLER, "stream", stream)
    try:
        setup_logging()
        setup_logging()
        assert logger.handlers == [LOG_HANDLER]
        assert (scheduler_logger.handlers, scheduler_logger.level) == ([LOG_HANDLER], logging.WARNING)
        logging.getLogger("app.services.github").info("a made-up line")
        logging.getLogger("apscheduler.scheduler").info("a made-up line that is not shown")
        logging.getLogger("apscheduler.scheduler").warning("a made-up warning")
        assert re.fullmatch(
            r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3} INFO app\.services\.github: a made-up line\n"
            r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3} WARNING apscheduler\.scheduler: a made-up warning\n", stream.getvalue())
    finally:
        undo_logging()  # also when an assert fails: nothing is left on the logger for the other tests
    assert (logger.handlers, logger.level) == ([], logging.NOTSET)
    assert (scheduler_logger.handlers, scheduler_logger.level) == ([], logging.NOTSET)


# Q18e: the level of the app's own lines is the setting `LOG_LEVEL`, read each time the logging is set up: with WARNING
# an INFO line of the app is not written and a warning is. The scheduler's logger stays at WARNING whatever the
# setting says: lower, its lines would repeat the job's own; higher, a missed run would be lost.
def test_app_log_level_is_the_setting_and_the_schedulers_level_is_not(monkeypatch):
    stream, logger, scheduler_logger = io.StringIO(), logging.getLogger("app"), logging.getLogger("apscheduler")
    monkeypatch.setattr(LOG_HANDLER, "stream", stream)
    try:
        monkeypatch.setattr(settings, "LOG_LEVEL", "WARNING")
        setup_logging()
        logging.getLogger("app.services.github").info("a made-up line that is not shown")
        logging.getLogger("app.services.github").warning("a made-up warning")
        assert re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3} WARNING app\.services\.github: a made-up warning\n", stream.getvalue())
        monkeypatch.setattr(settings, "LOG_LEVEL", "DEBUG")
        setup_logging()
        assert (logger.level, scheduler_logger.level) == (logging.DEBUG, logging.WARNING)
    finally:
        undo_logging()  # also when an assert fails: nothing is left on the loggers for the other tests
    assert (logger.handlers, logger.level) == ([], logging.NOTSET)
    assert (scheduler_logger.handlers, scheduler_logger.level) == ([], logging.NOTSET)


# Q18b: the running app does both itself: the setup at its start, so a line written while it runs is printed, and the
# undo at its end. The scheduler is switched off, so the full start-up and shutdown has no job to fire.
# Q18c: the `apscheduler` logger gets its handler and level from the running app and loses them with it, the same way.
def test_running_app_sets_its_logging_up_at_the_start_and_undoes_it_at_the_end(monkeypatch):
    stream, logger, scheduler_logger = io.StringIO(), logging.getLogger("app"), logging.getLogger("apscheduler")
    monkeypatch.setattr(settings, "SCHEDULER_ENABLED", False)
    monkeypatch.setattr(LOG_HANDLER, "stream", stream)
    try:
        with TestClient(app, base_url="http://127.0.0.1:8000"):
            assert logger.handlers == [LOG_HANDLER]
            assert (scheduler_logger.handlers, scheduler_logger.level) == ([LOG_HANDLER], logging.WARNING)
            logging.getLogger("app.services.github").info("a made-up line")
            assert re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3} INFO app\.services\.github: a made-up line\n", stream.getvalue())
        assert (logger.handlers, logger.level) == ([], logging.NOTSET)
        assert (scheduler_logger.handlers, scheduler_logger.level) == ([], logging.NOTSET)
    finally:
        undo_logging()  # also when the app's own undo is missing: nothing is left on the logger for the other tests
