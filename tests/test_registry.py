from apps.gateway.registry import DEFAULT_MODELS, PROVIDER_NAMES, configured_providers


def test_anthropic_and_groq_are_the_only_active_provider_configs(monkeypatch):
    monkeypatch.setenv('ANTHROPIC_API_KEY', 'synthetic-anthropic-key')
    monkeypatch.setenv('GROQ_API_KEY', 'synthetic-groq-key')
    monkeypatch.setenv('GEMINI_API_KEY', 'legacy-gemini-key')
    configs = configured_providers()
    assert PROVIDER_NAMES == ('anthropic', 'groq')
    assert [config.provider for config in configs] == ['anthropic', 'groq']
    assert [config.model for config in configs] == [
        'claude-haiku-5-5', 'openai/gpt-oss-20b']
    assert DEFAULT_MODELS['groq'] == 'openai/gpt-oss-20b'
    assert all('synthetic-' not in repr(config) for config in configs)


def test_groq_model_override_is_supported_without_logging_key(monkeypatch):
    monkeypatch.delenv('ANTHROPIC_API_KEY', raising=False)
    monkeypatch.setenv('GROQ_API_KEY', 'synthetic-groq-key')
    monkeypatch.setenv('GROQ_MODEL', 'openai/gpt-oss-20b')
    config, = configured_providers()
    assert config.provider == 'groq'
    assert config.model == 'openai/gpt-oss-20b'
    assert 'synthetic-groq-key' not in repr(config)
