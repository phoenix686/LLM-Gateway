"""Local privacy analysis and protocol-aware request sanitization.

The analyzer is created during application startup and never receives network
credentials. Callers run CPU work in a bounded executor before provider access.
"""
import json
import logging
from pathlib import Path
import re
import unicodedata
from dataclasses import dataclass
from functools import lru_cache


class PrivacyUnavailable(Exception):
    """The required privacy analyzer could not safely inspect a request."""

    CODES = frozenset({
        'analysis_failed', 'analysis_timeout', 'analyzer_unavailable', 'model_unavailable',
        'structured_depth', 'sensitive_numeric', 'sensitive_identifier', 'sensitive_structure',
        'invalid_tool_arguments', 'invalid_stream_content', 'response_limit', 'tool_argument_limit',
        'tool_schema_rejected', 'response_schema_rejected',
    })

    def __init__(self, message='Privacy analysis unavailable', *, reason_code='analysis_failed'):
        super().__init__(message)
        self.reason_code = reason_code if reason_code in self.CODES else 'analysis_failed'


class TopicBlocked(Exception):
    pass


# PAN and Aadhaar checks intentionally detect formats rather than validating IDs.
PATTERNS = (
    ("EMAIL", re.compile(r"(?i)\b[a-z0-9._%+-]+@[a-z0-9.-]+\.[a-z]{2,}\b")),
    ("PAN", re.compile(r"(?i)\b[A-Z]{5}[0-9]{4}[A-Z]\b")),
    ("AADHAAR", re.compile(r"(?<!\d)\d{4}[ -]?\d{4}[ -]?\d{4}(?!\d)")),
    ("PHONE", re.compile(r"(?<!\w)(?:\+\d{1,3}[ -]?)?(?:\(?\d{2,4}\)?[ -]?)?\d{3,5}[ -]?\d{4}(?!\w)")),
    ("SECRET", re.compile(r"(?i)\b(?:sk-ant-|sk-proj-|sk-|AIza)[A-Za-z0-9_-]{12,}\b")),
    ("SECRET", re.compile(r"(?i)\b(?:[A-Z][A-Z0-9_]*_)?(?:api[_-]?key|secret|password|token)\s*[:=]\s*['\"]?[A-Za-z0-9._~+/-]{8,}")),
    ("SECRET", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")),
)
TOPIC_SYNONYMS = {
    "gambling": ("gambling", "gamble", "betting", "wagering", "casino"),
    "betting": ("gambling", "gamble", "betting", "wagering", "casino"),
}
_GENERATED_CALL_ID = re.compile(r'^call_[0-9a-f]{12}4[0-9a-f]{3}[89ab][0-9a-f]{15}$')
_PROVIDER_TOOL_CALL_ID = re.compile(r'^(?:call|toolu)_[A-Za-z0-9_-]{1,128}$')


def sensitive_identifier(value):
    """Opaque protocol IDs are not user text; reject secret-shaped ID suffixes."""
    if not isinstance(value, str):
        return True
    if _GENERATED_CALL_ID.fullmatch(value):
        return False
    if _PROVIDER_TOOL_CALL_ID.fullmatch(value):
        suffix=value.split('_', 1)[1]
        return any(pattern.search(suffix) for entity,pattern in PATTERNS if entity in {'SECRET','EMAIL'})
    return any(pattern.search(value) for _,pattern in PATTERNS)


def normalized(value):
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def reject_nonfinite(_):
    raise ValueError("non-finite JSON value")


def enforce_topics(texts, topics):
    for topic in topics:
        needle = normalized(topic)
        for phrase in TOPIC_SYNONYMS.get(needle, (needle,)):
            pattern = re.compile(r"(?<!\w)" + re.escape(phrase) + r"(?!\w)") if phrase else None
            if pattern and any(pattern.search(normalized(value)) for value in texts):
                raise TopicBlocked()


def string_values(value, _depth=0):
    if _depth > 32:
        raise PrivacyUnavailable("Structured value is too deeply nested", reason_code='structured_depth')
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for item in value:
            yield from string_values(item, _depth + 1)
    elif isinstance(value, dict):
        for item in value.values():
            yield from string_values(item, _depth + 1)


def structural_values(value, _depth=0):
    if _depth > 32:
        raise PrivacyUnavailable("Structured value is too deeply nested", reason_code='structured_depth')
    if isinstance(value, dict):
        for key, item in value.items():
            yield str(key)
            yield from structural_values(item, _depth + 1)
    elif isinstance(value, list):
        for item in value:
            yield from structural_values(item, _depth + 1)
    elif isinstance(value, (str, int, float)) and not isinstance(value, bool):
        yield str(value)


def schema_free_text(value, _depth=0):
    if _depth > 32:
        raise PrivacyUnavailable("Schema is too deeply nested", reason_code='structured_depth')
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "properties" and isinstance(item, dict):
                # Property names are protocol identifiers, not natural-language
                # content. Deterministic patterns still inspect them through
                # structural_values(), while the NLP analyzer handles descriptions
                # and user-facing schema values below.
                for schema in item.values():
                    yield from schema_free_text(schema, _depth + 1)
            elif key in {"title", "description", "enum", "const", "default", "examples"}:
                yield from string_values(item)
            else:
                yield from schema_free_text(item, _depth + 1)
    elif isinstance(value, list):
        for item in value:
            yield from schema_free_text(item, _depth + 1)


@dataclass(frozen=True)
class Sanitized:
    value: str
    found: bool


class PrivacyScanner:
    def __init__(self, analyzer, anonymizer):
        self.analyzer = analyzer
        self.anonymizer = anonymizer

    @classmethod
    @lru_cache(maxsize=2)
    def load(cls, model="en_core_web_sm"):
        import spacy.util
        from presidio_analyzer import AnalyzerEngine
        from presidio_analyzer.nlp_engine import NlpEngineProvider
        from presidio_anonymizer import AnonymizerEngine
        # Some Presidio recognizers log matched values even at ERROR level.
        # Surface a fixed gateway error instead of emitting analyzer logs.
        logging.getLogger("presidio-analyzer").setLevel(logging.CRITICAL + 1)
        if not spacy.util.is_package(model) and not Path(model).is_dir():
            raise PrivacyUnavailable("Local language model unavailable", reason_code='model_unavailable')
        provider = NlpEngineProvider(nlp_configuration={
            "nlp_engine_name": "spacy", "models": [{"lang_code": "en", "model_name": model}]})
        analyzer = AnalyzerEngine(nlp_engine=provider.create_engine(), supported_languages=["en"],
                                  log_decision_process=False)
        scanner = cls(analyzer, AnonymizerEngine())
        scanner.scan('Synthetic readiness probe.')
        return scanner

    def _matches(self, value):
        from presidio_analyzer import RecognizerResult
        matches = list(self.analyzer.analyze(text=value, language="en", entities=[
            "PERSON", "LOCATION", "CREDIT_CARD", "IBAN_CODE", "EMAIL_ADDRESS", "PHONE_NUMBER"]))
        for entity, pattern in PATTERNS:
            matches.extend(RecognizerResult(entity_type=entity, start=m.start(), end=m.end(), score=1.0)
                           for m in pattern.finditer(value))
        return matches

    def scan(self, value):
        if not value:
            return Sanitized(value, False)
        try:
            matches = self._matches(value)
            if not matches:
                return Sanitized(value, False)
            result = self.anonymizer.anonymize(text=value, analyzer_results=matches)
            return Sanitized(result.text, True)
        except Exception:
            raise PrivacyUnavailable("Privacy analysis unavailable", reason_code='analysis_failed') from None

    def output(self, value, topics=()):
        enforce_topics([value], topics)
        result = self.scan(value)
        enforce_topics([result.value], topics)
        return result

    def prefix(self, value, topics=(), *, withheld=512):
        """Release a scanned prefix while retaining context for split entities."""
        enforce_topics([value], topics)
        if len(value) <= withheld * 2:
            return "", value
        try:
            matches = self._matches(value)
            cut = len(value) - withheld
            while True:
                crossing = [match.start for match in matches if match.start < cut < match.end]
                if not crossing:
                    break
                cut = min(crossing)
            prefix_matches = [match for match in matches if match.end <= cut]
            prefix = value[:cut]
            if prefix_matches:
                prefix = self.anonymizer.anonymize(text=prefix, analyzer_results=prefix_matches).text
            return prefix, value[cut:]
        except Exception:
            raise PrivacyUnavailable("Privacy analysis unavailable", reason_code='analysis_failed') from None

    def structured(self, value, _depth=0):
        """Sanitize JSON values without changing object keys or JSON types."""
        if _depth > 32:
            raise PrivacyUnavailable("Structured value is too deeply nested", reason_code='structured_depth')
        if isinstance(value, str):
            result = self.scan(value)
            return result.value, result.found
        if isinstance(value, list):
            items = [self.structured(item, _depth + 1) for item in value]
            return [item[0] for item in items], any(item[1] for item in items)
        if isinstance(value, dict):
            for key in value:
                if isinstance(key, str) and any(pattern.search(key) for _,pattern in PATTERNS):
                    raise PrivacyUnavailable("Sensitive structural key", reason_code='sensitive_structure')
            items = {key: self.structured(item, _depth + 1) for key, item in value.items()}
            return {key: item[0] for key, item in items.items()}, any(item[1] for item in items.values())
        if type(value) in (int, float) and self.scan(str(value)).found:
            raise PrivacyUnavailable("Sensitive numeric value", reason_code='sensitive_numeric')
        return value, False

    def request(self, body, topics):
        """Inspect content and tool values while preserving protocol identifiers."""
        result = dict(body)
        result["messages"] = []
        found = False
        texts = []
        safe_texts = []
        for original in body["messages"]:
            message = dict(original)
            if message.get("tool_call_id") and sensitive_identifier(message["tool_call_id"]):
                raise PrivacyUnavailable("Sensitive tool identifier", reason_code='sensitive_identifier')
            if message.get("content") is not None:
                texts.append(message["content"])
                content = self.scan(message["content"])
                message["content"], found = content.value, found or content.found
                safe_texts.append(content.value)
            if message.get("tool_calls"):
                message["tool_calls"] = []
                for original_call in original["tool_calls"]:
                    call = dict(original_call)
                    function = dict(call["function"])
                    if any(sensitive_identifier(value) for value in (call["id"],function["name"])):
                        raise PrivacyUnavailable("Sensitive tool identifier", reason_code='sensitive_identifier')
                    try:
                        arguments = json.loads(function["arguments"], parse_constant=reject_nonfinite)
                    except (TypeError, ValueError, RecursionError):
                        raise PrivacyUnavailable("Invalid tool arguments", reason_code='invalid_tool_arguments') from None
                    texts.extend(string_values(arguments))
                    sanitized, changed = self.structured(arguments)
                    safe_texts.extend(string_values(sanitized))
                    function["arguments"] = json.dumps(sanitized, separators=(",", ":"))
                    call["function"] = function
                    message["tool_calls"].append(call)
                    found = found or changed
            result["messages"].append(message)
        # Tool schemas contain structural strings that cannot be replaced without
        # changing the client contract. Reject sensitive schema values instead.
        for tool in body.get("tools") or []:
            for value in structural_values(tool):
                if any(pattern.search(value) for _,pattern in PATTERNS):
                    raise PrivacyUnavailable("Tool definition requires review", reason_code='tool_schema_rejected')
            for value in schema_free_text(tool):
                texts.append(value)
                safe_texts.append(value)
                if self.scan(value).found:
                    raise PrivacyUnavailable("Tool definition requires review", reason_code='tool_schema_rejected')
        response_format = body.get("response_format")
        if response_format:
            for value in structural_values(response_format):
                if any(pattern.search(value) for _,pattern in PATTERNS):
                    raise PrivacyUnavailable("Response schema requires review", reason_code='response_schema_rejected')
            for value in schema_free_text(response_format):
                texts.append(value)
                safe_texts.append(value)
                if self.scan(value).found:
                    raise PrivacyUnavailable("Response schema requires review", reason_code='response_schema_rejected')
        enforce_topics(texts, topics)
        enforce_topics(safe_texts, topics)
        return result, found

    def response(self, body, topics=()):
        result = dict(body)
        result["choices"] = []
        for original in body["choices"]:
            choice = dict(original)
            message = dict(choice["message"])
            if message.get("content") is not None:
                if len(message["content"].encode('utf-8')) > 262144:
                    raise PrivacyUnavailable("Response too large", reason_code='response_limit')
                enforce_topics([message["content"]], topics)
                message["content"] = self.scan(message["content"]).value
                enforce_topics([message["content"]], topics)
            if message.get("tool_calls"):
                calls = []
                for original_call in message["tool_calls"]:
                    call = dict(original_call)
                    function = dict(call["function"])
                    if len(function["arguments"].encode('utf-8')) > 262144:
                        raise PrivacyUnavailable("Tool arguments too large", reason_code='tool_argument_limit')
                    if any(sensitive_identifier(value) for value in (call["id"], function["name"])):
                        raise PrivacyUnavailable("Sensitive tool identifier", reason_code='sensitive_identifier')
                    try:
                        arguments = json.loads(function["arguments"], parse_constant=reject_nonfinite)
                    except (TypeError, ValueError, RecursionError):
                        raise PrivacyUnavailable("Invalid tool arguments", reason_code='invalid_tool_arguments') from None
                    enforce_topics(list(string_values(arguments)), topics)
                    sanitized, _ = self.structured(arguments)
                    enforce_topics(list(string_values(sanitized)), topics)
                    function["arguments"] = json.dumps(sanitized, separators=(",", ":"))
                    call["function"] = function
                    calls.append(call)
                message["tool_calls"] = calls
            choice["message"] = message
            result["choices"].append(choice)
        return result
