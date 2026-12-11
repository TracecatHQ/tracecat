"""A synthetic models.dev tree for the platform catalog generator tests."""

from datetime import date
from pathlib import Path
from typing import Any

import pytest

# A lab file and a provider file that inherits it through base_model.
LAB_OMEGA = """
schema = 2
name = "Omega 1"
release_date = "2025-08-07"

[modalities]
input = ["text", "image/png", "application/pdf"]
output = ["text"]

[capabilities]
tools = { supported = true }
reasoning = { supported = true }

[limit]
context = 400_000
input = 272_000
output = 128_000
"""

# Effort model with a long-context tier; region and batch prices are ignored.
PROVIDER_OMEGA = """
schema = 2
base_model = "openai/omega-1"
base_model_omit = ["limit.input"]

[capabilities]
tools = { supported = true, choice = ["auto", "none"] }
reasoning = { supported = true, default = { type = "effort", value = "none" }, effort = ["none", "low", "high"] }
structured_output = true

[limit]
output = 64_000

[cost.text.input]
price = 2.5
cache = { read = 0.25, write = { "5m" = 3.125, "1h" = 5 } }

[[cost.text.input.overrides]]
when = { context = { gt = 200_000 } }
price = 5
cache = { read = 0.5 }

[[cost.text.input.overrides]]
when = { region = { equals = "eu" } }
price = 9

[cost.text.output]
price = 15

[[cost.text.output.overrides]]
when = { context = { gt = 200_000 } }
price = 22.5

[[cost.multipliers]]
when = { batch = { equals = true } }
factor = { text = 0.5 }
"""

TOGGLE_ONLY = """
schema = 2
[modalities]
input = ["text"]
output = ["text"]

[capabilities]
tools = { supported = true }
reasoning = { supported = true, toggle = true, default = { type = "toggle", value = false } }

[limit]
context = 131_072
output = 8_192

[cost.text.input]
price = 0.1

[cost.text.output]
price = 0.4
"""

BUDGET_ONLY = """
schema = 2
[modalities]
input = ["text", "image/jpeg"]
output = ["text"]

[capabilities]
tools = { supported = true, choice = ["auto"] }
reasoning = { supported = true, budget = { min = 128, max = 32_768 } }

[limit]
context = 1_048_576
output = 16_384

[cost.text.input]
price = 1.25

[cost.text.output]
price = 10
"""

NO_REASONING = """
schema = 2
[modalities]
input = ["text"]
output = ["text"]

[capabilities]
tools = { supported = true }
reasoning = { supported = false }

[limit]
context = 200_000
output = 64_000

[cost.text.input]
price = 3

[cost.text.output]
price = 15
"""

EMBEDDING = """
schema = 2
type = "embedding"
[modalities]
input = ["text"]
output = ["embedding"]

[capabilities]
tools = { supported = false }
reasoning = { supported = false }

[limit]
context = 8_192
output = 0
"""

# NO_REASONING's rates per token.
NO_REASONING_PRICE = {"input_cost_per_token": 3e-06, "output_cost_per_token": 1.5e-05}

UNPRICED = NO_REASONING.split("[cost.text.input]")[0]

SVG_OPEN = (
    '<svg xmlns="http://www.w3.org/2000/svg"'
    ' xmlns:xlink="http://www.w3.org/1999/xlink">'
)
SAFE_LOGO = f'{SVG_OPEN}<defs><path id="mark" d="M0 0h1v1z"/></defs><use xlink:href="#mark"/></svg>'
SCRIPT_LOGO = f"{SVG_OPEN}<script>alert(1)</script></svg>"

AS_OF = date(2026, 12, 9)
OVERRIDES: dict[str, Any] = {
    "models_dev": {"commit": "0" * 40, "as_of": AS_OF.isoformat()},
    "patch": [
        {
            "model_provider": "mistral",
            "model_name": "budget-1",
            "reason": "Docs give a larger output cap",
            "patch": {"limit": {"output": 32_768}},
        }
    ],
    "exclude": [
        {
            "model_provider": "anthropic",
            "model_name": "small-1",
            "reason": "Below the agent context window",
        }
    ],
    "alias": [
        {
            "model_provider": "anthropic",
            "model_name": "plain-1-20260101",
            "source": "plain-1",
            "reason": "Dated snapshot",
        }
    ],
    "lifecycle": [
        {
            "model_provider": "anthropic",
            "model_name": "plain-1-20260101",
            "deprecated_on": "2026-01-02",
            "retires_on": "2026-02-01",
            "replacement": "plain-1",
            "reason": "Snapshot deprecation",
        }
    ],
    "retired": [
        {
            "model_provider": "gemini",
            "model_name": "retired-1",
            "retires_on": "2026-01-01",
            "replacement": "toggle-1",
            "reason": "Provider retired it",
        }
    ],
}


def replaced(text: str, old: str, new: str) -> str:
    """``text`` with ``old`` replaced, failing when ``old`` is missing."""
    assert old in text, f"{old!r} is not in the text"
    return text.replace(old, new)


def write_models_dev(root: Path) -> Path:
    """Write the synthetic models.dev tree under ``root`` and return ``root``."""
    files = {
        "models/openai/omega-1.toml": LAB_OMEGA,
        "models/otherlab/guest-1.toml": NO_REASONING,
        "providers/openai/models/omega-1.toml": PROVIDER_OMEGA,
        "providers/openai/models/embed-1.toml": EMBEDDING,
        "providers/google/models/toggle-1.toml": TOGGLE_ONLY,
        "providers/google/models/retired-1.toml": TOGGLE_ONLY,
        "providers/mistral/models/budget-1.toml": BUDGET_ONLY,
        "providers/mistral/models/guest-1.toml": 'schema = 2\nbase_model = "otherlab/guest-1"\n',
        "providers/anthropic/models/plain-1.toml": NO_REASONING,
        "providers/anthropic/models/small-1.toml": replaced(
            NO_REASONING, "200_000", "32_000"
        ),
        # Another provider: matching-only, under its models.dev IDs.
        "providers/acme-router/models/openai/omega-1.toml": PROVIDER_OMEGA,
        "providers/acme-router/models/embed-1.toml": EMBEDDING,
        "providers/acme-router/models/small-1.toml": replaced(
            NO_REASONING, "200_000", "32_000"
        ),
        "providers/acme-router/logo.svg": SAFE_LOGO,
    }
    provider_names = {
        "openai": "OpenAI",
        "google": "Google",
        "mistral": "Mistral",
        "anthropic": "Anthropic",
        "acme-router": "Acme Router",
    }
    for directory, name in provider_names.items():
        files[f"providers/{directory}/provider.toml"] = f'name = "{name}"\n'
    files["providers/acme-router/provider.toml"] += 'api = "https://acme.example/v1"\n'
    for relative_path, content in files.items():
        path = root / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    return root


@pytest.fixture
def models_dev(tmp_path: Path) -> Path:
    return write_models_dev(tmp_path)
