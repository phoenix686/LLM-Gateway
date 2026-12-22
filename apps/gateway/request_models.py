from decimal import Decimal
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator
import json
from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError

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
                    if call.id in seen or not isinstance(json.loads(call.function.arguments),dict):
                        raise ValueError('invalid tool call')
                    pending.add(call.id)
                    seen.add(call.id)
        if pending or self.max_tokens and self.max_completion_tokens and self.max_tokens != self.max_completion_tokens:
            raise ValueError('invalid request')
        if self.stream_options and not self.stream:
            raise ValueError('invalid stream options')
        names=[tool.function.name for tool in self.tools or []]
        if len(set(names)) != len(names):
            raise ValueError('duplicate tool names')
        if self.tool_choice not in (None,'none','auto') and not self.tools:
            raise ValueError('tools required')
        if isinstance(self.tool_choice,Choice) and self.tool_choice.function.name not in {t.function.name for t in self.tools or []}:
            raise ValueError('unknown tool')
        return self
