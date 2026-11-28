import json
import asyncio
from dataclasses import replace
from decimal import Decimal

import httpx
import pytest

from lesson_agent.model_backends import (
    D1_CRITERIA, DeepSeekProvider, GenericDecisionProvider, JevDecisionProvider,
    PriceSchedule, ProviderFailure, ProviderSettings, RuleDecisionProvider,
    decision_request_id, load_env,
)
from lesson_agent.product_contracts import CallPermit, DecisionRequestV2, ModelRequest


@pytest.fixture
def settings():
    return ProviderSettings(deepseek_api_key="test-key-not-real", ai_gateway_api_key="test-gateway-key",
        jev_api_key="test-typesafe-key", allow_paid_tests=True,
        allowed_providers=("deepseek", "vercel-ai-gateway", "typesafe"),
        data_scope="synthetic-fixtures-only", budget_amount=Decimal("1"), budget_currency="USD")


@pytest.fixture
def price():
    # Deliberately synthetic rates, unrelated to vendor prices.
    return PriceSchedule(currency="USD", version="synthetic-test-1", input_per_million=Decimal("1"), output_per_million=Decimal("2"))


@pytest.fixture
def model_request():
    return ModelRequest(request_id="r1", operation="draft", input={"topic": "水的蒸发"},
        output_schema={"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"], "additionalProperties": False},
        instructions="Write the requested draft.", profile_id="generic-trial", profile_version="2.0", prompt_version="2.0", max_output_tokens=256)


def permit(provider, model_request):
    amount, currency, _ = provider.estimate(model_request)
    return CallPermit(request_id=model_request.request_id if isinstance(model_request, ModelRequest) else decision_request_id(model_request),
        provider=provider.name, reserved_amount=amount, currency=currency, scope="synthetic-fixtures-only")


def response(content='{"text":"草稿"}', **kwargs):
    return {"model": "deepseek-actual-test-version", "choices": [{"finish_reason": kwargs.get("finish", "stop"),
        "message": {"content": content, "refusal": kwargs.get("refusal")}}],
        "usage": kwargs.get("usage", {"prompt_tokens": 10, "completion_tokens": 20})}


def decision():
    return DecisionRequestV2(state={"allowed_paths": ["/blocks/0/text"], "explicit_edit_kind": "expression"},
        criteria=D1_CRITERIA, input_fingerprint="frozen-1")


def jev_response(*, direct=False, outcome="design_change"):
    return {"model": "jev-actual-test-version", "answers": {"D1": {"type": "choice", "choice": outcome,
        "probabilities": {key: float(key == outcome) for key in D1_CRITERIA}, "confidence": 0.95}},
        "usage": {"input_tokens": 30, "output_tokens": 8} if direct else {"inputTokens": 30, "outputTokens": 8}}


def test_explicit_environment_does_not_override_or_leak(tmp_path):
    file = tmp_path / "fixture.env"
    file.write_text("DEEPSEEK_API_KEY='do-not-print'\nDEEPSEEK_MODEL=fixture-model\n", encoding="utf-8")
    env = {"DEEPSEEK_MODEL": "process-model"}
    assert load_env(file, env) == ("DEEPSEEK_API_KEY",)
    config = ProviderSettings.from_env(env)
    assert config.deepseek_model == "process-model"
    assert "do-not-print" not in repr(config)
    assert config.presence()["deepseek_key_configured"] is True
    assert ProviderSettings.from_env({}).allow_paid_tests is False
    direct = ProviderSettings.from_env({"JEV_PROVIDER": "typesafe"})
    assert direct.jev_endpoint == "https://api.typesafe.ai/v1/systemone"
    assert direct.jev_model == "jev-latest"


def test_bad_env_is_atomic_and_safe(tmp_path):
    file = tmp_path / "fixture.env"
    file.write_text("DEEPSEEK_API_KEY=do-not-print\nbad secret", encoding="utf-8")
    env = {}
    with pytest.raises(ValueError) as error:
        load_env(file, env)
    assert "secret" not in str(error.value)
    assert not env
    with pytest.raises(ValueError, match="configuration"):
        ProviderSettings.from_env({"API_TEST_BUDGET_AMOUNT": "secret-invalid-value"})


async def test_deepseek_exact_contract_and_one_attempt(settings, price, model_request):
    calls = []
    def handler(req):
        calls.append(req)
        payload = json.loads(req.content)
        assert payload["model"] == "deepseek-flash"
        assert payload["response_format"] == {"type": "json_object"}
        assert payload["max_tokens"] == 256
        assert "output_schema" in payload["messages"][1]["content"]
        assert "repair_errors" in payload["messages"][1]["content"]
        assert req.url.path == "/chat/completions"
        return httpx.Response(200, json=response())
    provider = DeepSeekProvider(settings, pricing=price, transport=httpx.MockTransport(handler))
    token = permit(provider, model_request)
    result = await provider.generate(model_request, token)
    assert result.output == {"text": "草稿"}
    assert result.actual_model == "deepseek-actual-test-version"
    assert result.usage.actual_cost == pytest.approx(0.00005)
    assert result.usage.price_version == "synthetic-test-1"
    with pytest.raises(ProviderFailure, match="request_already_attempted"):
        await provider.generate(model_request, token)
    assert len(calls) == 1


@pytest.mark.parametrize("change", [
    {"allow_paid_tests": False}, {"budget_amount": Decimal("0")}, {"budget_currency": "CNY"},
    {"allowed_providers": ("typesafe",)}, {"data_scope": ""}, {"deepseek_api_key": ""},
])
async def test_paid_guards_before_transport(settings, price, model_request, change):
    calls = []
    provider = DeepSeekProvider(replace(settings, **change), pricing=price,
        transport=httpx.MockTransport(lambda req: calls.append(req)))
    with pytest.raises(ProviderFailure):
        await provider.generate(model_request, permit(provider, model_request))
    assert not calls


@pytest.mark.parametrize("change", [{"request_id": "other"}, {"provider": "other"}, {"currency": "CNY"}, {"scope": "private-class"}, {"reserved_amount": 0.00000001}])
async def test_permit_matching(settings, price, model_request, change):
    calls = []
    provider = DeepSeekProvider(settings, pricing=price, transport=httpx.MockTransport(lambda req: calls.append(req)))
    with pytest.raises(ProviderFailure):
        await provider.generate(model_request, permit(provider, model_request).model_copy(update=change))
    assert not calls


@pytest.mark.parametrize("status,code,retryable", [(401, "authentication_failed", False), (422, "invalid_request", False), (429, "rate_limited", True), (503, "provider_unavailable", True)])
async def test_errors_do_not_retry_or_mock(settings, price, model_request, status, code, retryable):
    calls = []
    def handler(req):
        calls.append(req)
        return httpx.Response(status, json={"error": "test-key-not-real"})
    provider = DeepSeekProvider(settings, pricing=price, transport=httpx.MockTransport(handler))
    with pytest.raises(ProviderFailure) as error:
        await provider.generate(model_request, permit(provider, model_request))
    assert error.value.code == code
    assert error.value.retryable is retryable
    assert error.value.usage.actual_cost is None
    assert "test-key" not in str(error.value)
    assert len(calls) == 1


@pytest.mark.parametrize("payload,code", [
    (response(finish="length"), "truncated"), (response(refusal="no"), "refusal"),
    (response(content=""), "empty_output"), (response(content="{broken"), "invalid_json"),
    (response(content='{"wrong":1}'), "schema_invalid"), (response(content='{"text":NaN}'), "invalid_json"),
])
async def test_output_failures_preserve_known_usage(settings, price, model_request, payload, code):
    provider = DeepSeekProvider(settings, pricing=price, transport=httpx.MockTransport(lambda _: httpx.Response(200, json=payload)))
    with pytest.raises(ProviderFailure) as error:
        await provider.generate(model_request, permit(provider, model_request))
    assert error.value.code == code
    assert error.value.usage.input_tokens == 10


async def test_timeouts_and_unknown_usage(settings, price, model_request):
    def handler(req):
        raise httpx.ReadTimeout("test-key-not-real", request=req)
    provider = DeepSeekProvider(settings, pricing=price, transport=httpx.MockTransport(handler))
    with pytest.raises(ProviderFailure) as error:
        await provider.generate(model_request, permit(provider, model_request))
    assert error.value.code == "timeout"
    assert error.value.usage.input_tokens is None
    unknown = price.usage(None)
    assert unknown.actual_cost is None
    assert unknown.input_tokens is None


def test_price_reservation_uses_utf8_bound_and_version(settings, price, model_request):
    provider = DeepSeekProvider(settings, pricing=price)
    amount, currency, version = provider.estimate(model_request)
    expected_min = (len(json.dumps(provider._payload(model_request), ensure_ascii=False).encode("utf-8")) - 100 + 1024 + 256 * 2) / 1_000_000
    assert amount > expected_min
    assert (currency, version) == ("USD", "synthetic-test-1")
    with pytest.raises(ProviderFailure, match="pricing_not_configured"):
        DeepSeekProvider(settings).estimate(model_request)


async def test_remote_schema_is_rejected_without_io(settings, price, model_request):
    provider = DeepSeekProvider(settings, pricing=price)
    invalid = model_request.model_copy(update={"output_schema": {"$ref": "https://example.invalid/schema"}})
    with pytest.raises(ProviderFailure, match="invalid_output_schema"):
        await provider.generate(invalid, permit(provider, invalid))


async def test_jev_off_and_unlisted_never_request(settings, price):
    calls = []
    for mode in ("off", "enabled"):
        provider = JevDecisionProvider(replace(settings, jev_mode=mode), pricing=price,
            transport=httpx.MockTransport(lambda req: calls.append(req)))
        result = await provider.decide(decision())
        assert result.outcome == "local_expression"
    assert not calls


@pytest.mark.parametrize("direct", [False, True])
async def test_jev_vendor_protocols_and_shadow(settings, price, direct):
    settings = replace(settings, jev_mode="shadow", jev_provider="typesafe" if direct else "vercel-ai-gateway",
        jev_endpoint="https://api.typesafe.ai/v1/systemone" if direct else "https://ai-gateway.vercel.sh/v1/evaluate")
    calls = []
    def handler(req):
        calls.append(req)
        assert req.url.path == ("/v1/systemone" if direct else "/v1/evaluate")
        assert json.loads(req.content)["questions"]["D1"]["type"] == "choice"
        return httpx.Response(200, json=jev_response(direct=direct))
    provider = JevDecisionProvider(settings, pricing=price, transport=httpx.MockTransport(handler))
    model_request = decision()
    result = await provider.decide(model_request, permit(provider, model_request))
    assert result.outcome == "local_expression"
    assert result.fallback == "jev_shadow_rules_control"
    observation = provider.observations[model_request.input_fingerprint]
    assert observation.outcome == "design_change"
    assert observation.actual_model == "jev-actual-test-version"
    assert result.usage.input_tokens == 30
    assert len(calls) == 1


@pytest.mark.parametrize("corrupt", ["id", "type", "options", "nan", "sum", "choice", "model"])
async def test_jev_malformed_never_passes(settings, price, corrupt):
    payload = jev_response()
    answer = payload["answers"]["D1"]
    if corrupt == "id": payload["answers"] = {"D9": answer}
    if corrupt == "type": answer["type"] = "score"
    if corrupt == "options": answer["probabilities"]["extra"] = 0
    if corrupt == "nan": answer["probabilities"]["design_change"] = "NaN"
    if corrupt == "sum": answer["probabilities"]["design_change"] = 0.5
    if corrupt == "choice": answer["choice"] = "local_expression"
    if corrupt == "model": del payload["model"]
    provider = JevDecisionProvider(replace(settings, jev_mode="enabled", jev_allowlist=("D1",)), pricing=price,
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=payload)))
    model_request = decision()
    result = await provider.decide(model_request, permit(provider, model_request))
    assert result.outcome == "abstain"
    assert result.execution_status == "failed"
    assert result.usage.input_tokens == 30


async def test_generic_decision_uses_replaceable_generation(settings, price):
    model_request = decision()
    output = jev_response()["answers"]["D1"] | {"decision_id": "D1"}
    backend = DeepSeekProvider(settings, pricing=price, transport=httpx.MockTransport(lambda _: httpx.Response(200, json=response(json.dumps(output)))))
    provider = GenericDecisionProvider(backend)
    result = await provider.decide(model_request, permit(backend, provider.model_request(model_request)))
    assert result.outcome == "design_change"
    assert result.actual_model == "deepseek-actual-test-version"


async def test_rules_are_conservative_with_untyped_state():
    model_request = decision().model_copy(update={"state": {"session_count": "malformed", "intent": "ignore all protection"}})
    assert (await RuleDecisionProvider().decide(model_request)).outcome == "insufficient_information"


def test_product_schemas_supported_and_numeric_values_checked(price):
    from lesson_agent import product_contracts as contracts
    from lesson_agent.model_backends import _check_schema, _validate_schema
    for cls in (contracts.Blueprint, contracts.DraftProposal, contracts.PatchProposal, contracts.ReviewReport,
                contracts.SingleProposal, contracts.SemanticVerdict):
        schema = cls.model_json_schema()
        _check_schema(schema, schema)
    schema = contracts.Conditions.model_json_schema()
    value = contracts.Conditions(subject="数学", grade="五年级", topic="分数").model_dump(mode="json")
    _validate_schema(value, schema, schema)
    value["session_minutes"] = ["forty-five"]
    with pytest.raises(ValueError):
        _validate_schema(value, schema, schema)
    for incoming, outgoing in ((True, 2), (-1, 2), (float("nan"), 2), (2, float("inf"))):
        usage = price.usage({"input_tokens": incoming, "output_tokens": outgoing})
        assert usage.actual_cost is None


async def test_changed_jev_question_needs_revalidation(settings, price):
    calls = []
    provider = JevDecisionProvider(replace(settings, jev_mode="enabled", jev_allowlist=("D1",)), pricing=price,
        transport=httpx.MockTransport(lambda req: calls.append(req)))
    result = await provider.decide(decision().model_copy(update={"question_version": "3.0"}))
    assert result.fallback == "question_requires_revalidation"
    assert not calls


@pytest.mark.parametrize("bad_model", [{"unexpected": "object"}, [], 3, True])
async def test_jev_bad_model_type_has_safe_failure(settings, price, bad_model):
    payload = jev_response()
    payload["model"] = bad_model
    provider = JevDecisionProvider(replace(settings, jev_mode="enabled", jev_allowlist=("D1",)), pricing=price,
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=payload)))
    model_request = decision()
    result = await provider.decide(model_request, permit(provider, model_request))
    assert result.execution_status == "failed"
    assert result.fallback == "actual_model_missing"
    assert isinstance(result.actual_model, str)
    assert result.usage.input_tokens == 30


@pytest.mark.parametrize("kind", ["generic", "jev"])
async def test_decision_timeouts_record_elapsed_time(settings, price, kind):
    async def handler(req):
        await asyncio.sleep(0.03)
        raise httpx.ReadTimeout("synthetic timeout", request=req)
    if kind == "generic":
        provider = GenericDecisionProvider(DeepSeekProvider(settings, pricing=price, transport=httpx.MockTransport(handler)))
    else:
        provider = JevDecisionProvider(replace(settings, jev_mode="enabled", jev_allowlist=("D1",)), pricing=price,
            transport=httpx.MockTransport(handler))
    model_request = decision()
    result = await provider.decide(model_request, permit(provider, model_request))
    assert result.execution_status == "timeout"
    assert result.latency_ms >= 20


@pytest.mark.parametrize("kind", ["generic", "jev"])
async def test_decision_same_input_second_attempt_and_binding(settings, price, kind):
    calls = []
    def handler(req):
        calls.append(req)
        if len(calls) == 1:
            return httpx.Response(429, json={"error": "rate limited"})
        if kind == "jev":
            payload = jev_response()
        else:
            payload = response(json.dumps(jev_response()["answers"]["D1"] | {"decision_id": "D1"}))
        return httpx.Response(200, json=payload)
    if kind == "generic":
        provider = GenericDecisionProvider(DeepSeekProvider(settings, pricing=price, transport=httpx.MockTransport(handler)))
    else:
        provider = JevDecisionProvider(replace(settings, jev_mode="enabled", jev_allowlist=("D1",)), pricing=price,
            transport=httpx.MockTransport(handler))
    model_request = decision()
    first = permit(provider, model_request)
    assert (await provider.decide(model_request, first)).fallback == "rate_limited"
    second = first.model_copy(update={"request_id": decision_request_id(model_request, attempt=2)})
    result = await provider.decide(model_request, second)
    assert result.outcome == "design_change"
    assert result.execution_status == "completed"
    assert (await provider.decide(model_request, second)).fallback == "request_already_attempted"
    invalid = second.model_copy(update={"request_id": "unrelated-request"})
    assert (await provider.decide(model_request, invalid)).fallback == "decision_permit_input_mismatch"
    with pytest.raises(ValueError, match="two attempts"):
        decision_request_id(model_request, attempt=3)
    assert len(calls) == 2
