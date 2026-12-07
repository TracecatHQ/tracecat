"""Run limits shown to agents: budget lines, directives, and context lines."""

import uuid
from decimal import Decimal

import pytest

from tracecat.agent.catalog.pricing import catalog_model_profile
from tracecat.agent.catalog.schemas import AgentCatalogTokenRates
from tracecat.agent.catalog.types import CatalogCallPricing, CatalogModelProfile
from tracecat.agent.common.exceptions import AgentModelUnpricedError
from tracecat.agent.common.run_limits import ContextMeter, context_status
from tracecat.agent.usage.budget import BudgetedAgent, RunBudget, build_run_budget
from tracecat.agent.usage.types import LLMUsage, ModelPrice, TokenRates


def flat_rates(rate: float) -> TokenRates:
    """Rates that charge ``rate`` for every token kind."""
    return TokenRates(
        input_cost_per_token=rate,
        output_cost_per_token=rate,
        cache_read_input_token_cost=rate,
        cache_creation_input_token_cost=rate,
    )


# $1 per million tokens of each kind keeps the arithmetic readable.
ROOT_PRICE = ModelPrice("anthropic", flat_rates(1e-6))


def _usage(tokens: int) -> LLMUsage:
    return LLMUsage(input_tokens=tokens)


def _budget() -> RunBudget:
    return RunBudget(Decimal(1), root_price=ROOT_PRICE, prices_by_model={})


def test_budget_prices_each_model_as_session_totals_do() -> None:
    budget = RunBudget(
        Decimal(1),
        root_price=ROOT_PRICE,
        prices_by_model={
            "subagent-model": ModelPrice("openai", flat_rates(2e-6)),
            # OpenRouter reports its bill; an unpriced row still counts it.
            "openrouter-model": ModelPrice("openrouter", None),
            "free-model": ModelPrice("openai", flat_rates(0)),
        },
    )
    budget.record("subagent-model", _usage(100_000))
    budget.record(
        "openrouter-model",
        LLMUsage(input_tokens=100_000, reported_cost_usd=Decimal("0.05")),
    )
    # Free calls stay free, reported or priced.
    budget.record("free-model", _usage(500_000))
    budget.record(
        "openrouter-model",
        LLMUsage(input_tokens=400_000, reported_cost_usd=Decimal(0)),
    )
    # Unlisted models, such as side calls, are priced as the root.
    budget.record("side-call-model", _usage(50_000))
    budget.record(None, _usage(50_000))

    assert budget.spent_usd == Decimal("0.35")
    assert budget.status() == "Budget: $0.350 of $1.00 used; $0.650 remaining."


def test_half_then_wrap_each_fire_once() -> None:
    budget = _budget()
    for _ in range(5):
        budget.record("root", _usage(100_000))

    assert "Half the budget is spent" in (budget.take_directive() or "")
    assert budget.take_directive() is None

    # $0.20 per call with $0.30 left: fewer than two calls still fit.
    budget.record("root", _usage(200_000))
    assert "write your final answer now" in (budget.take_directive() or "")
    assert budget.take_directive() is None


def test_wrap_supersedes_half_when_one_call_passes_both() -> None:
    budget = _budget()
    budget.record("root", _usage(950_000))

    assert "final answer" in (budget.take_directive() or "")
    assert budget.take_directive() is None


def test_budget_line_rounds_before_choosing_precision() -> None:
    budget = _budget()
    budget.record(None, _usage(999_600))

    assert budget.status() == "Budget: $1.00 of $1.00 used; $0.000 remaining."


def test_context_meter_keeps_last_real_reading() -> None:
    meter = ContextMeter(1000)
    assert meter.status() is None

    # Gateway adapters open with zero usage and report it in message_delta.
    meter.observe({"type": "message_start", "message": {"usage": {"input_tokens": 0}}})
    meter.observe(
        {"type": "message_delta", "usage": {"input_tokens": 300, "output_tokens": 100}}
    )
    meter.observe({"type": "message_start", "message": {"usage": {"input_tokens": 0}}})

    assert meter.status() == "Context: 400 of 1,000 tokens used; 600 remaining."
    assert context_status(1200, 1000).endswith("; 0 remaining.")


def _call_pricing(
    *,
    metadata: dict[str, object],
    list_rates: AgentCatalogTokenRates | None = None,
    customer_rates: AgentCatalogTokenRates | None = None,
) -> CatalogCallPricing:
    return CatalogCallPricing(
        catalog_id=uuid.uuid4(),
        catalog_organization_id=None,
        model_provider="custom-model-provider",
        model_metadata=metadata,
        list_rates=list_rates,
        customer_rates=customer_rates,
    )


def test_catalog_model_profile_prefers_customer_rates() -> None:
    profile = catalog_model_profile(
        _call_pricing(
            metadata={"max_input_tokens": 200_000},
            list_rates=AgentCatalogTokenRates(
                input_cost_per_token=3e-6, output_cost_per_token=15e-6
            ),
            customer_rates=AgentCatalogTokenRates(
                input_cost_per_token=1e-6, output_cost_per_token=2e-6
            ),
        )
    )

    assert profile.context_window_tokens == 200_000
    assert profile.price.rates is not None
    assert profile.price.rates.input_cost_per_token == 1e-6


def test_catalog_model_profile_without_rates_is_unpriced() -> None:
    profile = catalog_model_profile(_call_pricing(metadata={"max_input_tokens": True}))

    assert profile == CatalogModelProfile(
        context_window_tokens=None,
        price=ModelPrice("custom-model-provider", None),
    )
    assert not profile.price.is_priced


def test_build_run_budget_prices_each_agent_and_fails_closed() -> None:
    root_id, child_id = uuid.uuid4(), uuid.uuid4()
    profiles = {
        root_id: CatalogModelProfile(context_window_tokens=None, price=ROOT_PRICE),
        child_id: CatalogModelProfile(
            context_window_tokens=None, price=ModelPrice("openai", flat_rates(2e-6))
        ),
    }
    agents = {
        "root": BudgetedAgent("root-model", root_id),
        "child": BudgetedAgent("child (child-model)", child_id),
    }

    budget = build_run_budget(
        Decimal(1), root_model="root", agents=agents, profiles=profiles
    )
    budget.record("child", _usage(100_000))
    assert budget.spent_usd == Decimal("0.2")

    with pytest.raises(AgentModelUnpricedError, match="other, missing"):
        build_run_budget(
            Decimal(1),
            root_model="root",
            agents=agents
            | {
                "other": BudgetedAgent("other", uuid.uuid4()),
                "missing": BudgetedAgent("missing", None),
            },
            profiles=profiles,
        )
