"""Shared fixtures. Integration tests use real Postgres and Redis."""

import asyncio
import os

import asyncpg
import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)

from app import db

TEST_DB_NAME = "agent_test"


def _test_database_url() -> str:
    base = os.environ["DATABASE_URL"]
    return base.rsplit("/", 1)[0] + "/" + TEST_DB_NAME


async def _recreate_test_database() -> None:
    conn = await asyncpg.connect(os.environ["DATABASE_URL"])
    try:
        await conn.execute(
            f"DROP DATABASE IF EXISTS {TEST_DB_NAME} WITH (FORCE)"
        )
        await conn.execute(f"CREATE DATABASE {TEST_DB_NAME}")
    finally:
        await conn.close()


@pytest.fixture(scope="session")
def test_database_url() -> str:
    """A fresh, empty database for the whole test session."""
    asyncio.run(_recreate_test_database())
    return _test_database_url()


@pytest.fixture
async def fresh_database_url():
    """A brand-new, empty database (no schema), dropped afterwards."""
    name = "agent_fresh"
    admin = await asyncpg.connect(os.environ["DATABASE_URL"])
    try:
        await admin.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
        await admin.execute(f"CREATE DATABASE {name}")
    finally:
        await admin.close()
    yield os.environ["DATABASE_URL"].rsplit("/", 1)[0] + "/" + name
    admin = await asyncpg.connect(os.environ["DATABASE_URL"])
    try:
        await admin.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
    finally:
        await admin.close()


@pytest.fixture
async def pool(test_database_url):
    """A pool on the test database with the schema applied and empty."""
    pool = await db.create_pool(test_database_url)
    await db.apply_schema(pool)
    await db.truncate_all(pool)
    yield pool
    await pool.close()


@pytest.fixture(scope="session", autouse=True)
def span_exporter():
    """Every span any test produces lands here (D25)."""
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    trace.set_tracer_provider(provider)
    return exporter


@pytest.fixture
def spans(span_exporter):
    """The exporter, emptied for this test."""
    span_exporter.clear()
    return span_exporter
