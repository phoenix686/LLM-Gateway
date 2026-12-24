"""Restricted prompt substitution without template execution."""
import re

VARIABLE = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")


def render_prompt(template: str, variables: dict[str, str], declared: set[str]) -> str:
    """Render declared string variables; reject malformed or unmatched fields."""
    if not isinstance(template, str) or len(template) > 32_768:
        raise ValueError("Invalid prompt template")
    if set(variables) != declared or any(not isinstance(v, str) or len(v) > 4096 for v in variables.values()):
        raise ValueError("Prompt variables do not match declaration")
    used = set(VARIABLE.findall(template))
    if used != declared:
        raise ValueError("Template variables do not match declaration")
    remainder = VARIABLE.sub("", template)
    if "{{" in remainder or "}}" in remainder:
        raise ValueError("Malformed prompt variable")
    rendered = VARIABLE.sub(lambda match: variables[match.group(1)], template)
    if len(rendered) > 65_536:
        raise ValueError("Rendered prompt is too long")
    return rendered
