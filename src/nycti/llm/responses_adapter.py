"""OpenAI Responses wire format: chat-shaped history in, ParsedTurn out."""
from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from typing import Any

from nycti.llm.provider_policy import is_gpt61_reasoning_model
from nycti.llm.tool_calls import LLMToolCall
from nycti.llm.types import ParsedTurn

RESPONSES_OUTPUT_ITEMS_KEY = "responses_output_items"
MISSING_FUNCTION_OUTPUT = "Tool execution did not produce a result. Continue from the other available context."


def should_use_responses_api(*, provider_name: str, model: str) -> bool:
    normalized = model.casefold()
    return provider_name == "openai" and (normalized.startswith("gpt-5.6") or is_gpt61_reasoning_model(normalized))


def build_responses_request(
    *, model: str, messages: list[dict[str, object]], max_tokens: int, temperature: float,
    reasoning_effort: str, tools: list[dict[str, object]] | None, service_tier: str | None = None,
) -> dict[str, object]:
    instructions = "\n\n".join(
        content.strip() for message in messages
        if message.get("role") in {"system", "developer"}
        and isinstance((content := message.get("content")), str) and content.strip()
    )
    converted_tools = [
        {"type": "function", "name": name, "description": str(function.get("description") or ""),
         "parameters": function.get("parameters") or {"type": "object"}, "strict": bool(function.get("strict", False))}
        for tool in tools or []
        if tool.get("type") == "function" and isinstance((function := tool.get("function")), dict)
        and (name := str(function.get("name") or ""))
    ]
    response_input = _responses_input(messages)
    if instructions:
        response_input.insert(0, {"role": "developer", "content": [{
            "type": "input_text", "text": instructions, "prompt_cache_breakpoint": {"mode": "explicit"},
        }]})
    stable_prefix = json.dumps({"instructions": instructions, "model": model, "tools": converted_tools},
                               ensure_ascii=True, separators=(",", ":"), sort_keys=True)
    request: dict[str, object] = {
        "model": model, "input": response_input, "include": ["reasoning.encrypted_content"],
        "max_output_tokens": max_tokens,
        "prompt_cache_key": f"nycti-agent-{hashlib.sha256(stable_prefix.encode('utf-8')).hexdigest()[:24]}",
        "store": False,
        # openai-python 1.x accepts new GPT-5.6 cache controls through extra_body. Implicit mode preserves
        # growing tool-loop prefixes; the explicit marker makes static instructions reusable across turns.
        "extra_body": {"prompt_cache_options": {"mode": "implicit", "ttl": "30m"}},
    }
    if service_tier:
        request["service_tier"] = service_tier
    if reasoning_effort:
        request["reasoning"] = {"effort": reasoning_effort}
    else:
        request["temperature"] = temperature
    if converted_tools:
        request["tools"] = converted_tools
        request["parallel_tool_calls"] = True
    return request


def parse_responses_turn(response: object, *, requested_model: str) -> ParsedTurn:
    status = str(_value(response, "status", "") or "")
    error = _value(response, "error")
    if status in {"failed", "cancelled"} or error is not None:
        raise RuntimeError(_response_error_message(status=status, error=error))
    tool_calls: list[LLMToolCall] = []
    reasoning: list[str] = []
    texts: list[str] = []
    refusals: list[str] = []
    output_items: list[dict[str, object]] = []
    for item in _value(response, "output", []) or []:
        if plain := _plain_dict(item):
            output_items.append(plain)
        kind = _text(item, "type")
        if kind == "function_call":
            call_id, name = _text(item, "call_id"), _text(item, "name")
            if call_id and name:
                tool_calls.append(LLMToolCall(id=call_id, name=name, arguments=_text(item, "arguments")))
        elif kind == "reasoning":
            reasoning += _text_parts(_value(item, "summary", [])) + _text_parts(_value(item, "content", []))
        elif kind == "message":
            for part in _value(item, "content", []) or []:
                part_type = _text(part, "type")
                if part_type in {"output_text", "text"}:
                    texts.append(_text(part, "text").strip())
                elif part_type == "refusal":
                    refusals.append(_text(part, "refusal").strip())
        elif kind == "refusal":
            refusals.append(_text(item, "refusal").strip())
    refusal = "\n\n".join(dict.fromkeys(part for part in refusals if part))
    text = _text(response, "output_text").strip() or "\n\n".join(part for part in texts if part).strip() or refusal
    details = _plain_dict(_value(response, "incomplete_details"))
    finish_reason = "tool_calls" if tool_calls else "stop"
    if status == "incomplete":
        reason = str(details.get("reason") or "").strip()
        finish_reason = "length" if reason == "max_output_tokens" else reason or "incomplete"
    usage = _value(response, "usage")
    prompt_tokens, completion_tokens = _count(usage, "input_tokens"), _count(usage, "output_tokens")
    return ParsedTurn(
        text=text, tool_calls=tool_calls, finish_reason=finish_reason,
        model=_text(response, "model") or requested_model,
        prompt_tokens=prompt_tokens, completion_tokens=completion_tokens,
        total_tokens=_count(usage, "total_tokens") or prompt_tokens + completion_tokens,
        reasoning_content="\n\n".join(reasoning),
        cached_prompt_tokens=_count(_value(usage, "input_tokens_details"), "cached_tokens"),
        reasoning_tokens=_count(_value(usage, "output_tokens_details"), "reasoning_tokens"),
        refusal=refusal, incomplete_details=details, response_output_items=output_items,
    )


def _responses_input(messages: list[dict[str, object]]) -> list[dict[str, object]]:
    result: list[dict[str, object]] = []
    pending: dict[str, None] = {}
    emitted: set[str] = set()

    def flush_missing_outputs() -> None:
        result.extend({"type": "function_call_output", "call_id": call_id, "output": MISSING_FUNCTION_OUTPUT}
                      for call_id in pending)
        pending.clear()

    def emit_call(call: dict[str, object] | None) -> None:
        call_id = str(call["call_id"]) if call else ""
        if call and call_id not in emitted:
            result.append(call)
            emitted.add(call_id)
            pending[call_id] = None

    for message in messages:
        role = str(message.get("role") or "")
        if role in {"system", "developer"}:
            continue
        if role == "tool":
            call_id = str(message.get("tool_call_id") or "")
            if call_id in pending:
                output = _string_content(message.get("content")) or MISSING_FUNCTION_OUTPUT
                result.append({"type": "function_call_output", "call_id": call_id, "output": output})
                pending.pop(call_id)
            continue
        flush_missing_outputs()
        if role == "assistant" and message.get(RESPONSES_OUTPUT_ITEMS_KEY):
            items = message.get(RESPONSES_OUTPUT_ITEMS_KEY)
            for item in items if isinstance(items, list) else []:
                item_type = str(item.get("type") or "") if isinstance(item, dict) else "function_call_output"
                # Output items are never inputs: replaying an output could attach it to the wrong call.
                if item_type == "function_call":
                    emit_call(_response_function_call(item))
                elif item_type != "function_call_output":
                    result.append(item)
        elif role == "assistant" and message.get("tool_calls"):
            if content := _string_content(message.get("content")):
                result.append({"role": "assistant", "content": content})
            for call in _assistant_function_calls(message.get("tool_calls")):
                emit_call(call)
        elif role in {"user", "assistant"}:
            result.append({"role": role, "content": _responses_content(message.get("content"))})
    flush_missing_outputs()
    return result


def _response_function_call(item: dict[str, object]) -> dict[str, object] | None:
    call_id, name = str(item.get("call_id") or "").strip(), str(item.get("name") or "").strip()
    if not call_id or not name:
        return None
    arguments = item.get("arguments")
    if not isinstance(arguments, str):
        arguments = json.dumps(arguments or {}, ensure_ascii=False, separators=(",", ":"))
    return {**item, "type": "function_call", "call_id": call_id, "name": name, "arguments": arguments}


def _assistant_function_calls(value: object) -> Iterator[dict[str, object]]:
    for item in value if isinstance(value, list) else []:
        function = item.get("function") if isinstance(item, dict) else None
        if not isinstance(function, dict):
            continue
        call_id, name = str(item.get("id") or ""), str(function.get("name") or "")
        if call_id and name:
            yield {"type": "function_call", "call_id": call_id, "name": name,
                   "arguments": str(function.get("arguments") or "")}


def _responses_content(value: object) -> object:
    if isinstance(value, str):
        return value
    if not isinstance(value, list):
        return _string_content(value)
    converted: list[dict[str, object]] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        if item.get("type") == "text":
            converted.append({"type": "input_text", "text": str(item.get("text") or "")})
        elif item.get("type") == "image_url":
            image = item.get("image_url")
            if isinstance(image, dict) and image.get("url"):
                converted.append({"type": "input_image", "image_url": str(image["url"]),
                                  "detail": str(image.get("detail") or "auto")})
    return converted


def _string_content(value: Any) -> str:
    return value.strip() if isinstance(value, str) else str(value or "").strip()


def _value(value: object, name: str, default: Any = None) -> Any:
    return value.get(name, default) if isinstance(value, dict) else getattr(value, name, default)


def _text(value: object, name: str) -> str:
    return str(_value(value, name, "") or "")


def _count(value: object, name: str) -> int:
    return int(_value(value, name, 0) or 0)


def _plain_dict(value: object) -> dict[str, object]:
    plain = _plain_value(value)
    return plain if isinstance(plain, dict) else {}


def _plain_value(value: object) -> object:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, dict):
        return {str(key): _plain_value(item) for key, item in value.items() if item is not None}
    if isinstance(value, (list, tuple)):
        return [_plain_value(item) for item in value]
    model_dump = getattr(value, "model_dump", None)
    if callable(model_dump):
        try:
            return model_dump(mode="json", exclude_none=True)
        except TypeError:
            return model_dump(exclude_none=True)
    values = getattr(value, "__dict__", None)
    if isinstance(values, dict):
        return {str(key): _plain_value(item) for key, item in values.items()
                if item is not None and not str(key).startswith("_")}
    return str(value)


def _text_parts(value: object) -> list[str]:
    if not isinstance(value, (list, tuple)):
        return []
    return [text for item in value if (text := _text(item, "text").strip())]


def _response_error_message(*, status: str, error: object) -> str:
    code, message = _text(error, "code").strip(), _text(error, "message").strip()
    if not message and error is not None:
        message = json.dumps(_plain_value(error), ensure_ascii=False, sort_keys=True, default=str)
    details = ": ".join(part for part in (code, message) if part)
    return f"Responses API failed ({status or 'error'})" + (f": {details}" if details else "")
