"""Deny-first, tenant-scoped cache for explicitly recognized public FAQs."""
import hashlib
import json
import math
import re
import unicodedata
from pathlib import Path
from uuid import uuid4

from sqlalchemy import text

EMBEDDING_VERSION = "all-MiniLM-L6-v2"
GUARD_VERSION = "privacy-v1"
_WORD = re.compile(r"[\w]+", re.UNICODE)
_NEGATION = {"no", "not", "never", "neither", "without", "cannot", "cant", "don't", "dont"}
_PRIVATE = {"my", "mine", "me", "i", "order", "account", "customer", "payment", "address", "email", "phone"}
_PUBLIC_FAQS = frozenset({
    "what is the refund policy", "what is the refund policy?",
    "what are the refund rules", "what are the refund rules?",
    "what does the refund policy say", "what does the refund policy say?",
    "explain the refund policy", "describe the refund policy",
    "what are the refund guidelines", "what are the refund guidelines?",
})


def canonical(value):
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def eligible(body, *, privacy_found, chaos):
    """Recognize a narrow public refund-policy FAQ, rejecting private context."""
    if privacy_found or chaos or body.get("tools") or body.get("tool_choice") not in (None, "none"):
        return None
    if body.get("temperature") != 0 or body.get("top_p") not in (None, 1):
        return None
    messages = body.get("messages") or []
    if len(messages) != 1 or messages[0].get("role") != "user":
        return None
    question = messages[0].get("content")
    if not isinstance(question, str) or len(question) > 500:
        return None
    normalized = canonical(question)
    words = set(_WORD.findall(normalized))
    if any(c.isdigit() for c in normalized) or words & (_PRIVATE | _NEGATION):
        return None
    if normalized not in _PUBLIC_FAQS:
        return None
    if "refund" not in words or not words.intersection({"policy", "policies", "rules", "guidelines"}):
        return None
    if not words.intersection({"what", "how", "explain", "describe", "tell"}):
        return None
    return normalized


def scope_hash(*, body, model_id, policy_version, embedding_version=EMBEDDING_VERSION):
    parameters = {key: value for key, value in body.items() if key != "messages"}
    scope = {"model": model_id, "policy": policy_version, "params": parameters,
             "guard": GUARD_VERSION, "embedding": embedding_version}
    return digest(json.dumps(scope, sort_keys=True, separators=(",", ":"), ensure_ascii=False))


def vector_literal(vector):
    values = [float(value) for value in vector]
    if len(values) != 384 or not all(math.isfinite(value) for value in values):
        raise ValueError("Invalid embedding")
    return "[" + ",".join(format(value, ".9g") for value in values) + "]"


class LocalEmbedder:
    def __init__(self, model, version):
        self.model = model
        self.version = version

    @classmethod
    def load(cls, path):
        import torch
        from sentence_transformers import SentenceTransformer
        torch.set_num_threads(1)
        root = Path(path)
        weights = root / "model.safetensors"
        if not weights.is_file():
            raise ValueError("Local embedding weights unavailable")
        signature = hashlib.sha256()
        for name in ("config.json", "modules.json", "tokenizer.json"):
            if not (root / name).is_file():
                raise ValueError("Local embedding metadata unavailable")
        files = sorted(file for file in root.rglob("*") if file.is_file() and ".cache" not in file.parts)
        for file in files:
            signature.update(file.relative_to(root).as_posix().encode("utf-8"))
            with file.open("rb") as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    signature.update(chunk)
        model = SentenceTransformer(path, local_files_only=True, device="cpu", trust_remote_code=False)
        if model.get_sentence_embedding_dimension() != 384:
            raise ValueError("Unexpected embedding dimension")
        probe = model.encode("synthetic warmup", normalize_embeddings=True).tolist()
        vector_literal(probe)
        return cls(model, EMBEDDING_VERSION + ":" + signature.hexdigest()[:32])

    def encode(self, value):
        return self.model.encode(value, normalize_embeddings=True).tolist()


async def lookup(connection, *, team_id, namespace, question, vector, threshold, embedding_version=EMBEDDING_VERSION):
    exact = digest(question)
    row = (await connection.execute(text("""
        SELECT sanitized_question,sanitized_response,1.0 AS similarity,true AS exact
        FROM semantic_cache WHERE team_id=:team AND namespace_hash=:namespace
          AND exact_hash=:exact AND expires_at>now()
    """), {"team":team_id, "namespace":namespace, "exact":exact})).mappings().one_or_none()
    if row:
        return row
    rows = (await connection.execute(text("""
        SELECT sanitized_question,sanitized_response,1-(embedding <=> CAST(:vector AS vector)) AS similarity,
               false AS exact
        FROM semantic_cache WHERE team_id=:team AND namespace_hash=:namespace AND expires_at>now()
          AND embedding_version=:version
        ORDER BY embedding <=> CAST(:vector AS vector) LIMIT 10
    """), {"team":team_id, "namespace":namespace, "vector":vector_literal(vector),
            "version":embedding_version})).mappings().all()
    for row in rows:
        if row["similarity"] >= threshold and eligible({"temperature":0,"messages":[{"role":"user", "content":row["sanitized_question"]}]},
                                                        privacy_found=False, chaos=None):
            return row
    return None


async def store(connection, *, team_id, namespace, question, response, vector, ttl_seconds,
                embedding_version=EMBEDDING_VERSION):
    await connection.execute(text("""
        INSERT INTO semantic_cache(id,team_id,namespace_hash,exact_hash,sanitized_question,
                                   sanitized_response,embedding,embedding_version,expires_at)
        VALUES (:id,:team,:namespace,:exact,:question,CAST(:response AS json),CAST(:vector AS vector),:version,
                now()+CAST(:ttl AS integer)*interval '1 second')
        ON CONFLICT(team_id,namespace_hash,exact_hash) DO UPDATE
        SET sanitized_response=EXCLUDED.sanitized_response,embedding=EXCLUDED.embedding,
            embedding_version=EXCLUDED.embedding_version,expires_at=EXCLUDED.expires_at,created_at=now()
    """), {"id":uuid4(), "team":team_id, "namespace":namespace, "exact":digest(question),
            "question":question, "response":json.dumps(response), "vector":vector_literal(vector),
            "version":embedding_version, "ttl":ttl_seconds})
