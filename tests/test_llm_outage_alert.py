"""Maintainers are emailed when every chat LLM is failing, and when one answers again."""
import asyncio
import contextlib
from unittest.mock import MagicMock

import pytest
import requests
from fastapi.testclient import TestClient

from api.main import create_app
from api.routes import chat
from api.services import gemini, llm_health, openai_service, provider_health
from core.rate_limit import limiter

client = TestClient(create_app())


@pytest.fixture
def sent(monkeypatch):
    mails = []
    monkeypatch.setattr(llm_health, "_send", lambda subject, lines: mails.append((subject, lines)))
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setenv("GEMINI_API_KEY", "g-test")
    provider_health.reset()
    llm_health.reset()
    yield mails
    provider_health.reset()
    llm_health.reset()


def _fail(name, reason="HTTPError: 429"):
    provider_health.failed(name, reason)


# ── Provider health ───────────────────────────────────────────────────────────
class TestProviderHealth:

    def test_one_provider_failing_is_not_an_outage(self, sent):
        _fail("openai")
        assert sent == [] and not openai_service.is_openai_available() and gemini.is_gemini_available()

    def test_every_configured_provider_failing_alerts_once_with_reasons(self, sent):
        _fail("openai")
        _fail("gemini", "RuntimeError: quota exhausted")
        _fail("openai")
        assert [s for s, _ in sent] == ["Chat LLMs unavailable: answering from the keyword fallback"]
        assert "openai: HTTPError: 429" in sent[0][1] and "gemini: RuntimeError: quota exhausted" in sent[0][1]

    def test_an_unconfigured_provider_does_not_hold_off_the_alert(self, sent, monkeypatch):
        monkeypatch.delenv("GEMINI_API_KEY")
        _fail("openai")
        assert "gemini: not configured" in sent[0][1]

    def test_cooldown_expiry_is_not_a_recovery(self, sent, monkeypatch):
        clock = [1000.0]
        monkeypatch.setattr(provider_health.time, "time", lambda: clock[0])
        _fail("openai")
        _fail("gemini")
        clock[0] += provider_health.COOLDOWN_S
        assert openai_service.is_openai_available()     # one retry allowed
        assert [s for s, _ in sent] == ["Chat LLMs unavailable: answering from the keyword fallback"]

    def test_a_success_closes_the_outage(self, sent):
        _fail("openai")
        _fail("gemini")
        _fail("gemini")
        provider_health.succeeded("gemini", started_at=provider_health.time.time())
        subject, lines = sent[-1]
        assert subject == "Chat LLMs recovered" and lines[0].startswith("gemini answered")
        assert "Failed calls during it: 2." in lines

    def test_a_call_that_outlived_its_timeout_is_not_a_recovery(self, sent):
        started = provider_health.time.time() - 50
        _fail("openai", "timed out after 45s")
        _fail("gemini")
        provider_health.succeeded("openai", started_at=started)   # the abandoned thread finishes late
        assert [s for s, _ in sent] == ["Chat LLMs unavailable: answering from the keyword fallback"]
        assert not openai_service.is_openai_available()

    def test_a_call_that_outlived_its_timeout_is_not_a_failure(self, sent, monkeypatch):
        monkeypatch.delenv("GEMINI_API_KEY")   # openai is the only configured provider
        clock = [1000.0]
        monkeypatch.setattr(provider_health.time, "time", lambda: clock[0])
        hung_call_started = clock[0]
        clock[0] += 45
        _fail("openai", "timed out after 45s")                       # chat abandons the hung call
        clock[0] += 75
        provider_health.succeeded("openai", started_at=clock[0] - 2)  # a new call answers
        clock[0] += 120
        provider_health.failed("openai", "ReadTimeout", hung_call_started)   # the hung call raises late
        assert [s for s, _ in sent] == ["Chat LLMs unavailable: answering from the keyword fallback",
                                        "Chat LLMs recovered"]
        assert openai_service.is_openai_available()

    def test_an_open_outage_reminds_after_the_interval(self, sent, monkeypatch):
        clock = [1000.0]
        monkeypatch.setattr(llm_health.time, "time", lambda: clock[0])
        _fail("openai")
        _fail("gemini")
        clock[0] += llm_health.REMIND_AFTER_S - 1
        _fail("openai")
        clock[0] += 2
        _fail("gemini")
        assert [s for s, _ in sent] == ["Chat LLMs unavailable: answering from the keyword fallback",
                                        "Chat LLMs still unavailable"]
        assert "Failed calls so far: 3." in sent[1][1]

    def test_alert_times_are_campus_time(self):
        assert llm_health._stamp(0) == "01 Jan 1970 05:30:00"

    def test_both_provider_calls_are_tracked(self):
        assert gemini.call_gemini_api.__wrapped__ and openai_service.call_openai_api.__wrapped__

    def test_tracked_records_exceptions_and_returns(self, sent):
        @provider_health.tracked("openai")
        def call(outcome):
            if isinstance(outcome, Exception):
                raise outcome
            return outcome
        with pytest.raises(requests.HTTPError):
            call(requests.HTTPError("429 Client Error"))
        assert not openai_service.is_openai_available()
        assert call("answer") == "answer" and openai_service.is_openai_available()


# ── Chat endpoint ─────────────────────────────────────────────────────────────
@pytest.fixture
def providers(monkeypatch, sent):
    limiter.reset()
    monkeypatch.setenv("LLM_PROVIDER_ORDER", "openai,gemini")
    monkeypatch.setattr("api.auth.id_token.verify_oauth2_token", lambda *a, **k: {"email": "student@dau.ac.in"})
    monkeypatch.setattr(chat, "resolve_role", lambda email: "Student")

    @contextlib.contextmanager
    def db():
        yield MagicMock()
    monkeypatch.setattr(chat, "db_connection", db)

    outcomes = {}

    def fake(name):
        def call(*args):
            outcome = outcomes[name]
            if isinstance(outcome, Exception):
                raise outcome
            return outcome, {}
        return provider_health.tracked(name)(call)
    monkeypatch.setattr(chat, "call_openai_api", fake("openai"))
    monkeypatch.setattr(chat, "call_gemini_api", fake("gemini"))

    async def run_blocking(fn, *args, timeout=None):
        if fn in (chat.call_openai_api, chat.call_gemini_api):
            name = "openai" if fn is chat.call_openai_api else "gemini"
            if outcomes[name] is asyncio.TimeoutError:
                raise asyncio.TimeoutError
            return fn(*args)
        if fn is chat.process_fallback_message:
            return "fallback answer"
        if fn is chat.resolve_caller:
            return chat.CallerIdentity(email=args[0], role=args[1])
        return ""
    monkeypatch.setattr(chat, "_run_blocking", run_blocking)
    return outcomes


def _ask():
    return client.post("/api/chat", headers={"Authorization": "Bearer some.google.jwt"},
                       json={"message": "Find me holidays in January?", "history": []})


class TestChatEndpoint:

    def test_both_providers_failing_emails_each_reason(self, providers, sent):
        providers["openai"] = requests.HTTPError("429 Client Error: Too Many Requests")
        providers["gemini"] = RuntimeError("quota exhausted")
        assert _ask().json()["response"] == "fallback answer"
        assert sent[0][0].startswith("Chat LLMs unavailable")
        assert "openai: HTTPError: 429 Client Error: Too Many Requests" in sent[0][1]
        assert "gemini: RuntimeError: quota exhausted" in sent[0][1]

    def test_a_timeout_is_reported_by_chat(self, providers, sent):
        providers["openai"] = asyncio.TimeoutError
        providers["gemini"] = RuntimeError("down")
        _ask()
        assert f"openai: timed out after {chat.LLM_TIMEOUT_S}s" in sent[0][1]

    def test_the_second_provider_answering_sends_nothing(self, providers, sent):
        providers["openai"] = requests.HTTPError("429")
        providers["gemini"] = "Three holidays in January."
        assert _ask().json()["response"] == "Three holidays in January."
        assert sent == []

    def test_requests_in_cooldown_send_no_more_mail(self, providers, sent):
        providers["openai"] = requests.HTTPError("429")
        providers["gemini"] = RuntimeError("down")
        _ask()
        _ask()   # both providers in cooldown: straight to the fallback
        assert len(sent) == 1

    def test_recovery_is_emailed(self, providers, sent, monkeypatch):
        providers["openai"] = requests.HTTPError("429")
        providers["gemini"] = RuntimeError("down")
        _ask()
        monkeypatch.setattr(provider_health, "COOLDOWN_S", 0.0)
        providers["openai"] = "Three holidays in January."
        assert _ask().json()["response"] == "Three holidays in January."
        assert [s for s, _ in sent] == ["Chat LLMs unavailable: answering from the keyword fallback",
                                        "Chat LLMs recovered"]
