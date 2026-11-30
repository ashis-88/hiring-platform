"""End-to-end fixtures: a real Outreach_Service process on a migrated database.

Needs the Outreach_Service checkout next to this repository with its virtualenv created
(``uv sync`` in that checkout). Without it, the end-to-end tests are skipped.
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

    database = "candidate_outreach_e2e"
    admin_dsn = postgres_urls.admin.replace("postgresql+psycopg://", "postgresql://")
    with psycopg.connect(admin_dsn, autocommit=True) as connection:
        connection.execute(f"DROP DATABASE IF EXISTS {database}")
        connection.execute(f"CREATE DATABASE {database}")
    url = _with_database(postgres_urls.admin, database)
    environment = {**os.environ, "CANDIDATE_OUTREACH_DATABASE_URL": url, "PYTHONUTF8": "1"}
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
        cwd=CHECKOUT, env=environment, capture_output=True, text=True, timeout=300,
    )  # fmt: skip
    if migrated.returncode != 0:
        pytest.fail(f"Outreach_Service migrations failed:\n{migrated.stderr[-2000:]}")

    port, token, tenant = _free_port(), f"e2e-{uuid4().hex}", uuid4()
    process = subprocess.Popen(
        [str(python), str(LAUNCHER)],
        cwd=CHECKOUT,
        env={
            **environment,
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
        deadline = time.monotonic() + 60
        while True:
            if process.poll() is not None:
                output = process.stdout.read() if process.stdout else ""
                pytest.fail(f"Outreach_Service exited early:\n{output[-3000:]}")
            try:
                with urllib.request.urlopen(f"{base}/health/live", timeout=2) as response:
                    if response.status == 200:
                        break
            except OSError:
                pass
            if time.monotonic() > deadline:
                pytest.fail("Outreach_Service did not become live")
            time.sleep(0.5)
        yield Outreach(base_url=base, token=token, tenant_id=tenant, dsn=url.replace(
            "postgresql+psycopg://", "postgresql://"))  # fmt: skip
    finally:
        process.terminate()
        try:
            process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            process.kill()
