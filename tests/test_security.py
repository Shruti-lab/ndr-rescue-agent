"""Cross-cutting security checks (M6 / project security policy): headers, generic errors, config guards."""

from __future__ import annotations

import logging
from datetime import date

import httpx
import pytest
from pydantic import ValidationError

from ndr_rescue_agent.config import Settings
from ndr_rescue_agent.main import create_app
from ndr_rescue_agent.orchestrator import Orchestrator
from ndr_rescue_agent.store import Store

from fakes import BASE, FakeTms

MON = date(2026, 12, 21)
TOKEN = "console-token-0123456789abcdef"


def build():
    tms = FakeTms(MON)
    orch = Orchestrator(Store(":memory:"), tms.factory(), default_api_key="tms_testkey", today_fn=lambda: MON)
    settings = Settings(_env_file=None, tms_base_url=BASE, console_token=TOKEN, eval_hooks=True)
    app = create_app(settings=settings, orchestrator=orch)
    return app, httpx.AsyncClient(transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test")


async def test_security_headers_on_every_kind_of_response():
    app, client = build()
    for path in ("/health", "/api/console/metrics", "/nope", "/chat/", "/console/"):
        r = await client.get(path)
        assert r.headers["x-content-type-options"] == "nosniff", path
        assert r.headers["referrer-policy"] == "no-referrer", path
        assert r.headers["cache-control"] == "no-store", path
        assert "frame-ancestors 'none'" in r.headers["content-security-policy"], path


async def test_unexpected_error_is_generic_and_logged_without_detail(caplog):
    app, client = build()

    @app.get("/boom")
    def boom():
        raise RuntimeError("secret-db-path /var/lib/ndr-agent/ndr_agent.db")

    with caplog.at_level(logging.ERROR):
        r = await client.get("/boom")
    assert r.status_code == 500 and r.json() == {"error": "Internal error"}
    assert "secret-db-path" not in r.text and "Traceback" not in r.text
    assert "secret-db-path" not in caplog.text


@pytest.mark.parametrize("host", ["0.0.0.0", "::", ""])
def test_wildcard_bind_is_rejected(host):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, bind_host=host)


def test_plain_http_to_remote_hosts_is_rejected():
    with pytest.raises(ValidationError):
        Settings(_env_file=None, tms_base_url="http://tms.example.com")
    with pytest.raises(ValidationError):
        Settings(_env_file=None, llm_endpoint="http://llm.example.com/v1")


def test_weak_console_token_is_rejected_and_secrets_never_appear_in_repr():
    with pytest.raises(ValidationError):
        Settings(_env_file=None, console_token="short")
    s = Settings(_env_file=None, console_token=TOKEN, tms_api_key="tms_secretkey_value", llm_api_key="llm_secretkey_value")
    text = repr(s) + str(s.model_dump())
    assert TOKEN not in text and "tms_secretkey_value" not in text and "llm_secretkey_value" not in text
