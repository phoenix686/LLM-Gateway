"""Bounded JSON-schema validation and a single repair instruction."""
import json
from jsonschema import Draft202012Validator, FormatChecker


def schema_instruction(schema):
    return ("Respond with a single JSON value and no surrounding text. "
            "The JSON must satisfy this schema: " +
            json.dumps(schema, ensure_ascii=False, sort_keys=True, separators=(",", ":")))


def with_schema_instruction(body, schema):
    request = dict(body)
    request.pop("response_format", None)
    request["messages"] = [{"role":"system", "content":schema_instruction(schema)}, *body["messages"]]
    return request


def valid_output(content, schema):
    if not isinstance(content, str) or len(content.encode("utf-8")) > 262144:
        return False
    try:
        value = json.loads(content, parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
        return Draft202012Validator(schema, format_checker=FormatChecker()).is_valid(value)
    except (ValueError, RecursionError, TypeError):
        return False


def repair_request(body, schema, safe_output):
    request = dict(body)
    request.pop("response_format", None)
    request["messages"] = [
        {"role":"system", "content":schema_instruction(schema)},
        {"role":"user", "content":"Correct this invalid JSON response to satisfy the schema. "
                                   "Return only the corrected JSON:\n" + safe_output},
    ]
    return request


def combined_usage(first, second):
    """Report total provider usage for the logical request when repair was needed."""
    keys = ('prompt_tokens', 'completion_tokens', 'total_tokens')
    if not all(isinstance(item, dict) and all(type(item.get(key)) is int and item[key] >= 0 for key in keys)
               and item['total_tokens'] == item['prompt_tokens'] + item['completion_tokens']
               for item in (first, second)):
        return None
    result = {key:first[key]+second[key] for key in keys}
    for detail_name in ('prompt_tokens_details', 'completion_tokens_details'):
        parts = [item.get(detail_name) or {} for item in (first, second)]
        names = set(parts[0]) | set(parts[1])
        if names and all(type(part.get(name, 0)) is int for part in parts for name in names):
            result[detail_name] = {name:sum(part.get(name, 0) for part in parts) for name in names}
    return result
