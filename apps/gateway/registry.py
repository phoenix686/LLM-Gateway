"""Provider catalog bootstrap for Day 1, using process environment credentials."""
import os
from dataclasses import dataclass, field

from .providers import AnthropicProvider, GroqProvider

PROVIDER_NAMES = ('anthropic', 'groq')
DEFAULT_MODELS = {
    'anthropic': 'claude-haiku-5-5',
    'groq': 'openai/gpt-oss-20b',
}
ADAPTERS = {'anthropic': AnthropicProvider, 'groq': GroqProvider}


@dataclass(frozen=True)
class ProviderConfig:
    provider: str
    model: str
    api_key: str = field(repr=False)


def configured_providers():
    configs = []
    for provider in PROVIDER_NAMES:
        key = os.getenv(provider.upper()+'_API_KEY', '').strip()
        if key:
            model = os.getenv(provider.upper()+'_MODEL') or DEFAULT_MODELS[provider]
            configs.append(ProviderConfig(provider, model, key))
    return configs


def construct_providers(client, configs):
    return {config.model: (config.provider, ADAPTERS[config.provider](client, config.api_key, config.model))
            for config in configs}
