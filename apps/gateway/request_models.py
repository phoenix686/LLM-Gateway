from decimal import Decimal
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr, field_validator, model_validator
import json
from jsonschema import Draft202012Validator, FormatChecker
from jsonschema.exceptions import SchemaError

def reject_nonfinite(_):
    raise ValueError('non-finite JSON value')

def bound_schema(value):
    try:
        if len(json.dumps(value, allow_nan=False)) > 16000:
            raise ValueError('schema too large')
    except (TypeError, ValueError, RecursionError):
        raise ValueError('invalid or oversized schema') from None
    stack=[(value,0)]
    nodes=0
    while stack:
        item,depth=stack.pop()
        nodes += 1
        if nodes > 1000 or depth > 16:
            raise ValueError('schema too complex')
        if isinstance(item,dict):
            stack.extend((child,depth+1) for child in item.values())
        elif isinstance(item,list):
            stack.extend((child,depth+1) for child in item)

class Strict(BaseModel):
    model_config = ConfigDict(extra='forbid')

class Team(Strict):
    rpm: int = Field(60, ge=0, le=100000, strict=True)
    budget_inr: Decimal = Field(Decimal('100'), ge=0, le=1000000, decimal_places=9)
    blocked_topics: list[str] = Field(default_factory=list, max_length=100)

class Function(Strict):
    name: str = Field(pattern=r'^[a-zA-Z0-9_-]{1,64}$')
    arguments: str

class Call(Strict):
    id: str = Field(min_length=1, max_length=256)
    type: Literal['function']
    function: Function

class Message(Strict):
    role: Literal['system','user','assistant','tool']
    content: str | None = None
    tool_calls: list[Call] | None = None
    tool_call_id: str | None = Field(None, min_length=1, max_length=256)

class Definition(Strict):
    name: str = Field(pattern=r'^[a-zA-Z0-9_-]{1,64}$')
    description: str | None = None
    parameters: dict

    @model_validator(mode='after')
    def valid_parameters(self):
        if self.parameters.get('type') != 'object':
            raise ValueError('tool parameters must define an object')
        bound_schema(self.parameters)
        try:
            Draft202012Validator.check_schema(self.parameters)
        except SchemaError:
            raise ValueError('invalid tool parameter schema') from None
        return self

class Tool(Strict):
    type: Literal['function']
    function: Definition

class NamedFunction(Strict):
    name: str

class Choice(Strict):
    type: Literal['function']
    function: NamedFunction

class StreamOptions(Strict):
    include_usage: bool = False

class JsonSchemaDefinition(Strict):
    name: str = Field(pattern=r'^[a-zA-Z0-9_-]{1,64}$')
    schema_: dict = Field(alias='schema')
    strict: bool = True

    @model_validator(mode='after')
    def validate_schema(self):
        nodes = 0
        def walk(value, depth=0, is_schema=True):
            nonlocal nodes
            nodes += 1
            if nodes > 1000 or depth > 16:
                raise ValueError('schema too complex')
            if isinstance(value, dict):
                if is_schema and any(key in value for key in ('$ref', '$dynamicRef', 'pattern', 'patternProperties')):
                    raise ValueError('unsupported schema keyword')
                if is_schema and 'format' in value and (not isinstance(value['format'], str)
                                          or value['format'] not in FormatChecker.checkers):
                    raise ValueError('unsupported schema format')
                for key, child in value.items():
                    if is_schema and key in ('properties', '$defs', 'dependentSchemas') and isinstance(child, dict):
                        nodes += 1
                        for child_schema in child.values():
                            walk(child_schema, depth + 2, True)
                    elif is_schema and key in ('allOf', 'anyOf', 'oneOf', 'prefixItems') and isinstance(child, list):
                        nodes += 1
                        for child_schema in child:
                            walk(child_schema, depth + 2, True)
                    else:
                        nested_schema = is_schema and key in ('items', 'additionalProperties', 'not',
                            'if', 'then', 'else', 'contains', 'propertyNames', 'unevaluatedProperties', 'unevaluatedItems')
                        walk(child, depth + 1, nested_schema)
            elif isinstance(value, list):
                for child in value:
                    walk(child, depth + 1, False)
        try:
            encoded_schema = json.dumps(self.schema_, allow_nan=False)
        except (TypeError, ValueError):
            raise ValueError('invalid response schema') from None
        if len(encoded_schema) > 16000:
            raise ValueError('schema too large')
        walk(self.schema_)
        try:
            Draft202012Validator.check_schema(self.schema_)
        except SchemaError:
            raise ValueError('invalid response schema') from None
        return self

class ResponseFormat(Strict):
    type: Literal['json_schema']
    json_schema: JsonSchemaDefinition

class PromptReference(Strict):
    name: str = Field(min_length=1, max_length=128, pattern=r'^[A-Za-z0-9][A-Za-z0-9_.-]*$')
    version: StrictInt | StrictStr = 'production'
    variables: dict[str, str] = Field(default_factory=dict, max_length=32)

    @field_validator('version')
    @classmethod
    def bounded_version(cls, value):
        if isinstance(value, int):
            if not 1 <= value <= 2_147_483_647:
                raise ValueError('Invalid prompt version')
        elif not 1 <= len(value) <= 64:
            raise ValueError('Invalid prompt version')
        return value

class Chat(Strict):
    model: str = Field(min_length=1,max_length=128)
    messages: list[Message] = Field(min_length=1,max_length=100)
    tools: list[Tool] | None = Field(None,max_length=32)
    tool_choice: Literal['auto','none','required'] | Choice | None = None
    temperature: float | None = Field(None,ge=0,le=1)
    top_p: float | None = Field(None,ge=0,le=1)
    max_tokens: int | None = Field(None,ge=1,le=8192)
    max_completion_tokens: int | None = Field(None,ge=1,le=8192)
    stream: bool = False
    stream_options: StreamOptions | None = None
    response_format: ResponseFormat | None = None
    tomato_prompt: PromptReference | None = None
    n: Literal[1] = 1

    @model_validator(mode='after')
    def check(self):
        pending = set()
        seen = set()
        for m in self.messages:
            if m.role == 'tool':
                if m.tool_call_id not in pending or m.content is None or m.tool_calls:
                    raise ValueError('invalid tool result')
                pending.remove(m.tool_call_id)
            else:
                if pending or m.tool_call_id or (m.role != 'assistant' and m.tool_calls):
                    raise ValueError('invalid message ordering')
                if m.content is None and not m.tool_calls:
                    raise ValueError('missing content')
                for call in m.tool_calls or []:
                    try:
                        arguments = json.loads(call.function.arguments, parse_constant=reject_nonfinite)
                    except (ValueError, RecursionError):
                        raise ValueError('invalid tool call') from None
                    if call.id in seen or not isinstance(arguments,dict):
                        raise ValueError('invalid tool call')
                    pending.add(call.id)
                    seen.add(call.id)
        if pending or self.max_tokens and self.max_completion_tokens and self.max_tokens != self.max_completion_tokens:
            raise ValueError('invalid request')
        if self.stream_options and not self.stream:
            raise ValueError('invalid stream options')
        if self.response_format and self.tools:
            raise ValueError('structured output with tools is unsupported')
        names=[tool.function.name for tool in self.tools or []]
        if len(set(names)) != len(names):
            raise ValueError('duplicate tool names')
        if self.tool_choice not in (None,'none','auto') and not self.tools:
            raise ValueError('tools required')
        if isinstance(self.tool_choice,Choice) and self.tool_choice.function.name not in {t.function.name for t in self.tools or []}:
            raise ValueError('unknown tool')
        return self
