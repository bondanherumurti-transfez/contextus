import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from openai import NotFoundError

from app.models import Chunk, CompanyProfile, Message, Session
from app.services import llm


def _make_not_found_error(model_id: str) -> NotFoundError:
    req = httpx.Request("POST", "https://openrouter.ai/api/v1/chat/completions")
    resp = httpx.Response(404, request=req)
    return NotFoundError(
        f"{model_id} is no longer available on OpenRouter",
        response=resp,
        body={"error": {"message": f"{model_id} not found", "code": 404}},
    )


def _make_completion_response(content: str, model: str | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        model=model,
        choices=[SimpleNamespace(message=SimpleNamespace(content=content))],
    )


def _make_session() -> Session:
    return Session(
        session_id="sess-fallback-test",
        kb_id="finfloo",
        messages=[
            Message(role="user", text="Do you handle SPT reporting?", timestamp=1000),
            Message(role="assistant", text="Yes, we help SMBs with SPT filing.", timestamp=1001),
        ],
        created_at=1000,
    )


def _make_profile() -> CompanyProfile:
    return CompanyProfile(
        name="Finfloo",
        industry="Accounting",
        services=["Bookkeeping", "Tax filing"],
        out_of_scope=["Loans"],
        summary="Bookkeeping and tax consulting for SMBs.",
        gaps=[],
    )


# ---------------------------------------------------------------------------
# Default constants & fallback chain construction
# ---------------------------------------------------------------------------


def test_default_models_updated_off_retired_slugs():
    assert llm.DEFAULT_MODEL_PROFILE == "anthropic/claude-haiku-5.5"
    assert llm.DEFAULT_MODEL_CHAT == "anthropic/claude-sonnet-5.5"
    assert llm.DEFAULT_MODEL_BRIEF == "anthropic/claude-sonnet-5.5"
    assert llm.LAST_RESORT_MODEL == "openrouter/auto"


def test_build_model_chain_ordering_dedup_and_auto_suffix():
    chain = llm.build_model_chain(
        "anthropic/claude-sonnet-5.5",
        ["openai/gpt-4.1-mini", "openai/gpt-4.1-mini", "anthropic/claude-sonnet-5.5"],
    )
    assert chain == [
        "anthropic/claude-sonnet-5.5",
        "openai/gpt-4.1-mini",
        "openrouter/auto",
    ]


def test_build_model_chain_primary_is_openrouter_auto():
    chain = llm.build_model_chain("openrouter/auto", ["openrouter/auto"])
    assert chain == ["openrouter/auto"]


def test_parse_fallbacks_reads_env_and_strips_whitespace(monkeypatch):
    monkeypatch.setenv("MODEL_BRIEF_FALLBACKS", " openai/gpt-4.1-mini , google/gemini-3-flash-preview , ")
    assert llm._parse_fallbacks("MODEL_BRIEF_FALLBACKS", llm.DEFAULT_BRIEF_FALLBACKS) == [
        "openai/gpt-4.1-mini",
        "google/gemini-3-flash-preview",
    ]


def test_parse_fallbacks_uses_default_when_unset_or_blank(monkeypatch):
    monkeypatch.delenv("MODEL_BRIEF_FALLBACKS", raising=False)
    assert llm._parse_fallbacks("MODEL_BRIEF_FALLBACKS", llm.DEFAULT_BRIEF_FALLBACKS) == llm.DEFAULT_BRIEF_FALLBACKS

    monkeypatch.setenv("MODEL_BRIEF_FALLBACKS", "  ,  ")
    assert llm._parse_fallbacks("MODEL_BRIEF_FALLBACKS", llm.DEFAULT_BRIEF_FALLBACKS) == llm.DEFAULT_BRIEF_FALLBACKS


# ---------------------------------------------------------------------------
# _create_chat_completion failover behavior
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_chat_completion_caps_extra_body_models_at_3():
    mock_client = MagicMock()
    mock_client.chat.completions.create = AsyncMock(
        return_value=_make_completion_response("ok", model="m1")
    )

    with patch("app.services.llm._get_client", return_value=mock_client):
        resp, actual, used_fallback = await llm._create_chat_completion(
            "m1", ["m2", "m3", "m4"], messages=[{"role": "user", "content": "hi"}]
        )

    assert resp.choices[0].message.content == "ok"
    assert actual == "m1"
    assert used_fallback is False
    call_kwargs = mock_client.chat.completions.create.call_args.kwargs
    assert call_kwargs["model"] == "m1"
    assert call_kwargs["extra_body"]["models"] == ["m1", "m2", "m3"]
    assert len(call_kwargs["extra_body"]["models"]) <= 3


@pytest.mark.asyncio
async def test_create_chat_completion_falls_back_on_404(caplog):
    mock_client = MagicMock()
    mock_client.chat.completions.create = AsyncMock(
        side_effect=[
            _make_not_found_error("retired/model"),
            _make_completion_response("recovered", model="openai/gpt-4.1-mini"),
        ]
    )

    with caplog.at_level(logging.WARNING), patch("app.services.llm._get_client", return_value=mock_client):
        resp, actual, used_fallback = await llm._create_chat_completion(
            "retired/model",
            ["openai/gpt-4.1-mini", "openrouter/auto"],
            messages=[{"role": "user", "content": "hi"}],
        )

    assert resp.choices[0].message.content == "recovered"
    assert actual == "openai/gpt-4.1-mini"
    assert used_fallback is True
    assert mock_client.chat.completions.create.call_count == 2
    assert any("returned 404" in rec.message for rec in caplog.records)


@pytest.mark.asyncio
async def test_create_chat_completion_reraises_when_all_models_404():
    mock_client = MagicMock()
    mock_client.chat.completions.create = AsyncMock(
        side_effect=[
            _make_not_found_error("m1"),
            _make_not_found_error("m2"),
            _make_not_found_error("openrouter/auto"),
        ]
    )

    with patch("app.services.llm._get_client", return_value=mock_client):
        with pytest.raises(NotFoundError):
            await llm._create_chat_completion(
                "m1", ["m2"], messages=[{"role": "user", "content": "hi"}]
            )

    assert mock_client.chat.completions.create.call_count == 3


@pytest.mark.asyncio
async def test_create_chat_completion_propagates_non_404_immediately():
    mock_client = MagicMock()
    mock_client.chat.completions.create = AsyncMock(
        side_effect=RuntimeError("network timeout")
    )

    with patch("app.services.llm._get_client", return_value=mock_client):
        with pytest.raises(RuntimeError, match="network timeout"):
            await llm._create_chat_completion(
                "m1", ["m2"], messages=[{"role": "user", "content": "hi"}]
            )

    assert mock_client.chat.completions.create.call_count == 1


@pytest.mark.asyncio
async def test_create_chat_completion_detects_openrouter_routing_fallback():
    mock_client = MagicMock()
    mock_client.chat.completions.create = AsyncMock(
        return_value=_make_completion_response("routed", model="openai/gpt-4.1-mini")
    )

    with patch("app.services.llm._get_client", return_value=mock_client):
        _, actual, used_fallback = await llm._create_chat_completion(
            "anthropic/claude-sonnet-5.5",
            ["openai/gpt-4.1-mini", "openrouter/auto"],
            messages=[{"role": "user", "content": "hi"}],
        )

    assert actual == "openai/gpt-4.1-mini"
    assert used_fallback is True


# ---------------------------------------------------------------------------
# generate_lead_brief + stream_chat_response fallback & coercion
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_generate_lead_brief_falls_back_and_coerces_fields(monkeypatch):
    monkeypatch.delenv("MODEL_BRIEF_FALLBACKS", raising=False)
    payload = {
        "who": "Adi, SME owner",
        "need": "Tax filing",
        "scope_match": True,
        "qualification": "qualified",
        "qualification_reason": "Asked about corporate tax.",
        "signals": None,
        "open_questions": ["Monthly fee?", "Onboarding timeline?"],
        "suggested_approach": None,
        "red_flags": [],
        "contact": {"email": "adi@example.com", "phone": None, "whatsapp": None},
    }
    mock_client = MagicMock()
    mock_client.chat.completions.create = AsyncMock(
        side_effect=[
            _make_not_found_error("retired/brief-model"),
            _make_completion_response(json.dumps(payload), model="openai/gpt-4.1-mini"),
        ]
    )

    with (
        patch.object(llm, "MODEL_BRIEF", "retired/brief-model"),
        patch("app.services.llm._get_client", return_value=mock_client),
    ):
        brief = await llm.generate_lead_brief(_make_session())

    assert brief.metadata["model"] == "openai/gpt-4.1-mini"
    assert brief.metadata["fallback_used"] is True
    assert brief.open_questions == "Monthly fee?; Onboarding timeline?"
    assert brief.signals == ""
    assert brief.suggested_approach == ""


@pytest.mark.asyncio
async def test_stream_chat_response_falls_back_on_404(monkeypatch):
    monkeypatch.delenv("MODEL_CHAT_FALLBACKS", raising=False)

    async def _fake_stream():
        yield SimpleNamespace(
            model="openai/gpt-4.1-mini",
            choices=[SimpleNamespace(delta=SimpleNamespace(content="Hello "))],
        )
        yield SimpleNamespace(
            model="openai/gpt-4.1-mini",
            choices=[SimpleNamespace(delta=SimpleNamespace(content="world"))],
        )
        yield SimpleNamespace(model="openai/gpt-4.1-mini", choices=[])

    mock_client = MagicMock()
    mock_client.chat.completions.create = AsyncMock(
        side_effect=[
            _make_not_found_error("retired/chat-model"),
            _fake_stream(),
        ]
    )

    tokens = []
    with (
        patch.object(llm, "MODEL_CHAT", "retired/chat-model"),
        patch("app.services.llm._get_client", return_value=mock_client),
    ):
        async for token in llm.stream_chat_response(
            messages=[],
            company_profile=_make_profile(),
            chunks=[Chunk(id="c1", source="https://finfloo.com", text="Tax filing services", word_count=3)],
            user_message="Do you file taxes?",
            kb_id="finfloo",
        ):
            tokens.append(token)

    assert "".join(tokens) == "Hello world"
    assert mock_client.chat.completions.create.call_count == 2


# ---------------------------------------------------------------------------
# check_configured_models startup verification
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_check_configured_models_skips_without_api_key(monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    with patch("app.services.llm.httpx.AsyncClient") as mock_http:
        result = await llm.check_configured_models()

    assert result["skipped"] is True
    assert result["missing"] == []
    assert result["expiring"] == []
    mock_http.assert_not_called()


def _mock_httpx_catalog(catalog_data: list[dict]):
    mock_resp = MagicMock()
    mock_resp.raise_for_status = MagicMock()
    mock_resp.json.return_value = {"data": catalog_data}

    mock_http_instance = MagicMock()
    mock_http_instance.get = AsyncMock(return_value=mock_resp)
    mock_http_cm = MagicMock()
    mock_http_cm.__aenter__ = AsyncMock(return_value=mock_http_instance)
    mock_http_cm.__aexit__ = AsyncMock(return_value=False)
    return mock_http_cm


@pytest.mark.asyncio
async def test_check_configured_models_detects_missing_and_expiring(monkeypatch, caplog):
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test")
    monkeypatch.delenv("MODEL_PROFILE_FALLBACKS", raising=False)
    monkeypatch.delenv("MODEL_CHAT_FALLBACKS", raising=False)
    monkeypatch.delenv("MODEL_BRIEF_FALLBACKS", raising=False)

    catalog = [
        {"id": "anthropic/claude-haiku-5.5", "expiration_date": None},
        {"id": "anthropic/claude-sonnet-4.5", "expiration_date": "2027-01-15"},
        {"id": "openai/gpt-4.1-mini", "expiration_date": None},
        {"id": "openrouter/auto", "expiration_date": None},
    ]

    with (
        caplog.at_level(logging.WARNING),
        patch.object(llm, "MODEL_PROFILE", "anthropic/claude-haiku-5.5"),
        patch.object(llm, "MODEL_CHAT", "anthropic/claude-sonnet-4.5"),
        patch.object(llm, "MODEL_BRIEF", "anthropic/claude-sonnet-4"),
        patch("app.services.llm.httpx.AsyncClient", return_value=_mock_httpx_catalog(catalog)),
    ):
        result = await llm.check_configured_models()

    assert result["skipped"] is False
    assert [m["model"] for m in result["missing"]] == ["anthropic/claude-sonnet-4"]
    assert result["expiring"] == [
        {
            "model": "anthropic/claude-sonnet-4.5",
            "expiration_date": "2027-01-15",
            "roles": ["chat"],
        }
    ]
    assert any("NOT in active catalog" in rec.message for rec in caplog.records)
    assert any("expiration_date=2027-01-15" in rec.message for rec in caplog.records)


@pytest.mark.asyncio
async def test_check_configured_models_clean_pass(monkeypatch, caplog):
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test")
    monkeypatch.delenv("MODEL_PROFILE_FALLBACKS", raising=False)
    monkeypatch.delenv("MODEL_CHAT_FALLBACKS", raising=False)
    monkeypatch.delenv("MODEL_BRIEF_FALLBACKS", raising=False)

    catalog = [
        {"id": "anthropic/claude-haiku-5.5", "expiration_date": None},
        {"id": "anthropic/claude-sonnet-5.5", "expiration_date": None},
        {"id": "openai/gpt-4.1-mini", "expiration_date": None},
        {"id": "openrouter/auto", "expiration_date": None},
    ]

    with (
        caplog.at_level(logging.INFO),
        patch.object(llm, "MODEL_PROFILE", "anthropic/claude-haiku-5.5"),
        patch.object(llm, "MODEL_CHAT", "anthropic/claude-sonnet-5.5"),
        patch.object(llm, "MODEL_BRIEF", "anthropic/claude-sonnet-5.5"),
        patch("app.services.llm.httpx.AsyncClient", return_value=_mock_httpx_catalog(catalog)),
    ):
        result = await llm.check_configured_models()

    assert result["skipped"] is False
    assert result["missing"] == []
    assert result["expiring"] == []
    assert any("Startup check OK" in rec.message for rec in caplog.records)


@pytest.mark.asyncio
async def test_check_configured_models_swallows_http_errors(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test")
    mock_http_instance = MagicMock()
    mock_http_instance.get = AsyncMock(side_effect=httpx.ConnectError("unreachable"))
    mock_http_cm = MagicMock()
    mock_http_cm.__aenter__ = AsyncMock(return_value=mock_http_instance)
    mock_http_cm.__aexit__ = AsyncMock(return_value=False)

    with patch("app.services.llm.httpx.AsyncClient", return_value=mock_http_cm):
        result = await llm.check_configured_models()

    assert result["skipped"] is False
    assert "unreachable" in result["error"]
    assert result["missing"] == []
    assert result["expiring"] == []
