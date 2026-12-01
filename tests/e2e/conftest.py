"""End-to-end fixtures: a real Outreach_Service process on a migrated database and, for the full
chain, the real Interview Agent app with fake vendors.

Needs the Outreach_Service checkout next to this repository with its virtualenv created
(``uv sync`` in that checkout), and for the full chain the Interview Agent checkout
(``ai-interview-agent_Service``) with its ``.venv``. Without them, the tests that need them are
skipped.
"""

import os
import socket
import subprocess
import sys
import time
import urllib.request
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit
from uuid import UUID, uuid4

import psycopg
import pytest

from tests.conftest import PostgresUrls
from tests.integration.conftest import admin_db, app_db, make_tenant  # noqa: F401
from tests.outreach_contract import CHECKOUT

ROOT = Path(__file__).resolve().parents[2]
LAUNCHER = ROOT / "scripts" / "e2e" / "outreach_local.py"
# The Interview Agent checkout next to this one; its launcher runs the real agent app with fake
# vendors (Recall, Gemini) and plays the meeting bot.
AGENT_CHECKOUT = ROOT.parent / "ai-interview-agent_Service"
AGENT_LAUNCHER = AGENT_CHECKOUT / "scripts" / "e2e_fake_agent.py"


@dataclass(frozen=True)
class Outreach:
    base_url: str
    token: str
    tenant_id: UUID
    dsn: str


def _python() -> Path:
    name = "Scripts/python.exe" if sys.platform == "win32" else "bin/python"
    return CHECKOUT / ".venv" / name


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _with_database(url: str, name: str) -> str:
    parts = urlsplit(url)
    return urlunsplit(parts._replace(path=f"/{name}"))


@pytest.fixture(scope="session")
def outreach(postgres_urls: PostgresUrls) -> Iterator[Outreach]:
    python = _python()
    if not python.exists():
        pytest.skip(f"Outreach_Service virtualenv not found at {python}; run `uv sync` there")
    url = _migrated_database(python, postgres_urls, "candidate_outreach_e2e")
    port, token, tenant = _free_port(), f"e2e-{uuid4().hex}", uuid4()
    process = subprocess.Popen(
        [str(python), str(LAUNCHER)],
        cwd=CHECKOUT,
        env={
            **_outreach_env(url),
            "OUTREACH_DATABASE_URL": url,
            "OUTREACH_PORT": str(port),
            "OUTREACH_UPSTREAM_TOKEN": token,
            "OUTREACH_TENANT_ID": str(tenant),
        },
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    base = f"http://127.0.0.1:{port}/v1"
    try:
        _wait_live(process, f"{base}/health/live", "Outreach_Service", 60)
        yield Outreach(base_url=base, token=token, tenant_id=tenant, dsn=url.replace(
            "postgresql+psycopg://", "postgresql://"))  # fmt: skip
    finally:
        _stop(process)


def _outreach_env(url: str) -> dict[str, str]:
    return {**os.environ, "CANDIDATE_OUTREACH_DATABASE_URL": url, "PYTHONUTF8": "1"}


def _migrated_database(python: Path, postgres_urls: PostgresUrls, database: str) -> str:
    admin_dsn = postgres_urls.admin.replace("postgresql+psycopg://", "postgresql://")
    with psycopg.connect(admin_dsn, autocommit=True) as connection:
        connection.execute(f"DROP DATABASE IF EXISTS {database}")
        connection.execute(f"CREATE DATABASE {database}")
    url = _with_database(postgres_urls.admin, database)
    # The Outreach_Service migrates with an async engine; on Windows psycopg needs a selector loop.
    alembic = (
        "import asyncio, sys\n"
        "if sys.platform == 'win32':\n"
        "    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())\n"
        "from alembic.config import main\n"
        "main(argv=['upgrade', 'head'])\n"
    )
    migrated = subprocess.run(
        [str(python), "-c", alembic],
        cwd=CHECKOUT, env=_outreach_env(url), capture_output=True, text=True, timeout=300,
    )  # fmt: skip
    if migrated.returncode != 0:
        pytest.fail(f"Outreach_Service migrations failed:\n{migrated.stderr[-2000:]}")
    return url


def _output(process: "subprocess.Popen[str]", log: Path | None) -> str:
    if log is not None:
        return log.read_text(encoding="utf-8", errors="replace")
    return process.stdout.read() if process.stdout else ""


def _wait_live(
    process: "subprocess.Popen[str]",
    url: str,
    name: str,
    seconds: float,
    log: Path | None = None,
    ready_marker: str | None = None,
) -> None:
    deadline = time.monotonic() + seconds
    while True:
        if process.poll() is not None:
            pytest.fail(f"{name} exited early:\n{_output(process, log)[-3000:]}")
        try:
            with urllib.request.urlopen(url, timeout=2) as response:
                if response.status == 200 and (
                    ready_marker is None
                    or (log is not None and ready_marker in _output(process, log))
                ):
                    return
        except OSError:
            pass
        if time.monotonic() > deadline:
            tail = _output(process, log)[-3000:] if log is not None else ""
            pytest.fail(f"{name} did not become live\n{tail}")
        time.sleep(0.5)


def _stop(process: "subprocess.Popen[str]") -> None:
    process.terminate()
    try:
        process.wait(timeout=15)
    except subprocess.TimeoutExpired:
        process.kill()


# ----- Phase B: the full chain -----


@dataclass(frozen=True)
class OutreachChain:
    """An Outreach_Service set up for the full chain: worker, principals, secrets, subscription."""

    base_url: str
    tenant_id: UUID
    dsn: str
    upstream_token: str
    downstream_token: str
    reviewer_token: str
    status_secret: str
    bolna_token: str
    hiring_platform_port: int
    log: Path

    @property
    def status_events_url(self) -> str:
        return (
            f"http://127.0.0.1:{self.hiring_platform_port}/v1/tenants/{self.tenant_id}"
            "/outreach/status-events"
        )


@dataclass(frozen=True)
class FakeAgent:
    base_url: str
    api_key: str
    log: Path
    process: "subprocess.Popen[str]"

    def wait_ready(self) -> None:
        # The agent imports the Gemini and Recall SDKs at start-up, which takes a while; the
        # fixture starts it first so that overlaps the Outreach_Service migrations.
        _wait_live(self.process, f"{self.base_url}/agent", "Interview Agent", 180, self.log)


@pytest.fixture(scope="session")
def outreach_chain(
    postgres_urls: PostgresUrls, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[OutreachChain]:
    python = _python()
    if not python.exists():
        pytest.skip(f"Outreach_Service virtualenv not found at {python}; run `uv sync` there")
    url = _migrated_database(python, postgres_urls, "candidate_outreach_e2e_chain")
    port, hp_port, tenant = _free_port(), _free_port(), uuid4()
    chain = OutreachChain(
        base_url=f"http://127.0.0.1:{port}/v1",
        tenant_id=tenant,
        dsn=url.replace("postgresql+psycopg://", "postgresql://"),
        upstream_token=f"up-{uuid4().hex}",
        downstream_token=f"down-{uuid4().hex}",
        reviewer_token=f"rev-{uuid4().hex}",
        status_secret=f"status-{uuid4().hex}",
        bolna_token=f"bolna-{uuid4().hex}",
        hiring_platform_port=hp_port,
        log=tmp_path_factory.mktemp("outreach") / "outreach.log",
    )
    with chain.log.open("w", encoding="utf-8") as sink:
        process = subprocess.Popen(
            [str(python), str(LAUNCHER)],
            cwd=CHECKOUT,
            env={
                **_outreach_env(url),
                "OUTREACH_DATABASE_URL": url,
                "OUTREACH_PORT": str(port),
                "OUTREACH_TENANT_ID": str(tenant),
                "OUTREACH_UPSTREAM_TOKEN": chain.upstream_token,
                "OUTREACH_DOWNSTREAM_TOKEN": chain.downstream_token,
                "OUTREACH_REVIEWER_TOKEN": chain.reviewer_token,
                "OUTREACH_STATUS_WEBHOOK_SECRET": chain.status_secret,
                "OUTREACH_BOLNA_WEBHOOK_TOKEN": chain.bolna_token,
                "OUTREACH_STATUS_EVENTS_URL": chain.status_events_url,
                "OUTREACH_EMBEDDED_WORKER": "1",
                "OUTREACH_CONTACT_PERMISSION_BASIS": "upstream_attestation",
            },
            stdout=sink,
            stderr=subprocess.STDOUT,
            text=True,
        )
    try:
        _wait_live(
            process, f"{chain.base_url}/health/live", "Outreach_Service", 90, chain.log, " ready "
        )
        yield chain
    finally:
        _stop(process)


@pytest.fixture(scope="session")
def fake_agent(tmp_path_factory: pytest.TempPathFactory) -> Iterator[FakeAgent]:
    python = (
        AGENT_CHECKOUT
        / ".venv"
        / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    )
    if not (python.exists() and AGENT_LAUNCHER.exists()):
        pytest.skip(f"Interview Agent checkout with .venv and {AGENT_LAUNCHER.name} not found")
    port = _free_port()
    log = tmp_path_factory.mktemp("agent") / "agent.log"
    with log.open("w", encoding="utf-8") as sink:
        process = subprocess.Popen(
            [str(python), str(AGENT_LAUNCHER)],
            cwd=AGENT_CHECKOUT,
            env={
                **os.environ,
                "PYTHONUTF8": "1",
                "AGENT_E2E_API_KEY": (api_key := f"agent-{uuid4().hex}"),
                "AGENT_E2E_PORT": str(port),
                "AGENT_E2E_TALK_DELAY_SECONDS": "2",
            },
            stdout=sink,
            stderr=subprocess.STDOUT,
            text=True,
        )
    try:
        yield FakeAgent(f"http://127.0.0.1:{port}", api_key, log, process)
    finally:
        _stop(process)
