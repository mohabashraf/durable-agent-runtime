"""Each process turns on JSON logs when LOG_JSON is set (D25)."""

import asyncio
import dataclasses
import logging
import os

import pytest

from app.config import Settings
from app.logs import JsonFormatter

pytestmark = pytest.mark.integration


@pytest.fixture
def json_service():
    """Name of the service owning the root JSON handler, then cleanup."""

    def owner():
        handlers = [
            h
            for h in logging.getLogger().handlers
            if isinstance(h.formatter, JsonFormatter)
        ]
        return handlers[0].formatter.service if handlers else None

    yield owner
    for handler in list(logging.getLogger().handlers):
        if isinstance(handler.formatter, JsonFormatter):
            logging.getLogger().removeHandler(handler)


def test_api_logs_json_when_asked(json_service):
    from app.api.main import create_app

    create_app(dataclasses.replace(Settings(), log_json=True))

    assert json_service() == "api"


async def test_worker_logs_json_when_asked(json_service, test_database_url):
    from app.worker.__main__ import serve

    settings = dataclasses.replace(
        Settings.from_env(os.environ),
        database_url=test_database_url,
        log_json=True,
    )
    stop = asyncio.Event()
    stop.set()
    await serve(settings, stop)

    assert json_service() == "worker"


@pytest.mark.parametrize(
    ("module", "service"),
    [
        ("services.fake_llm.main", "fake-llm"),
        ("services.fake_payments.main", "fake-payments"),
    ],
)
def test_fake_services_log_json_when_asked(
    json_service, monkeypatch, tmp_path, module, service
):
    import importlib

    monkeypatch.setenv("LOG_JSON", "1")
    create_app = importlib.import_module(module).create_app
    if service == "fake-payments":
        from services.fake_payments.config import PaymentsConfig

        create_app(PaymentsConfig(db_path=str(tmp_path / "p.db")))
    else:
        from services.fake_llm.config import LLMConfig

        create_app(LLMConfig())

    assert json_service() == service


def test_config_reads_log_json():
    assert Settings.from_env({"LOG_JSON": "1"}).log_json is True
    assert Settings.from_env({}).log_json is False
