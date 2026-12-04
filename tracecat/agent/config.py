from tracecat.agent.gateway_providers import (
    OLLAMA_DEFAULT_BASE_URL,
    OPENROUTER_DEFAULT_BASE_URL,
)
from tracecat.agent.provider.types import ProviderKeyCheck
from tracecat.agent.schemas import (
    ModelConfig,
    ProviderCredentialConfig,
    ProviderCredentialField,
)

MODEL_CONFIGS = {
    # Maps the provider model name to the Tracecat model config.
    "gpt-4o-mini": ModelConfig(
        name="gpt-4o-mini",
        provider="openai",
        org_secret_name="agent-openai-credentials",
        secrets={
            "required": ["openai"],
        },
    ),
    "gpt-5-mini": ModelConfig(
        name="gpt-5-mini",
        provider="openai",
        org_secret_name="agent-openai-credentials",
        secrets={
            "required": ["openai"],
        },
    ),
    "gpt-5-nano": ModelConfig(
        name="gpt-5-nano",
        provider="openai",
        org_secret_name="agent-openai-credentials",
        secrets={
            "required": ["openai"],
        },
    ),
    "gpt-5": ModelConfig(
        name="gpt-5",
        provider="openai",
        org_secret_name="agent-openai-credentials",
        secrets={
            "required": ["openai"],
        },
    ),
    "gpt-5.2": ModelConfig(
        name="gpt-5.2",
        provider="openai",
        org_secret_name="agent-openai-credentials",
        secrets={
            "required": ["openai"],
        },
    ),
    "claude-sonnet-4-5-20250929": ModelConfig(
        name="claude-sonnet-4-5-20250929",
        provider="anthropic",
        org_secret_name="agent-anthropic-credentials",
        secrets={
            "required": ["anthropic"],
        },
    ),
    "claude-haiku-4-5-20251001": ModelConfig(
        name="claude-haiku-4-5-20251001",
        provider="anthropic",
        org_secret_name="agent-anthropic-credentials",
        secrets={
            "required": ["anthropic"],
        },
    ),
    "claude-opus-4-5-20251101": ModelConfig(
        name="claude-opus-4-5-20251101",
        provider="anthropic",
        org_secret_name="agent-anthropic-credentials",
        secrets={
            "required": ["anthropic"],
        },
    ),
    "gemini-2.5-flash": ModelConfig(
        name="gemini-2.5-flash",
        provider="gemini",
        org_secret_name="agent-gemini-credentials",
        secrets={
            "required": ["gemini"],
        },
    ),
    "gemini-2.5-pro": ModelConfig(
        name="gemini-2.5-pro",
        provider="gemini",
        org_secret_name="agent-gemini-credentials",
        secrets={
            "required": ["gemini"],
        },
    ),
    "gemini-3-flash-preview": ModelConfig(
        name="gemini-3-flash-preview",
        provider="gemini",
        org_secret_name="agent-gemini-credentials",
        secrets={
            "required": ["gemini"],
        },
    ),
    "gemini-3-pro-preview": ModelConfig(
        name="gemini-3-pro-preview",
        provider="gemini",
        org_secret_name="agent-gemini-credentials",
        secrets={
            "required": ["gemini"],
        },
    ),
    "vertex_ai": ModelConfig(
        name="vertex_ai",  # Placeholder; model name from VERTEX_AI_MODEL will be used at runtime
        provider="vertex_ai",
        org_secret_name="agent-vertex_ai-credentials",
        secrets={
            "required": ["vertex_ai"],
        },
    ),
    "bedrock": ModelConfig(
        name="bedrock",  # Placeholder; actual model ID from AWS_MODEL_ID credential will be used at runtime
        provider="bedrock",
        org_secret_name="agent-bedrock-credentials",
        secrets={
            "required": ["bedrock"],
        },
    ),
    "azure_openai": ModelConfig(
        name="azure_openai",  # Placeholder; deployment name from AZURE_DEPLOYMENT_NAME will be used at runtime
        provider="azure_openai",
        org_secret_name="agent-azure_openai-credentials",
        secrets={
            "required": ["azure_openai"],
        },
    ),
    "azure_ai": ModelConfig(
        name="azure_ai",  # Placeholder; model name from AZURE_AI_MODEL_NAME will be used at runtime
        provider="azure_ai",
        org_secret_name="agent-azure_ai-credentials",
        secrets={
            "required": ["azure_ai"],
        },
    ),
    "custom": ModelConfig(
        name="custom",
        provider="custom-model-provider",
        org_secret_name="agent-custom-model-credentials",
        secrets={
            "required": ["custom-model-provider"],
        },
    ),
}

PROVIDER_CREDENTIAL_CONFIGS = {
    "openai": ProviderCredentialConfig(
        provider="openai",
        label="OpenAI",
        fields=[
            ProviderCredentialField(
                key="OPENAI_API_KEY",
                label="API Key",
                type="password",
                description="Your OpenAI API key. Leave empty to use workload identity federation.",
                required=False,
            ),
            ProviderCredentialField(
                key="OPENAI_IDENTITY_PROVIDER_ID",
                label="Identity Provider ID",
                type="text",
                description="OpenAI workload identity provider that trusts the Tracecat issuer. Saving workload identity removes a stored API key.",
                required=False,
            ),
            ProviderCredentialField(
                key="OPENAI_SERVICE_ACCOUNT_ID",
                label="Service Account ID",
                type="text",
                description="OpenAI service account the federated token acts as.",
                required=False,
            ),
            ProviderCredentialField(
                key="OPENAI_BASE_URL",
                label="Base URL",
                type="text",
                description="Optional custom base URL for OpenAI-compatible endpoints.",
                required=False,
            ),
        ],
    ),
    "anthropic": ProviderCredentialConfig(
        provider="anthropic",
        label="Anthropic",
        fields=[
            ProviderCredentialField(
                key="ANTHROPIC_API_KEY",
                label="API Key",
                type="password",
                description="Your Anthropic API key. Leave empty to use workload identity federation.",
                required=False,
            ),
            ProviderCredentialField(
                key="ANTHROPIC_ORGANIZATION_ID",
                label="Organization ID",
                type="text",
                description="Anthropic organization ID for workload identity federation. Saving workload identity removes a stored API key.",
                required=False,
            ),
            ProviderCredentialField(
                key="ANTHROPIC_FEDERATION_RULE_ID",
                label="Federation Rule ID",
                type="text",
                description="Anthropic federation rule (fdrl_...) that matches Tracecat assertions.",
                required=False,
            ),
            ProviderCredentialField(
                key="ANTHROPIC_SERVICE_ACCOUNT_ID",
                label="Service Account ID",
                type="text",
                description="Anthropic service account (svac_...) the federated token acts as.",
                required=False,
            ),
            ProviderCredentialField(
                key="ANTHROPIC_WORKSPACE_ID",
                label="Workspace ID",
                type="text",
                description="Anthropic workspace (wrkspc_...). Required when the rule covers more than one workspace.",
                required=False,
            ),
            ProviderCredentialField(
                key="ANTHROPIC_BASE_URL",
                label="Base URL",
                type="text",
                description="Optional custom base URL for Anthropic-compatible endpoints.",
                required=False,
            ),
        ],
    ),
    "bedrock": ProviderCredentialConfig(
        provider="bedrock",
        label="AWS Bedrock",
        fields=[
            ProviderCredentialField(
                key="AWS_ROLE_ARN",
                label="Role ARN",
                type="text",
                description="Recommended. Tracecat assumes this role for Bedrock and injects the workspace-scoped external ID automatically.",
                required=False,
            ),
            ProviderCredentialField(
                key="AWS_ROLE_SESSION_NAME",
                label="Role Session Name",
                type="text",
                description="Optional audit session name used when assuming AWS_ROLE_ARN.",
                required=False,
            ),
            ProviderCredentialField(
                key="AWS_ACCESS_KEY_ID",
                label="Access Key ID",
                type="text",
                description="Your AWS access key ID for Bedrock access. Required if using IAM credentials.",
                required=False,
            ),
            ProviderCredentialField(
                key="AWS_SECRET_ACCESS_KEY",
                label="Secret Access Key",
                type="password",
                description="Your AWS secret access key for Bedrock access. Required if using IAM credentials.",
                required=False,
            ),
            ProviderCredentialField(
                key="AWS_BEARER_TOKEN_BEDROCK",
                label="API Key",
                type="password",
                description="Your API Key for Bedrock access.",
                required=False,
            ),
            ProviderCredentialField(
                key="AWS_REGION",
                label="Region",
                type="text",
                description="The AWS region where you want to use Bedrock (e.g., us-east-1).",
            ),
        ],
    ),
    "gemini": ProviderCredentialConfig(
        provider="gemini",
        label="Gemini API",
        fields=[
            ProviderCredentialField(
                key="GEMINI_API_KEY",
                label="API Key",
                type="password",
                description="Your Gemini API key from Google AI Studio.",
            )
        ],
    ),
    "mistral": ProviderCredentialConfig(
        provider="mistral",
        label="Mistral AI",
        fields=[
            ProviderCredentialField(
                key="MISTRAL_API_KEY",
                label="API Key",
                type="password",
                description="Your Mistral API key from the La Plateforme console.",
            ),
            ProviderCredentialField(
                key="MISTRAL_BASE_URL",
                label="Base URL",
                type="text",
                description="Optional custom base URL for Mistral-compatible endpoints.",
                required=False,
            ),
        ],
    ),
    "vertex_ai": ProviderCredentialConfig(
        provider="vertex_ai",
        label="Google Vertex AI",
        fields=[
            ProviderCredentialField(
                key="GOOGLE_API_CREDENTIALS",
                label="Service account JSON",
                type="password",
                description="Service account JSON key with Vertex AI permissions.",
            ),
            ProviderCredentialField(
                key="GOOGLE_CLOUD_PROJECT",
                label="Google Cloud project",
                type="text",
                description="Google Cloud project ID used for Vertex AI requests.",
            ),
            ProviderCredentialField(
                key="GOOGLE_CLOUD_LOCATION",
                label="Location",
                type="text",
                description="Vertex AI region (e.g., us-central1).",
                required=False,
            ),
        ],
    ),
    "custom-model-provider": ProviderCredentialConfig(
        provider="custom-model-provider",
        label="Custom LLM Provider",
        fields=[
            ProviderCredentialField(
                key="CUSTOM_MODEL_PROVIDER_API_KEY",
                label="API Key",
                type="password",
                description="Your custom model provider API key.",
                required=False,
            ),
            ProviderCredentialField(
                key="CUSTOM_MODEL_PROVIDER_BASE_URL",
                label="Base URL",
                type="text",
                description="The base URL for your custom model provider.",
            ),
            ProviderCredentialField(
                key="CUSTOM_MODEL_PROVIDER_MODEL_NAME",
                label="Model Name",
                type="text",
                description="The name of the model to use from your custom model provider.",
            ),
            ProviderCredentialField(
                key="CUSTOM_MODEL_PROVIDER_PASSTHROUGH",
                label="Passthrough",
                type="boolean",
                description="When enabled, Tracecat bypasses the managed LLM gateway and forwards requests directly to the custom provider base URL.",
                required=False,
                default="false",
            ),
        ],
    ),
    "ollama": ProviderCredentialConfig(
        provider="ollama",
        label="Ollama",
        fields=[
            ProviderCredentialField(
                key="OLLAMA_BASE_URL",
                label="Base URL",
                type="text",
                description="OpenAI-compatible base URL of your Ollama server, including /v1. Use a host reachable from the Tracecat services rather than localhost when running in containers.",
                default=OLLAMA_DEFAULT_BASE_URL,
            ),
            ProviderCredentialField(
                key="OLLAMA_API_KEY",
                label="API Key",
                type="password",
                description="Optional bearer token when Ollama sits behind an authenticating proxy or Ollama Cloud.",
                required=False,
            ),
            ProviderCredentialField(
                key="OLLAMA_PASSTHROUGH",
                label="Passthrough",
                type="boolean",
                description="Forward requests directly to Ollama instead of the managed LLM gateway. Requires an Ollama version that serves the Anthropic Messages API.",
                required=False,
                default="false",
            ),
        ],
    ),
    "vllm": ProviderCredentialConfig(
        provider="vllm",
        label="vLLM",
        fields=[
            ProviderCredentialField(
                key="VLLM_BASE_URL",
                label="Base URL",
                type="text",
                description="OpenAI-compatible base URL of your vLLM server, including /v1 (e.g. http://vllm:8000/v1).",
            ),
            ProviderCredentialField(
                key="VLLM_API_KEY",
                label="API Key",
                type="password",
                description="Optional API key when vLLM is started with --api-key.",
                required=False,
            ),
            ProviderCredentialField(
                key="VLLM_PASSTHROUGH",
                label="Passthrough",
                type="boolean",
                description="Forward requests directly to vLLM instead of the managed LLM gateway. Requires a vLLM build that serves the Anthropic Messages API.",
                required=False,
                default="false",
            ),
        ],
    ),
    "litellm": ProviderCredentialConfig(
        provider="litellm",
        label="LiteLLM",
        fields=[
            ProviderCredentialField(
                key="LITELLM_BASE_URL",
                label="Base URL",
                type="text",
                description="Base URL of your LiteLLM proxy, including /v1 (e.g. http://litellm:4000/v1).",
            ),
            ProviderCredentialField(
                key="LITELLM_API_KEY",
                label="API Key",
                type="password",
                description="LiteLLM virtual key or master key. Optional if the proxy does not enforce authentication.",
                required=False,
            ),
            ProviderCredentialField(
                key="LITELLM_PASSTHROUGH",
                label="Passthrough",
                type="boolean",
                description="Forward requests directly to your LiteLLM proxy. Enabled by default because LiteLLM already serves the Anthropic Messages API.",
                required=False,
                default="true",
            ),
        ],
    ),
    "openrouter": ProviderCredentialConfig(
        provider="openrouter",
        label="OpenRouter",
        fields=[
            ProviderCredentialField(
                key="OPENROUTER_API_KEY",
                label="API Key",
                type="password",
                description="Your OpenRouter API key from openrouter.ai/keys.",
            ),
            ProviderCredentialField(
                key="OPENROUTER_BASE_URL",
                label="Base URL",
                type="text",
                description="OpenRouter API base URL. Override only if you route through a proxy or OpenRouter-compatible gateway.",
                required=False,
                default=OPENROUTER_DEFAULT_BASE_URL,
            ),
            ProviderCredentialField(
                key="OPENROUTER_PASSTHROUGH",
                label="Passthrough",
                type="boolean",
                description="Forward requests directly to OpenRouter's Anthropic-compatible endpoint instead of the managed LLM gateway.",
                required=False,
                default="false",
            ),
        ],
    ),
    "azure_openai": ProviderCredentialConfig(
        provider="azure_openai",
        label="Azure OpenAI",
        fields=[
            ProviderCredentialField(
                key="AZURE_API_BASE",
                label="API Base URL",
                type="text",
                description="Your Azure OpenAI resource endpoint (e.g., https://<resource>.openai.azure.com).",
            ),
            ProviderCredentialField(
                key="AZURE_API_VERSION",
                label="API Version",
                type="text",
                description="The Azure OpenAI API version (e.g., 2024-02-15-preview).",
            ),
            ProviderCredentialField(
                key="AZURE_API_KEY",
                label="API Key",
                type="password",
                description="Your Azure OpenAI API key. Required if not using Entra authentication.",
                required=False,
            ),
            ProviderCredentialField(
                key="AZURE_AD_TOKEN",
                label="Entra Token",
                type="password",
                description="Your Azure Entra (AD) token. Required if not using API key or client credentials.",
                required=False,
            ),
            ProviderCredentialField(
                key="AZURE_TENANT_ID",
                label="Tenant ID",
                type="text",
                description="Azure Entra tenant ID used for client-credential token acquisition.",
                required=False,
            ),
            ProviderCredentialField(
                key="AZURE_CLIENT_ID",
                label="Client ID",
                type="text",
                description="Azure Entra application client ID used for client-credential token acquisition.",
                required=False,
            ),
            ProviderCredentialField(
                key="AZURE_CLIENT_SECRET",
                label="Client Secret",
                type="password",
                description="Azure Entra application client secret used for client-credential token acquisition.",
                required=False,
            ),
            ProviderCredentialField(
                key="AZURE_USE_WORKLOAD_IDENTITY",
                label="Workload Identity",
                type="boolean",
                description="Authenticate the Entra app with a Tracecat-issued federated credential. Turning this on removes a stored API key, Entra token, and client secret.",
                required=False,
                default="false",
            ),
        ],
    ),
    "azure_ai": ProviderCredentialConfig(
        provider="azure_ai",
        label="Azure AI",
        fields=[
            ProviderCredentialField(
                key="AZURE_API_BASE",
                label="API Base URL",
                type="text",
                description="Your Azure AI endpoint (e.g., https://<resource>.services.ai.azure.com/anthropic).",
            ),
            ProviderCredentialField(
                key="AZURE_API_KEY",
                label="API Key",
                type="password",
                description="Your Azure AI API key. Required if not using Entra authentication.",
                required=False,
            ),
            ProviderCredentialField(
                key="AZURE_AD_TOKEN",
                label="Entra Token",
                type="password",
                description="Your Azure Entra (AD) token. Required if not using API key or client credentials.",
                required=False,
            ),
            ProviderCredentialField(
                key="AZURE_TENANT_ID",
                label="Tenant ID",
                type="text",
                description="Azure Entra tenant ID used for client-credential token acquisition.",
                required=False,
            ),
            ProviderCredentialField(
                key="AZURE_CLIENT_ID",
                label="Client ID",
                type="text",
                description="Azure Entra application client ID used for client-credential token acquisition.",
                required=False,
            ),
            ProviderCredentialField(
                key="AZURE_CLIENT_SECRET",
                label="Client Secret",
                type="password",
                description="Azure Entra application client secret used for client-credential token acquisition.",
                required=False,
            ),
            ProviderCredentialField(
                key="AZURE_USE_WORKLOAD_IDENTITY",
                label="Workload Identity",
                type="boolean",
                description="Authenticate the Entra app with a Tracecat-issued federated credential. Turning this on removes a stored API key, Entra token, and client secret.",
                required=False,
                default="false",
            ),
            ProviderCredentialField(
                key="AZURE_API_VERSION",
                label="API Version",
                type="text",
                description="Optional Azure AI API version appended as the api-version query parameter.",
                required=False,
            ),
        ],
    ),
}

# Live API key checks for first-class providers, run before credentials are saved.
PROVIDER_KEY_CHECKS: dict[str, ProviderKeyCheck] = {
    "openai": ProviderKeyCheck(
        api_key_field="OPENAI_API_KEY",
        base_url_field="OPENAI_BASE_URL",
        models_base_url="https://api.openai.com/v1",
        official_hosts=frozenset({"api.openai.com", "*.api.openai.com"}),
        rejected_error_codes=frozenset({"invalid_api_key"}),
    ),
    "anthropic": ProviderKeyCheck(
        api_key_field="ANTHROPIC_API_KEY",
        base_url_field="ANTHROPIC_BASE_URL",
        models_base_url="https://api.anthropic.com/v1",
        api_key_header="x-api-key",
        extra_headers=(("anthropic-version", "2023-06-01"),),
        official_hosts=frozenset({"api.anthropic.com"}),
    ),
    "gemini": ProviderKeyCheck(
        api_key_field="GEMINI_API_KEY",
        base_url_field=None,
        models_base_url="https://generativelanguage.googleapis.com/v1beta",
        api_key_header="x-goog-api-key",
        # Only ErrorInfo reason API_KEY_INVALID marks a bad key (Gemini sends 400).
        invalid_key_status_codes=frozenset({400, 401}),
        invalid_key_error_codes=frozenset({"API_KEY_INVALID"}),
    ),
    "mistral": ProviderKeyCheck(
        api_key_field="MISTRAL_API_KEY",
        base_url_field="MISTRAL_BASE_URL",
        models_base_url="https://api.mistral.ai/v1",
        official_hosts=frozenset(
            {"api.mistral.ai", "api.eu.mistral.ai", "api.us.mistral.ai"}
        ),
    ),
}

# Display order for built-in providers in settings UIs and provider listings.
# Providers missing from this tuple sort after it in registration order.
PROVIDER_DISPLAY_ORDER: tuple[str, ...] = (
    "openai",
    "anthropic",
    "bedrock",
    "azure_openai",
    "azure_ai",
    "gemini",
    "vertex_ai",
    "mistral",
    "ollama",
    "vllm",
    "litellm",
    "openrouter",
    "custom-model-provider",
)


def provider_display_rank(provider: str) -> tuple[int, int]:
    """Return a sort key that follows ``PROVIDER_DISPLAY_ORDER``."""
    if provider in PROVIDER_DISPLAY_ORDER:
        return (0, PROVIDER_DISPLAY_ORDER.index(provider))
    registration_index = list(PROVIDER_CREDENTIAL_CONFIGS).index(provider)
    return (1, registration_index)
