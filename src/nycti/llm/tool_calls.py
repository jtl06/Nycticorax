from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json

from nycti.llm.payloads import parse_json_object_payload


@dataclass(frozen=True, slots=True)
class LLMToolCall:
    id: str
    name: str
    arguments: str


def call_signature(call: LLMToolCall) -> tuple[str, str]:
    return call.name, argument_digest(call.arguments)


def argument_digest(arguments: str) -> str:
    """Stable identity for valid JSON; never fold an ambiguous rejected call into its correction."""
    payload = parse_json_object_payload(arguments, strict=True)
    value = arguments.strip() if payload is None else json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(value.encode("utf-8", errors="surrogatepass")).hexdigest()
