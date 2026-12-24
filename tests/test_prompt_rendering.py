import pytest

from packages.common.prompt_rendering import render_prompt


def test_render_is_literal_and_does_not_execute_variables():
    assert render_prompt("Hello {{ name }}", {"name": "{{ dangerous }}"}, {"name"}) == "Hello {{ dangerous }}"


@pytest.mark.parametrize("template,variables,declared", [
    ("Hi {{ name }}", {}, {"name"}),
    ("Hi {{ name }}", {"name": "A", "extra": "B"}, {"name"}),
    ("Hi {{ name }}", {"name": "A"}, set()),
    ("Hi {{ name }} {{ invalid", {"name": "A"}, {"name"}),
    ("Hi {{ name }}", {"name": 3}, {"name"}),
])
def test_invalid_templates_and_variables_are_rejected(template, variables, declared):
    with pytest.raises(ValueError):
        render_prompt(template, variables, declared)


@pytest.mark.parametrize('version', [True, 0, -1, 2_147_483_648, 'x' * 65])
def test_gateway_rejects_invalid_prompt_versions(version):
    from pydantic import ValidationError
    from apps.gateway.request_models import Chat
    with pytest.raises(ValidationError):
        Chat.model_validate({'model': 'auto', 'messages': [{'role': 'user', 'content': 'hello'}],
                             'tomato_prompt': {'name': 'refund', 'version': version, 'variables': {}}})
