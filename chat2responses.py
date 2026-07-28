#!/usr/bin/env python3
"""A dependency-free Responses API to Chat Completions compatibility proxy."""

from __future__ import annotations

import argparse
import copy
import gzip
import hashlib
import json
import logging
import os
import re
import ssl
import sys
import time
import uuid
from dataclasses import dataclass, field
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, BinaryIO, Iterable, Iterator, Mapping
from urllib.error import HTTPError, URLError
from urllib.parse import SplitResult, urlsplit, urlunsplit
from urllib.request import (
    HTTPSHandler,
    ProxyHandler as UrlProxyHandler,
    Request,
    build_opener,
)


VERSION = "0.1.2"
LOGGER = logging.getLogger("chat2responses")
MAX_REQUEST_BYTES = 64 * 1024 * 1024
MAX_ERROR_BYTES = 4 * 1024 * 1024
CHAT_TOOL_NAME_LIMIT = 64
MODEL_ALIAS_PREFIX = "c2r-"

HOP_BY_HOP_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "proxy-connection",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
}

REBUILT_UPSTREAM_HEADERS = {
    "accept",
    "accept-encoding",
    "authorization",
    "content-encoding",
    "content-length",
    "content-type",
    "expect",
    "host",
}

PASSTHROUGH_FIELDS = {
    "frequency_penalty",
    "logit_bias",
    "logprobs",
    "metadata",
    "n",
    "presence_penalty",
    "seed",
    "service_tier",
    "stop",
    "temperature",
    "top_logprobs",
    "top_p",
    "user",
}

CONVERTED_OR_RESPONSES_ONLY_FIELDS = {
    "background",
    "client_metadata",
    "context_management",
    "conversation",
    "include",
    "input",
    "instructions",
    "max_output_tokens",
    "model",
    "previous_response_id",
    "prompt",
    "reasoning",
    "stream",
    "stream_options",
    "text",
    "tool_choice",
    "tools",
    "truncation",
}

STATEFUL_FIELDS = (
    "conversation",
    "previous_response_id",
    "prompt",
    "context_management",
)


class ConversionError(ValueError):
    pass


@dataclass(frozen=True)
class ProxyConfig:
    upstream: str
    listen: str = "127.0.0.1"
    port: int = 8765
    timeout: float = 600.0
    api_key_env: str = "CHAT2RESPONSES_API_KEY"
    headers_env: str = "CHAT2RESPONSES_HEADERS_JSON"
    api_key: str = ""
    extra_headers: Mapping[str, str] | None = None
    reasoning_mode: str = "auto"
    max_tokens_field: str = "auto"
    unknown_fields: str = "drop"
    stream_usage: bool = True
    split_think_tags: bool = True
    insecure: bool = False
    no_env_proxy: bool = False
    verbose: bool = False


@dataclass(frozen=True)
class ToolSpec:
    kind: str
    name: str
    namespace: str | None = None


@dataclass
class ToolContext:
    chat_tools: list[dict[str, Any]] = field(default_factory=list)
    by_chat_name: dict[str, ToolSpec] = field(default_factory=dict)
    namespace_names: dict[tuple[str, str], str] = field(default_factory=dict)
    _seen: set[str] = field(default_factory=set)

    def add(self, chat_name: str, spec: ToolSpec, tool: dict[str, Any]) -> None:
        if not chat_name or chat_name in self._seen:
            return
        self._seen.add(chat_name)
        self.by_chat_name[chat_name] = spec
        if spec.namespace:
            self.namespace_names[(spec.namespace, spec.name)] = chat_name
        self.chat_tools.append(tool)

    def chat_name(self, name: str, namespace: str | None = None) -> str:
        if namespace:
            return self.namespace_names.get(
                (namespace, name), flatten_tool_name(namespace, name)
            )
        return name


@dataclass
class ToolCallState:
    index: int
    call_id: str = ""
    name: str = ""
    arguments: str = ""


def json_bytes(value: Any) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")


def safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


def json_string(value: Any) -> str:
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def canonical_json(value: Any) -> str:
    return json.dumps(
        value, ensure_ascii=False, separators=(",", ":"), sort_keys=True
    )


def canonical_arguments(value: Any) -> str:
    if value is None:
        return "{}"
    if not isinstance(value, str):
        return canonical_json(value)
    try:
        return canonical_json(json.loads(value))
    except (TypeError, ValueError):
        return value


def compact_response_id(chat_id: Any) -> str:
    value = str(chat_id or "").strip()
    if not value:
        value = uuid.uuid4().hex
    return value if value.startswith("resp_") else f"resp_{value}"


def flatten_tool_name(namespace: str, name: str) -> str:
    full = f"{namespace}__{name}"
    if len(full.encode("utf-8")) <= CHAT_TOOL_NAME_LIMIT:
        return full
    digest = hashlib.sha256(full.encode("utf-8")).hexdigest()[:12]
    suffix = f"__{digest}"
    budget = CHAT_TOOL_NAME_LIMIT - len(suffix)
    prefix = ""
    for char in full:
        if len((prefix + char).encode("utf-8")) > budget:
            break
        prefix += char
    return prefix + suffix


def extract_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "".join(extract_text(part) for part in value)
    if isinstance(value, dict):
        for key in (
            "text",
            "content",
            "summary",
            "reasoning_content",
            "reasoning",
            "thinking",
        ):
            if key in value:
                text = extract_text(value[key])
                if text:
                    return text
    return ""


def split_leading_think(text: str) -> tuple[str, str] | None:
    match = re.match(r"^\s*<think>(.*?)</think>\s*", text, flags=re.I | re.S)
    if not match:
        return None
    return match.group(1).strip(), text[match.end() :]


def normalize_parameters(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {"type": "object", "properties": {}}
    result = copy.deepcopy(value)
    if result.get("type") != "object":
        result["type"] = "object"
    result.setdefault("properties", {})
    return result


def tool_name(tool: Mapping[str, Any]) -> str:
    function = tool.get("function")
    if isinstance(function, dict):
        return str(function.get("name") or "").strip()
    return str(tool.get("name") or "").strip()


def add_response_tool(context: ToolContext, raw_tool: Any) -> None:
    if isinstance(raw_tool, str):
        raw_tool = {"type": "custom", "name": raw_tool}
    if not isinstance(raw_tool, dict):
        return

    kind = str(raw_tool.get("type") or "").strip()
    if kind == "function":
        add_function_tool(context, raw_tool, None)
        return
    if kind == "custom":
        name = tool_name(raw_tool)
        if not name:
            return
        definition = canonical_json(raw_tool)
        description = f"Original Responses custom tool:\n```json\n{definition}\n```"
        context.add(
            name,
            ToolSpec("custom", name),
            {
                "type": "function",
                "function": {
                    "name": name,
                    "description": description,
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "input": {
                                "type": "string",
                                "description": "Raw input for the original custom tool.",
                            }
                        },
                        "required": ["input"],
                    },
                },
            },
        )
        return
    if kind == "tool_search":
        name = "tool_search"
        context.add(
            name,
            ToolSpec("tool_search", name),
            {
                "type": "function",
                "function": {
                    "name": name,
                    "description": "Search and load tools available to Codex.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "query": {"type": "string"},
                            "limit": {"type": "integer"},
                        },
                        "required": ["query"],
                    },
                },
            },
        )
        return
    if kind == "namespace":
        namespace = str(raw_tool.get("name") or "").strip()
        children = raw_tool.get("tools", raw_tool.get("children", []))
        if namespace and isinstance(children, list):
            for child in children:
                if isinstance(child, dict) and child.get("type") == "function":
                    add_function_tool(context, child, namespace)


def add_function_tool(
    context: ToolContext, raw_tool: Mapping[str, Any], namespace: str | None
) -> None:
    name = tool_name(raw_tool)
    if not name:
        return
    chat_name = flatten_tool_name(namespace, name) if namespace else name
    nested = raw_tool.get("function")
    function = copy.deepcopy(nested) if isinstance(nested, dict) else {}
    function["name"] = chat_name
    if "description" not in function and "description" in raw_tool:
        function["description"] = raw_tool["description"]
    function["parameters"] = normalize_parameters(
        function.get("parameters", raw_tool.get("parameters"))
    )
    if "strict" not in function and "strict" in raw_tool:
        function["strict"] = raw_tool["strict"]
    context.add(
        chat_name,
        ToolSpec("namespace" if namespace else "function", name, namespace),
        {"type": "function", "function": function},
    )


def walk_dynamic_tools(value: Any, context: ToolContext) -> None:
    if isinstance(value, list):
        for item in value:
            walk_dynamic_tools(item, context)
    elif isinstance(value, dict):
        if value.get("type") == "tool_search_output":
            tools = value.get("tools")
            if isinstance(tools, list):
                for tool in tools:
                    add_response_tool(context, tool)
        for child in value.values():
            walk_dynamic_tools(child, context)


def build_tool_context(body: Mapping[str, Any]) -> ToolContext:
    context = ToolContext()
    tools = body.get("tools")
    if isinstance(tools, list):
        for tool in tools:
            add_response_tool(context, tool)
    walk_dynamic_tools(body.get("input"), context)
    return context


def response_content_to_chat(content: Any) -> Any:
    if content is None or isinstance(content, str):
        return content if content is not None else ""
    if not isinstance(content, list):
        return content

    parts: list[Any] = []
    only_text = True
    for part in content:
        if not isinstance(part, dict):
            only_text = False
            parts.append(part)
            continue
        kind = str(part.get("type") or "")
        if kind in {"input_text", "output_text", "text"}:
            parts.append({"type": "text", "text": str(part.get("text") or "")})
        elif kind == "refusal":
            parts.append({"type": "text", "text": str(part.get("refusal") or "")})
        elif kind == "input_image":
            only_text = False
            image = part.get("image_url", part.get("url", ""))
            if isinstance(image, str):
                image = {"url": image}
                if "detail" in part:
                    image["detail"] = part["detail"]
            parts.append({"type": "image_url", "image_url": image})
        elif kind == "input_file":
            only_text = False
            file_value = part.get("file")
            if not isinstance(file_value, dict):
                file_value = {
                    key: part[key]
                    for key in ("file_id", "file_data", "filename")
                    if key in part
                }
            parts.append({"type": "file", "file": file_value})
        elif kind == "input_audio":
            only_text = False
            parts.append({"type": "input_audio", "input_audio": part.get("input_audio", {})})

    if only_text:
        return "".join(str(part.get("text") or "") for part in parts if isinstance(part, dict))
    return parts


def response_role_to_chat(role: Any) -> str:
    value = str(role or "user")
    if value in {"system", "developer"}:
        return "system"
    if value == "assistant":
        return "assistant"
    if value == "tool":
        return "tool"
    return "user"


def response_item_reasoning(item: Mapping[str, Any]) -> str:
    for key in ("reasoning_content", "reasoning", "thinking"):
        text = extract_text(item.get(key))
        if text:
            return text
    if item.get("type") == "reasoning":
        return extract_text(item.get("summary")) or extract_text(item.get("content"))
    return ""


def tool_call_from_response_item(
    item: Mapping[str, Any], context: ToolContext
) -> dict[str, Any]:
    kind = str(item.get("type") or "")
    call_id = str(item.get("call_id") or item.get("id") or "").strip()
    name = str(item.get("name") or "").strip()
    namespace = str(item.get("namespace") or "").strip() or None
    if kind == "custom_tool_call":
        arguments = canonical_json({"input": item.get("input", "")})
    elif kind == "tool_search_call":
        name = "tool_search"
        arguments = canonical_arguments(item.get("arguments"))
    else:
        name = context.chat_name(name, namespace)
        arguments = canonical_arguments(item.get("arguments"))
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": arguments},
    }


def tool_output_content(item: Mapping[str, Any]) -> str:
    output = item.get("output", "")
    if isinstance(output, str):
        try:
            return canonical_json(json.loads(output))
        except (TypeError, ValueError):
            return output
    return canonical_json(output)


def input_to_messages(body: Mapping[str, Any], context: ToolContext) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = []
    instructions = extract_text(body.get("instructions"))
    if instructions:
        messages.append({"role": "system", "content": instructions})

    raw_input = body.get("input", [])
    if isinstance(raw_input, str):
        return collapse_system_messages(messages + [{"role": "user", "content": raw_input}])
    items = raw_input if isinstance(raw_input, list) else [raw_input]
    pending_calls: list[dict[str, Any]] = []
    pending_reasoning = ""
    last_assistant: int | None = None

    def append_reasoning(value: str) -> None:
        nonlocal pending_reasoning
        value = value.strip()
        if value and value not in pending_reasoning:
            pending_reasoning = (
                f"{pending_reasoning}\n\n{value}" if pending_reasoning else value
            )

    def attach_pending(message: dict[str, Any]) -> None:
        nonlocal pending_reasoning
        if pending_reasoning:
            existing = extract_text(message.get("reasoning_content"))
            message["reasoning_content"] = (
                f"{existing}\n\n{pending_reasoning}" if existing else pending_reasoning
            )
            pending_reasoning = ""

    def attach_pending_backwards() -> None:
        nonlocal pending_reasoning
        if pending_reasoning and last_assistant is not None:
            message = messages[last_assistant]
            existing = extract_text(message.get("reasoning_content"))
            message["reasoning_content"] = (
                f"{existing}\n\n{pending_reasoning}" if existing else pending_reasoning
            )
        pending_reasoning = ""

    def flush_calls() -> None:
        nonlocal pending_calls, last_assistant
        if not pending_calls:
            return
        message: dict[str, Any] = {
            "role": "assistant",
            "content": None,
            "tool_calls": pending_calls,
        }
        attach_pending(message)
        messages.append(message)
        last_assistant = len(messages) - 1
        pending_calls = []

    for raw_item in items:
        if not isinstance(raw_item, dict):
            continue
        kind = str(raw_item.get("type") or "message")
        if kind == "reasoning":
            append_reasoning(response_item_reasoning(raw_item))
            continue
        if kind in {"function_call", "custom_tool_call", "tool_search_call"}:
            append_reasoning(response_item_reasoning(raw_item))
            pending_calls.append(tool_call_from_response_item(raw_item, context))
            continue
        if kind in {
            "function_call_output",
            "custom_tool_call_output",
            "tool_search_output",
        }:
            flush_calls()
            call_id = str(raw_item.get("call_id") or raw_item.get("id") or "")
            content = (
                canonical_json(raw_item)
                if kind == "tool_search_output"
                else tool_output_content(raw_item)
            )
            messages.append({"role": "tool", "tool_call_id": call_id, "content": content})
            continue

        if (
            kind not in {"input_text", "input_image", "input_file", "input_audio"}
            and "role" not in raw_item
            and "content" not in raw_item
        ):
            continue
        flush_calls()
        role = response_role_to_chat(raw_item.get("role"))
        content = response_content_to_chat(
            [raw_item]
            if kind in {"input_text", "input_image", "input_file", "input_audio"}
            else raw_item.get("content", "")
        )
        message = {"role": role, "content": content}
        if role == "assistant":
            append_reasoning(response_item_reasoning(raw_item))
            attach_pending(message)
            messages.append(message)
            last_assistant = len(messages) - 1
        else:
            attach_pending_backwards()
            messages.append(message)
            last_assistant = None if role != "tool" else last_assistant

    flush_calls()
    attach_pending_backwards()
    return collapse_system_messages(messages)


def collapse_system_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    system: list[str] = []
    rest: list[dict[str, Any]] = []
    for message in messages:
        if message.get("role") == "system" and isinstance(message.get("content"), str):
            if message["content"].strip():
                system.append(message["content"])
        else:
            rest.append(message)
    if system:
        rest.insert(0, {"role": "system", "content": "\n\n".join(system)})
    return rest


def map_tool_choice(value: Any, context: ToolContext) -> Any:
    if not isinstance(value, dict):
        return value
    kind = value.get("type")
    if kind == "function":
        name = context.chat_name(
            str(value.get("name") or ""), str(value.get("namespace") or "") or None
        )
    elif kind == "custom":
        name = str(value.get("name") or "")
    elif kind == "tool_search":
        name = "tool_search"
    else:
        return value
    return {"type": "function", "function": {"name": name}}


def map_text_format(value: Mapping[str, Any]) -> dict[str, Any]:
    kind = str(value.get("type") or "")
    if kind != "json_schema":
        return copy.deepcopy(dict(value))
    if isinstance(value.get("json_schema"), dict):
        return copy.deepcopy(dict(value))
    schema = {
        key: copy.deepcopy(value[key])
        for key in ("name", "description", "schema", "strict")
        if key in value
    }
    return {"type": "json_schema", "json_schema": schema}


def is_openai_reasoning_model(model: str) -> bool:
    value = model.lower()
    return value.startswith(("o1", "o3", "o4", "gpt-5"))


def apply_reasoning(body: Mapping[str, Any], result: dict[str, Any], config: ProxyConfig) -> None:
    if "reasoning" not in body:
        return
    reasoning = body.get("reasoning")
    mode = config.reasoning_mode
    if mode == "auto":
        mode = "effort" if is_openai_reasoning_model(str(body.get("model") or "")) else "drop"
    if mode == "drop":
        return
    if mode in {"object", "passthrough"}:
        result["reasoning"] = copy.deepcopy(reasoning)
        return
    effort = reasoning.get("effort") if isinstance(reasoning, dict) else None
    if mode == "effort" and effort is not None:
        result["reasoning_effort"] = effort
    elif mode == "enable_thinking":
        result["enable_thinking"] = str(effort or "").lower() not in {
            "none",
            "off",
            "disabled",
        }


def convert_request(
    body: Mapping[str, Any], config: ProxyConfig
) -> tuple[dict[str, Any], ToolContext, list[str]]:
    if not isinstance(body, Mapping):
        raise ConversionError("request body must be a JSON object")
    if not str(body.get("model") or "").strip():
        raise ConversionError("model is required")
    unsupported = [name for name in STATEFUL_FIELDS if body.get(name) not in (None, "", [], {})]
    if unsupported:
        raise ConversionError(
            "stateful Responses fields have no Chat Completions equivalent: "
            + ", ".join(unsupported)
        )

    context = build_tool_context(body)
    # Codex 0.145 对 gpt-5.6 家族走服务端注入模式，不在请求里带 tools/instructions。
    # 模型名加 c2r- 前缀可避开该家族判定；转发前剥掉前缀，上游仍收到原始模型名。
    model_name = str(body["model"])
    if model_name.startswith(MODEL_ALIAS_PREFIX):
        model_name = model_name[len(MODEL_ALIAS_PREFIX):]
    result: dict[str, Any] = {
        "model": model_name,
        "messages": input_to_messages(body, context),
        "stream": bool(body.get("stream", False)),
    }

    if "max_output_tokens" in body:
        field_name = config.max_tokens_field
        if field_name == "auto":
            field_name = (
                "max_completion_tokens"
                if is_openai_reasoning_model(str(body.get("model") or ""))
                else "max_tokens"
            )
        result[field_name] = body["max_output_tokens"]
    for field_name in ("max_tokens", "max_completion_tokens"):
        if field_name in body:
            result[field_name] = body[field_name]

    for field_name in PASSTHROUGH_FIELDS:
        if field_name in body:
            result[field_name] = copy.deepcopy(body[field_name])

    if context.chat_tools:
        result["tools"] = context.chat_tools
        if "tool_choice" in body:
            result["tool_choice"] = map_tool_choice(body["tool_choice"], context)
        if "parallel_tool_calls" in body:
            result["parallel_tool_calls"] = body["parallel_tool_calls"]

    text_controls = body.get("text")
    if isinstance(text_controls, dict):
        if isinstance(text_controls.get("format"), dict):
            result["response_format"] = map_text_format(text_controls["format"])
        if text_controls.get("verbosity") is not None:
            result["verbosity"] = text_controls["verbosity"]

    apply_reasoning(body, result, config)

    stream_options = body.get("stream_options")
    if isinstance(stream_options, dict):
        result["stream_options"] = copy.deepcopy(stream_options)
    if result["stream"] and config.stream_usage:
        result.setdefault("stream_options", {})["include_usage"] = True

    dropped: list[str] = []
    known = PASSTHROUGH_FIELDS | CONVERTED_OR_RESPONSES_ONLY_FIELDS | {
        "max_tokens",
        "max_completion_tokens",
        "parallel_tool_calls",
    }
    for key, value in body.items():
        if key in known:
            continue
        if config.unknown_fields == "pass":
            result[key] = copy.deepcopy(value)
        else:
            dropped.append(key)
    return result, context, sorted(dropped)


def chat_usage_to_responses(value: Any) -> dict[str, Any]:
    usage = value if isinstance(value, dict) else {}
    input_tokens = safe_int(usage.get("prompt_tokens", usage.get("input_tokens", 0)))
    output_tokens = safe_int(
        usage.get("completion_tokens", usage.get("output_tokens", 0))
    )
    total_tokens = safe_int(usage.get("total_tokens"), input_tokens + output_tokens)
    prompt_details = usage.get("prompt_tokens_details", usage.get("input_tokens_details", {}))
    completion_details = usage.get(
        "completion_tokens_details", usage.get("output_tokens_details", {})
    )
    if not isinstance(prompt_details, dict):
        prompt_details = {}
    if not isinstance(completion_details, dict):
        completion_details = {}
    cached_tokens = prompt_details.get("cached_tokens")
    if cached_tokens is None:
        cached_tokens = usage.get(
            "cache_read_input_tokens",
            usage.get(
                "prompt_cache_hit_tokens",
                usage.get("cached_input_tokens", 0),
            ),
        )
    result: dict[str, Any] = {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": total_tokens,
        "input_tokens_details": {
            "cached_tokens": safe_int(cached_tokens),
            "cache_write_tokens": safe_int(
                prompt_details.get(
                    "cache_write_tokens", usage.get("cache_creation_input_tokens", 0)
                )
            ),
        },
        "output_tokens_details": {
            **completion_details,
            "reasoning_tokens": safe_int(completion_details.get("reasoning_tokens", 0)),
        },
    }
    return result


def chat_reasoning(message: Mapping[str, Any]) -> str:
    for key in ("reasoning_content", "reasoning", "reasoning_text", "thinking"):
        text = extract_text(message.get(key))
        if text:
            return text
    content = message.get("content")
    if isinstance(content, str):
        split = split_leading_think(content)
        if split:
            return split[0]
    return ""


def chat_message_text(message: Mapping[str, Any]) -> str:
    content = message.get("content")
    if isinstance(content, str):
        split = split_leading_think(content)
        return split[1] if split else content
    if isinstance(content, list):
        text: list[str] = []
        for part in content:
            if isinstance(part, str):
                text.append(part)
            elif isinstance(part, dict):
                if part.get("type") == "refusal":
                    text.append(str(part.get("refusal") or ""))
                else:
                    text.append(str(part.get("text") or ""))
        return "".join(text)
    return str(message.get("refusal") or "")


def custom_tool_input(arguments: str) -> str:
    try:
        parsed = json.loads(arguments)
    except (TypeError, ValueError):
        return arguments
    if isinstance(parsed, dict) and "input" in parsed:
        value = parsed["input"]
        return value if isinstance(value, str) else json_string(value)
    return arguments


def response_tool_item(
    call_id: str,
    name: str,
    arguments: str,
    status: str,
    context: ToolContext,
    reasoning: str = "",
) -> dict[str, Any]:
    spec = context.by_chat_name.get(name)
    call_id = call_id or f"call_{uuid.uuid4().hex[:12]}"
    if spec and spec.kind == "custom":
        item: dict[str, Any] = {
            "id": f"ctc_{call_id}",
            "type": "custom_tool_call",
            "status": status,
            "call_id": call_id,
            "name": spec.name,
            "input": custom_tool_input(arguments),
        }
    elif spec and spec.kind == "tool_search":
        try:
            parsed_arguments = json.loads(arguments)
        except (TypeError, ValueError):
            parsed_arguments = {"query": arguments}
        item = {
            "type": "tool_search_call",
            "status": status,
            "call_id": call_id,
            "execution": "client",
            "arguments": parsed_arguments,
        }
    else:
        item = {
            "id": f"fc_{call_id}",
            "type": "function_call",
            "status": status,
            "call_id": call_id,
            "name": spec.name if spec else name,
            "arguments": canonical_arguments(arguments),
        }
        if spec and spec.namespace:
            item["namespace"] = spec.namespace
    if reasoning:
        item["reasoning_content"] = reasoning
    return item


def chat_response_to_responses(
    body: Mapping[str, Any], context: ToolContext
) -> dict[str, Any]:
    choices = body.get("choices")
    if not isinstance(choices, list) or not choices:
        raise ConversionError("upstream Chat Completions response has no choices")
    choice = choices[0]
    if not isinstance(choice, dict) or not isinstance(choice.get("message"), dict):
        raise ConversionError("upstream Chat Completions response has no message")
    message = choice["message"]
    finish_reason = str(choice.get("finish_reason") or "")
    response_id = compact_response_id(body.get("id"))
    status = "incomplete" if finish_reason in {"length", "content_filter"} else "completed"
    output: list[dict[str, Any]] = []
    reasoning = chat_reasoning(message)
    if reasoning:
        output.append(
            {
                "id": f"rs_{response_id}",
                "type": "reasoning",
                "summary": [{"type": "summary_text", "text": reasoning}],
            }
        )
    text = chat_message_text(message)
    if text:
        output.append(
            {
                "id": f"{response_id}_msg",
                "type": "message",
                "status": status,
                "role": "assistant",
                "content": [
                    {"type": "output_text", "text": text, "annotations": []}
                ],
            }
        )
    tool_calls = message.get("tool_calls")
    if isinstance(tool_calls, list):
        for index, tool_call in enumerate(tool_calls):
            if not isinstance(tool_call, dict):
                continue
            function = tool_call.get("function")
            if not isinstance(function, dict) or not str(function.get("name") or ""):
                continue
            output.append(
                response_tool_item(
                    str(tool_call.get("id") or f"call_{index}"),
                    str(function.get("name") or ""),
                    json_string(function.get("arguments") or {}),
                    status,
                    context,
                    reasoning,
                )
            )
    elif isinstance(message.get("function_call"), dict):
        function = message["function_call"]
        name = str(function.get("name") or "")
        if name:
            output.append(
                response_tool_item(
                    str(function.get("id") or "call_0"),
                    name,
                    json_string(function.get("arguments") or {}),
                    status,
                    context,
                    reasoning,
                )
            )
    response: dict[str, Any] = {
        "id": response_id,
        "object": "response",
        "created_at": safe_int(body.get("created"), int(time.time())),
        "status": status,
        "model": str(body.get("model") or ""),
        "output": output,
        "usage": chat_usage_to_responses(body.get("usage")),
    }
    if status == "incomplete":
        response["incomplete_details"] = {
            "reason": "content_filter"
            if finish_reason == "content_filter"
            else "max_output_tokens"
        }
    return response


def normalize_error(value: Any, default_message: str = "Upstream error") -> dict[str, Any]:
    if isinstance(value, str):
        return {
            "error": {
                "message": value,
                "type": "upstream_error",
                "code": None,
                "param": None,
            }
        }
    source = value.get("error", value) if isinstance(value, dict) else {}
    if not isinstance(source, dict):
        source = {}
    base = source.get("base_resp")
    if not isinstance(base, dict):
        base = {}
    message = (
        source.get("message")
        or source.get("detail")
        or source.get("status_msg")
        or base.get("status_msg")
        or default_message
    )
    return {
        "error": {
            "message": str(message),
            "type": str(source.get("type") or "upstream_error"),
            "code": source.get("code", base.get("status_code")),
            "param": source.get("param"),
        }
    }


def sse_event(event_type: str, payload: Mapping[str, Any]) -> bytes:
    return b"event: " + event_type.encode("ascii") + b"\n" + b"data: " + json_bytes(payload) + b"\n\n"


class LeadingThinkSplitter:
    def __init__(self, enabled: bool) -> None:
        self.enabled = enabled
        self.mode = "detect" if enabled else "text"
        self.buffer = ""

    def feed(self, delta: str) -> tuple[str, str]:
        if not delta:
            return "", ""
        if self.mode == "text":
            return "", delta
        self.buffer += delta
        stripped = self.buffer.lstrip()
        lower = stripped.lower()
        if self.mode == "detect":
            marker = "<think>"
            if marker.startswith(lower) and len(lower) < len(marker):
                return "", ""
            if lower.startswith(marker):
                start = len(self.buffer) - len(stripped) + len(marker)
                self.buffer = self.buffer[start:]
                self.mode = "reasoning"
            else:
                text, self.buffer, self.mode = self.buffer, "", "text"
                return "", text
        if self.mode == "reasoning":
            match = re.search(r"</think>", self.buffer, flags=re.I)
            if not match:
                return "", ""
            reasoning = self.buffer[: match.start()].strip()
            text = self.buffer[match.end() :].lstrip("\r\n")
            self.buffer = ""
            self.mode = "text"
            return reasoning, text
        return "", ""

    def finish(self) -> tuple[str, str]:
        if not self.buffer:
            return "", ""
        value, self.buffer = self.buffer, ""
        if self.mode == "reasoning":
            return value.strip(), ""
        self.mode = "text"
        return "", value


class ChatStreamState:
    def __init__(self, model: str, context: ToolContext, split_think_tags: bool) -> None:
        self.response_id = compact_response_id(None)
        self.model = model
        self.created_at = int(time.time())
        self.context = context
        self.usage = chat_usage_to_responses(None)
        self.started = False
        self.finalized = False
        self.failed = False
        self.finish_reason = ""
        self.next_output_index = 0
        self.output_items: list[tuple[int, dict[str, Any]]] = []
        self.text_index: int | None = None
        self.text_id = ""
        self.text = ""
        self.text_done = False
        self.reasoning_index: int | None = None
        self.reasoning_id = ""
        self.reasoning = ""
        self.reasoning_done = False
        self.tools: dict[int, ToolCallState] = {}
        self.think_splitter = LeadingThinkSplitter(split_think_tags)
        self.final_response: dict[str, Any] | None = None

    def _next_index(self) -> int:
        value = self.next_output_index
        self.next_output_index += 1
        return value

    def _base_response(
        self,
        status: str,
        output: list[dict[str, Any]],
        *,
        error: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        result: dict[str, Any] = {
            "id": self.response_id,
            "object": "response",
            "created_at": self.created_at,
            "status": status,
            "model": self.model,
            "output": output,
        }
        if status not in {"in_progress", "queued"}:
            result["usage"] = self.usage
        if error is not None:
            result["error"] = error
        return result

    def ensure_started(self) -> list[bytes]:
        if self.started:
            return []
        self.started = True
        response = self._base_response("in_progress", [])
        return [
            sse_event("response.created", {"type": "response.created", "response": response}),
            sse_event(
                "response.in_progress",
                {"type": "response.in_progress", "response": response},
            ),
        ]

    def _push_reasoning(self, delta: str) -> list[bytes]:
        if not delta:
            return []
        events: list[bytes] = []
        if self.reasoning_index is None:
            self.reasoning_index = self._next_index()
            self.reasoning_id = f"rs_{self.response_id}"
            item = {
                "id": self.reasoning_id,
                "type": "reasoning",
                "status": "in_progress",
                "summary": [],
            }
            events.append(
                sse_event(
                    "response.output_item.added",
                    {
                        "type": "response.output_item.added",
                        "output_index": self.reasoning_index,
                        "item": item,
                    },
                )
            )
            events.append(
                sse_event(
                    "response.reasoning_summary_part.added",
                    {
                        "type": "response.reasoning_summary_part.added",
                        "item_id": self.reasoning_id,
                        "output_index": self.reasoning_index,
                        "summary_index": 0,
                        "part": {"type": "summary_text", "text": ""},
                    },
                )
            )
        self.reasoning += delta
        events.append(
            sse_event(
                "response.reasoning_summary_text.delta",
                {
                    "type": "response.reasoning_summary_text.delta",
                    "item_id": self.reasoning_id,
                    "output_index": self.reasoning_index,
                    "summary_index": 0,
                    "delta": delta,
                },
            )
        )
        return events

    def _close_reasoning(self) -> list[bytes]:
        if self.reasoning_index is None or self.reasoning_done:
            return []
        self.reasoning_done = True
        item = {
            "id": self.reasoning_id,
            "type": "reasoning",
            "summary": [{"type": "summary_text", "text": self.reasoning}],
        }
        self.output_items.append((self.reasoning_index, item))
        return [
            sse_event(
                "response.reasoning_summary_text.done",
                {
                    "type": "response.reasoning_summary_text.done",
                    "item_id": self.reasoning_id,
                    "output_index": self.reasoning_index,
                    "summary_index": 0,
                    "text": self.reasoning,
                },
            ),
            sse_event(
                "response.reasoning_summary_part.done",
                {
                    "type": "response.reasoning_summary_part.done",
                    "item_id": self.reasoning_id,
                    "output_index": self.reasoning_index,
                    "summary_index": 0,
                    "part": {"type": "summary_text", "text": self.reasoning},
                },
            ),
            sse_event(
                "response.output_item.done",
                {
                    "type": "response.output_item.done",
                    "output_index": self.reasoning_index,
                    "item": item,
                },
            ),
        ]

    def _push_text(self, delta: str) -> list[bytes]:
        if not delta:
            return []
        events = self._close_reasoning()
        if self.text_index is None:
            self.text_index = self._next_index()
            self.text_id = f"{self.response_id}_msg"
            item = {
                "id": self.text_id,
                "type": "message",
                "status": "in_progress",
                "role": "assistant",
                "content": [],
            }
            events.append(
                sse_event(
                    "response.output_item.added",
                    {
                        "type": "response.output_item.added",
                        "output_index": self.text_index,
                        "item": item,
                    },
                )
            )
            events.append(
                sse_event(
                    "response.content_part.added",
                    {
                        "type": "response.content_part.added",
                        "item_id": self.text_id,
                        "output_index": self.text_index,
                        "content_index": 0,
                        "part": {"type": "output_text", "text": "", "annotations": []},
                    },
                )
            )
        self.text += delta
        events.append(
            sse_event(
                "response.output_text.delta",
                {
                    "type": "response.output_text.delta",
                    "item_id": self.text_id,
                    "output_index": self.text_index,
                    "content_index": 0,
                    "delta": delta,
                },
            )
        )
        return events

    def _close_text(self, status: str) -> list[bytes]:
        if self.text_index is None or self.text_done:
            return []
        self.text_done = True
        item = {
            "id": self.text_id,
            "type": "message",
            "status": status,
            "role": "assistant",
            "content": [
                {"type": "output_text", "text": self.text, "annotations": []}
            ],
        }
        self.output_items.append((self.text_index, item))
        return [
            sse_event(
                "response.output_text.done",
                {
                    "type": "response.output_text.done",
                    "item_id": self.text_id,
                    "output_index": self.text_index,
                    "content_index": 0,
                    "text": self.text,
                },
            ),
            sse_event(
                "response.content_part.done",
                {
                    "type": "response.content_part.done",
                    "item_id": self.text_id,
                    "output_index": self.text_index,
                    "content_index": 0,
                    "part": {
                        "type": "output_text",
                        "text": self.text,
                        "annotations": [],
                    },
                },
            ),
            sse_event(
                "response.output_item.done",
                {
                    "type": "response.output_item.done",
                    "output_index": self.text_index,
                    "item": item,
                },
            ),
        ]

    def _feed_content(self, delta: str) -> list[bytes]:
        reasoning, text = self.think_splitter.feed(delta)
        events = self._push_reasoning(reasoning)
        if text:
            events.extend(self._push_text(text))
        return events

    def _flush_think(self) -> list[bytes]:
        reasoning, text = self.think_splitter.finish()
        events = self._push_reasoning(reasoning)
        if text:
            events.extend(self._push_text(text))
        return events

    def _append_tool(self, raw: Mapping[str, Any]) -> None:
        index = safe_int(raw.get("index", 0))
        state = self.tools.setdefault(index, ToolCallState(index))
        call_id = str(raw.get("id") or "")
        if call_id:
            state.call_id = call_id
        function = raw.get("function")
        if isinstance(function, dict):
            name = str(function.get("name") or "")
            if name:
                state.name = name
            arguments = function.get("arguments")
            if arguments is not None:
                state.arguments += (
                    arguments if isinstance(arguments, str) else json_string(arguments)
                )

    def feed(self, chunk: Mapping[str, Any]) -> list[bytes]:
        if self.finalized or self.failed:
            return []
        if chunk.get("id"):
            self.response_id = compact_response_id(chunk["id"])
        if chunk.get("model"):
            self.model = str(chunk["model"])
        if chunk.get("created"):
            self.created_at = safe_int(chunk["created"], self.created_at)
        if isinstance(chunk.get("usage"), dict):
            self.usage = chat_usage_to_responses(chunk["usage"])
        events = self.ensure_started()
        choices = chunk.get("choices")
        if not isinstance(choices, list):
            return events
        for choice in choices:
            if not isinstance(choice, dict) or safe_int(choice.get("index", 0)) != 0:
                continue
            delta = choice.get("delta")
            if isinstance(delta, dict):
                reasoning = ""
                for key in ("reasoning_content", "reasoning", "reasoning_text", "thinking"):
                    reasoning = extract_text(delta.get(key))
                    if reasoning:
                        break
                if reasoning:
                    events.extend(self._push_reasoning(reasoning))
                content = delta.get("content")
                if isinstance(content, str):
                    events.extend(self._feed_content(content))
                elif isinstance(content, list):
                    events.extend(self._feed_content(extract_text(content)))
                tool_calls = delta.get("tool_calls")
                if isinstance(tool_calls, list):
                    events.extend(self._flush_think())
                    events.extend(self._close_reasoning())
                    for tool_call in tool_calls:
                        if isinstance(tool_call, dict):
                            self._append_tool(tool_call)
                elif isinstance(delta.get("function_call"), dict):
                    events.extend(self._flush_think())
                    events.extend(self._close_reasoning())
                    self._append_tool(
                        {
                            "index": 0,
                            "id": delta.get("function_call", {}).get("id", ""),
                            "function": delta["function_call"],
                        }
                    )
            if choice.get("finish_reason") is not None:
                self.finish_reason = str(choice["finish_reason"] or "")
        return events

    def _tool_events(self, status: str) -> list[bytes]:
        events: list[bytes] = []
        for index in sorted(self.tools):
            tool = self.tools[index]
            if not tool.name:
                LOGGER.warning("Skipping upstream tool call %s with no name", index)
                continue
            call_id = tool.call_id or f"call_{index}"
            output_index = self._next_index()
            item = response_tool_item(
                call_id,
                tool.name,
                tool.arguments or "{}",
                status,
                self.context,
                self.reasoning,
            )
            item_id = str(item.get("id") or call_id)
            added = copy.deepcopy(item)
            added["status"] = "in_progress"
            if added["type"] == "function_call":
                added["arguments"] = ""
            elif added["type"] == "custom_tool_call":
                added["input"] = ""
            events.append(
                sse_event(
                    "response.output_item.added",
                    {
                        "type": "response.output_item.added",
                        "output_index": output_index,
                        "item": added,
                    },
                )
            )
            if item["type"] == "custom_tool_call":
                input_value = str(item.get("input") or "")
                if input_value:
                    events.append(
                        sse_event(
                            "response.custom_tool_call_input.delta",
                            {
                                "type": "response.custom_tool_call_input.delta",
                                "item_id": item_id,
                                "call_id": call_id,
                                "output_index": output_index,
                                "delta": input_value,
                            },
                        )
                    )
                events.append(
                    sse_event(
                        "response.custom_tool_call_input.done",
                        {
                            "type": "response.custom_tool_call_input.done",
                            "item_id": item_id,
                            "call_id": call_id,
                            "output_index": output_index,
                            "input": input_value,
                        },
                    )
                )
            elif item["type"] == "function_call":
                arguments = str(item.get("arguments") or "{}")
                if arguments:
                    events.append(
                        sse_event(
                            "response.function_call_arguments.delta",
                            {
                                "type": "response.function_call_arguments.delta",
                                "item_id": item_id,
                                "output_index": output_index,
                                "delta": arguments,
                            },
                        )
                    )
                events.append(
                    sse_event(
                        "response.function_call_arguments.done",
                        {
                            "type": "response.function_call_arguments.done",
                            "item_id": item_id,
                            "output_index": output_index,
                            "arguments": arguments,
                        },
                    )
                )
            events.append(
                sse_event(
                    "response.output_item.done",
                    {
                        "type": "response.output_item.done",
                        "output_index": output_index,
                        "item": item,
                    },
                )
            )
            self.output_items.append((output_index, item))
        return events

    def has_output(self) -> bool:
        return bool(
            self.text
            or self.reasoning
            or self.think_splitter.buffer
            or self.tools
            or self.output_items
        )

    def finalize(self) -> list[bytes]:
        if self.finalized or self.failed:
            return []
        events = self.ensure_started()
        events.extend(self._flush_think())
        events.extend(self._close_reasoning())
        if not self.finish_reason and not self.has_output():
            return events + self.fail(
                normalize_error(
                    {"error": {"message": "Upstream stream ended without output", "code": "stream_truncated"}}
                )["error"]
            )
        incomplete_reason = ""
        if self.finish_reason == "length" or not self.finish_reason:
            incomplete_reason = "max_output_tokens"
        elif self.finish_reason == "content_filter":
            incomplete_reason = "content_filter"
        status = "incomplete" if incomplete_reason else "completed"
        events.extend(self._close_text(status))
        events.extend(self._tool_events(status))
        output = [item for _, item in sorted(self.output_items, key=lambda pair: pair[0])]
        response = self._base_response(status, output)
        if incomplete_reason:
            response["incomplete_details"] = {"reason": incomplete_reason}
        self.final_response = response
        self.finalized = True
        events.append(
            sse_event(
                "response.completed",
                {"type": "response.completed", "response": response},
            )
        )
        return events

    def fail(self, error: Mapping[str, Any]) -> list[bytes]:
        if self.finalized or self.failed:
            return []
        self.failed = True
        response = self._base_response("failed", [], error=dict(error))
        self.final_response = response
        return [
            sse_event(
                "response.failed",
                {"type": "response.failed", "response": response},
            )
        ]


def iter_sse(stream: BinaryIO) -> Iterator[tuple[str, str]]:
    event_name = ""
    data_lines: list[str] = []
    while True:
        raw = stream.readline()
        if not raw:
            if event_name or data_lines:
                yield event_name, "\n".join(data_lines)
            return
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        if not line:
            if event_name or data_lines:
                yield event_name, "\n".join(data_lines)
            event_name = ""
            data_lines = []
            continue
        if line.startswith(":"):
            continue
        field_name, separator, value = line.partition(":")
        if separator and value.startswith(" "):
            value = value[1:]
        if field_name == "event":
            event_name = value
        elif field_name == "data":
            data_lines.append(value)


def parse_extra_headers(env_name: str) -> dict[str, str]:
    raw = os.getenv(env_name, "").strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as error:
        raise ConversionError(f"{env_name} must contain a JSON object: {error}") from error
    if not isinstance(parsed, dict):
        raise ConversionError(f"{env_name} must contain a JSON object")
    return {str(key): str(value) for key, value in parsed.items()}


CODEX_MODEL_LINE = re.compile(r'^(\s*model\s*=\s*")([^"\r\n]*)(")', re.MULTILINE)


def codex_config_file() -> str:
    home = os.getenv("CODEX_HOME", "").strip()
    if not home:
        home = os.path.join(os.path.expanduser("~"), ".codex")
    return os.path.join(home, "config.toml")


def sync_codex_model_prefix(enable: bool, path: str | None = None) -> list[str]:
    """在 Codex config.toml 中为 gpt-5.6 系列的 model 行加/去 c2r- 前缀。

    只改动 gpt-5.6 开头（或已带 c2r-gpt-5.6 前缀）的 model 值，其余内容
    逐字节保留；幂等且精确可逆。返回被改动的原模型名列表。
    """
    target = path or codex_config_file()
    try:
        with open(target, "r", encoding="utf-8", newline="") as handle:
            text = handle.read()
    except (OSError, UnicodeDecodeError):
        return []
    changed: list[str] = []

    def rewrite(match: re.Match) -> str:
        name = match.group(2)
        if enable and name.startswith("gpt-5.6"):
            changed.append(name)
            name = MODEL_ALIAS_PREFIX + name
        elif not enable and name.startswith(MODEL_ALIAS_PREFIX + "gpt-5.6"):
            changed.append(name)
            name = name[len(MODEL_ALIAS_PREFIX):]
        return f"{match.group(1)}{name}{match.group(3)}"

    updated = CODEX_MODEL_LINE.sub(rewrite, text)
    if changed:
        temp = target + ".c2r-tmp"
        with open(temp, "w", encoding="utf-8", newline="") as handle:
            handle.write(updated)
        os.replace(temp, target)
    return changed


def build_upstream_endpoint(value: str) -> str:
    parsed = urlsplit(value.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ConversionError("--upstream must be an absolute http(s) URL")
    path = parsed.path.rstrip("/")
    if not path.endswith("/chat/completions"):
        path += "/chat/completions"
    return urlunsplit(SplitResult(parsed.scheme, parsed.netloc, path, parsed.query, ""))


def public_upstream(value: str) -> str:
    parsed = urlsplit(value)
    host = parsed.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    try:
        port = parsed.port
    except ValueError:
        port = None
    netloc = f"{host}:{port}" if port is not None else host
    return urlunsplit((parsed.scheme, netloc, parsed.path, "", ""))


class CompatibilityServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False

    def __init__(self, config: ProxyConfig) -> None:
        self.config = config
        self.started_at = time.time()
        self.request_count = 0
        self.last_request_at = 0.0
        self.upstream_endpoint = build_upstream_endpoint(config.upstream)
        self.extra_headers = (
            {str(key): str(value) for key, value in config.extra_headers.items()}
            if config.extra_headers is not None
            else parse_extra_headers(config.headers_env)
        )
        ssl_context = ssl.create_default_context()
        if config.insecure:
            ssl_context.check_hostname = False
            ssl_context.verify_mode = ssl.CERT_NONE
        handlers: list[Any] = [HTTPSHandler(context=ssl_context)]
        if config.no_env_proxy:
            handlers.insert(0, UrlProxyHandler({}))
        self.opener = build_opener(*handlers)
        super().__init__((config.listen, config.port), CompatibilityHandler)

    def upstream_headers(self, inbound: Mapping[str, str], stream: bool) -> dict[str, str]:
        inbound_items = [(str(name), str(value)) for name, value in inbound.items()]
        blocked = set(HOP_BY_HOP_HEADERS) | set(REBUILT_UPSTREAM_HEADERS)
        for name, value in inbound_items:
            if name.lower() == "connection":
                blocked.update(part.strip().lower() for part in value.split(",") if part.strip())

        headers: dict[str, str] = {}

        def set_header(name: str, value: str) -> None:
            lowered = name.lower()
            for existing in tuple(headers):
                if existing.lower() == lowered:
                    del headers[existing]
            headers[name] = value

        for name, value in inbound_items:
            if name.lower() not in blocked:
                set_header(name, value)

        set_header("Content-Type", "application/json")
        set_header("Accept", "text/event-stream" if stream else "application/json")
        set_header("Accept-Encoding", "identity")
        if not any(name.lower() == "user-agent" for name in headers):
            set_header("User-Agent", f"chat2responses/{VERSION}")

        api_key = self.config.api_key.strip()
        if not api_key:
            api_key = os.getenv(self.config.api_key_env, "").strip()
        if api_key:
            set_header(
                "Authorization",
                api_key if api_key.lower().startswith("bearer ") else f"Bearer {api_key}"
            )
        else:
            inbound_authorization = next(
                (value for name, value in inbound_items if name.lower() == "authorization"),
                "",
            )
            if inbound_authorization:
                set_header("Authorization", inbound_authorization)
        for name, value in self.extra_headers.items():
            if name.lower() not in HOP_BY_HOP_HEADERS | (REBUILT_UPSTREAM_HEADERS - {"authorization"}):
                set_header(name, value)
        return headers

    def open_upstream(
        self, body: Mapping[str, Any], inbound: Mapping[str, str]
    ) -> Any:
        stream = bool(body.get("stream", False))
        request = Request(
            self.upstream_endpoint,
            data=json_bytes(body),
            headers=self.upstream_headers(inbound, stream),
            method="POST",
        )
        try:
            return self.opener.open(request, timeout=self.config.timeout)
        except HTTPError as error:
            return error


class CompatibilityHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = f"chat2responses/{VERSION}"
    sys_version = ""

    @property
    def app(self) -> CompatibilityServer:
        return self.server  # type: ignore[return-value]

    def log_message(self, format_string: str, *args: Any) -> None:
        if self.app.config.verbose:
            LOGGER.info("%s - %s", self.client_address[0], format_string % args)

    def do_GET(self) -> None:
        path = urlsplit(self.path).path.rstrip("/") or "/"
        if path == "/healthz":
            self.send_json(HTTPStatus.OK, {"ok": True})
            return
        if path == "/status":
            self.send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "version": VERSION,
                    "upstream": public_upstream(self.app.upstream_endpoint),
                    "reasoning_mode": self.app.config.reasoning_mode,
                    "unknown_fields": self.app.config.unknown_fields,
                },
            )
            return
        self.send_error_json(HTTPStatus.NOT_FOUND, "Only /healthz, /status, and POST /v1/responses are available")

    def do_POST(self) -> None:
        path = urlsplit(self.path).path.rstrip("/")
        if path not in {"/responses", "/v1/responses"}:
            self.send_error_json(HTTPStatus.NOT_FOUND, "Only POST /v1/responses is available")
            return
        self.app.request_count += 1
        self.app.last_request_at = time.time()
        request_id = uuid.uuid4().hex[:12]
        try:
            body = self.read_json_body()
            chat_body, context, dropped = convert_request(body, self.app.config)
            if dropped and self.app.config.verbose:
                LOGGER.info("[%s] dropped unknown request fields: %s", request_id, ", ".join(dropped))
            inbound_tools = body.get("tools")
            LOGGER.info(
                "[%s] %s -> %s stream=%s messages=%d tools=%d->%d",
                request_id,
                body.get("model"),
                chat_body.get("model"),
                chat_body.get("stream"),
                len(chat_body.get("messages", [])),
                len(inbound_tools) if isinstance(inbound_tools, list) else 0,
                len(chat_body.get("tools", [])),
            )
            if self.app.config.verbose:
                tool_types = (
                    sorted(
                        {
                            str(tool.get("type") or "?") if isinstance(tool, dict) else type(tool).__name__
                            for tool in inbound_tools
                        }
                    )
                    if isinstance(inbound_tools, list)
                    else []
                )
                LOGGER.info(
                    "[%s] inbound fields: %s | tool types: %s | roles: %s",
                    request_id,
                    ", ".join(sorted(body.keys())),
                    ", ".join(tool_types) or "-",
                    ",".join(
                        str(message.get("role") or "?")
                        for message in chat_body.get("messages", [])
                    )
                    or "-",
                )
            upstream = self.app.open_upstream(chat_body, self.headers)
            self.handle_upstream(upstream, chat_body, context, request_id)
        except ConversionError as error:
            self.send_error_json(HTTPStatus.BAD_REQUEST, str(error), "invalid_request_error")
        except (URLError, TimeoutError, OSError) as error:
            LOGGER.warning("[%s] upstream connection failed: %s", request_id, error)
            self.send_error_json(HTTPStatus.BAD_GATEWAY, f"Upstream connection failed: {error}")
        except (BrokenPipeError, ConnectionResetError):
            LOGGER.info("[%s] client disconnected", request_id)
        except Exception as error:  # pragma: no cover - final server boundary
            LOGGER.exception("[%s] unhandled proxy error", request_id)
            self.send_error_json(HTTPStatus.BAD_GATEWAY, f"Proxy error: {error}")

    def read_json_body(self) -> dict[str, Any]:
        encoding = str(self.headers.get("Content-Encoding") or "").lower()
        transfer = str(self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in transfer:
            raw = self.read_chunked(MAX_REQUEST_BYTES)
        else:
            length_text = self.headers.get("Content-Length")
            if length_text is None:
                raise ConversionError("Content-Length or chunked transfer encoding is required")
            try:
                length = int(length_text)
            except ValueError as error:
                raise ConversionError("invalid Content-Length") from error
            if length < 0 or length > MAX_REQUEST_BYTES:
                raise ConversionError(f"request body exceeds {MAX_REQUEST_BYTES} bytes")
            raw = self.rfile.read(length)
        if encoding == "gzip":
            try:
                raw = gzip.decompress(raw)
            except OSError as error:
                raise ConversionError(f"invalid gzip request body: {error}") from error
        elif encoding not in {"", "identity"}:
            raise ConversionError(f"unsupported Content-Encoding: {encoding}")
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise ConversionError(f"invalid JSON request body: {error}") from error
        if not isinstance(parsed, dict):
            raise ConversionError("request body must be a JSON object")
        return parsed

    def read_chunked(self, limit: int) -> bytes:
        chunks: list[bytes] = []
        total = 0
        while True:
            size_line = self.rfile.readline().split(b";", 1)[0].strip()
            try:
                size = int(size_line, 16)
            except ValueError as error:
                raise ConversionError("invalid chunked request body") from error
            if size == 0:
                while self.rfile.readline() not in {b"\r\n", b"\n", b""}:
                    pass
                break
            total += size
            if total > limit:
                raise ConversionError(f"request body exceeds {limit} bytes")
            chunks.append(self.rfile.read(size))
            trailer = self.rfile.read(2)
            if trailer != b"\r\n":
                raise ConversionError("invalid chunk delimiter")
        return b"".join(chunks)

    def handle_upstream(
        self,
        upstream: Any,
        chat_body: Mapping[str, Any],
        context: ToolContext,
        request_id: str,
    ) -> None:
        status = int(getattr(upstream, "status", getattr(upstream, "code", 502)))
        content_type = str(upstream.headers.get("Content-Type") or "").lower()
        if status < 200 or status >= 300:
            raw = upstream.read(MAX_ERROR_BYTES)
            error_value = decode_json_or_text(raw)
            normalized = normalize_error(error_value, f"Upstream HTTP {status}")
            LOGGER.warning("[%s] upstream returned HTTP %s: %s", request_id, status, normalized["error"]["message"])
            extra = {}
            for header_name in ("Retry-After", "x-request-id"):
                if upstream.headers.get(header_name):
                    extra[header_name] = upstream.headers[header_name]
            self.send_json(status, normalized, extra)
            return

        wants_stream = bool(chat_body.get("stream", False))
        upstream_is_sse = "text/event-stream" in content_type
        if wants_stream:
            state = ChatStreamState(
                str(chat_body.get("model") or ""),
                context,
                self.app.config.split_think_tags,
            )
            if upstream_is_sse:
                self.send_sse_headers(upstream.headers)
                self.relay_sse(upstream, state, request_id)
            else:
                value = decode_json_or_text(upstream.read())
                self.send_sse_headers(upstream.headers)
                if isinstance(value, dict) and "error" not in value:
                    for event in synthesize_chat_response_events(value, state):
                        self.write_stream(event)
                else:
                    error = normalize_error(value)["error"]
                    for event in state.fail(error):
                        self.write_stream(event)
            self.close_connection = True
            return

        raw = upstream.read()
        value = decode_json_or_text(raw)
        if not isinstance(value, dict):
            self.send_json(HTTPStatus.BAD_GATEWAY, normalize_error(value))
            return
        if "error" in value:
            self.send_json(HTTPStatus.BAD_GATEWAY, normalize_error(value))
            return
        response = chat_response_to_responses(value, context)
        self.send_json(HTTPStatus.OK, response, {"x-request-id": request_id})

    def relay_sse(
        self, upstream: BinaryIO, state: ChatStreamState, request_id: str
    ) -> None:
        try:
            for event_name, data in iter_sse(upstream):
                if data.strip() == "[DONE]":
                    break
                if not data.strip():
                    continue
                try:
                    chunk = json.loads(data)
                except json.JSONDecodeError:
                    LOGGER.warning("[%s] ignored invalid upstream SSE data", request_id)
                    continue
                if event_name == "error" or (isinstance(chunk, dict) and "error" in chunk):
                    error = normalize_error(chunk)["error"]
                    for event in state.fail(error):
                        self.write_stream(event)
                    return
                if not isinstance(chunk, dict):
                    continue
                for event in state.feed(chunk):
                    self.write_stream(event)
            for event in state.finalize():
                self.write_stream(event)
        except (BrokenPipeError, ConnectionResetError):
            raise
        except Exception as error:
            LOGGER.warning("[%s] upstream stream failed: %s", request_id, error)
            for event in state.fail(normalize_error(str(error))["error"]):
                self.write_stream(event)

    def send_sse_headers(self, upstream_headers: Mapping[str, str]) -> None:
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        for name in ("x-request-id", "openai-model"):
            if upstream_headers.get(name):
                self.send_header(name, upstream_headers[name])
        self.end_headers()

    def write_stream(self, value: bytes) -> None:
        self.wfile.write(value)
        self.wfile.flush()

    def send_json(
        self,
        status: int | HTTPStatus,
        value: Any,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        payload = json_bytes(value)
        self.send_response(int(status))
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Connection", "close")
        for name, header_value in (headers or {}).items():
            self.send_header(name, header_value)
        self.end_headers()
        self.wfile.write(payload)
        self.close_connection = True

    def send_error_json(
        self,
        status: int | HTTPStatus,
        message: str,
        error_type: str = "proxy_error",
    ) -> None:
        if self.wfile.closed:
            return
        self.send_json(
            status,
            {
                "error": {
                    "message": message,
                    "type": error_type,
                    "code": None,
                    "param": None,
                }
            },
        )


def synthesize_chat_response_events(
    value: Mapping[str, Any], state: ChatStreamState
) -> Iterable[bytes]:
    choices = value.get("choices")
    if not isinstance(choices, list) or not choices:
        yield from state.fail(normalize_error("Upstream response has no choices")["error"])
        return
    choice = choices[0]
    if not isinstance(choice, dict) or not isinstance(choice.get("message"), dict):
        yield from state.fail(normalize_error("Upstream response has no message")["error"])
        return
    chunk = {
        "id": value.get("id"),
        "model": value.get("model"),
        "created": value.get("created"),
        "usage": value.get("usage"),
        "choices": [
            {
                "index": 0,
                "delta": choice["message"],
                "finish_reason": choice.get("finish_reason"),
            }
        ],
    }
    yield from state.feed(chunk)
    yield from state.finalize()


def decode_json_or_text(raw: bytes) -> Any:
    text = raw.decode("utf-8", errors="replace")
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return text


def make_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Translate Codex Responses requests to an OpenAI-compatible Chat Completions upstream."
    )
    parser.add_argument(
        "--upstream",
        default=os.getenv("CHAT2RESPONSES_UPSTREAM", ""),
        help="Upstream base URL or full /chat/completions URL (env: CHAT2RESPONSES_UPSTREAM).",
    )
    parser.add_argument("--listen", default=os.getenv("CHAT2RESPONSES_LISTEN", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.getenv("CHAT2RESPONSES_PORT", "8765")))
    parser.add_argument("--timeout", type=float, default=float(os.getenv("CHAT2RESPONSES_TIMEOUT", "600")))
    parser.add_argument("--api-key-env", default="CHAT2RESPONSES_API_KEY")
    parser.add_argument("--headers-env", default="CHAT2RESPONSES_HEADERS_JSON")
    parser.add_argument(
        "--reasoning-mode",
        choices=("auto", "drop", "effort", "object", "passthrough", "enable_thinking"),
        default=os.getenv("CHAT2RESPONSES_REASONING_MODE", "auto"),
    )
    parser.add_argument(
        "--max-tokens-field",
        choices=("auto", "max_tokens", "max_completion_tokens"),
        default=os.getenv("CHAT2RESPONSES_MAX_TOKENS_FIELD", "auto"),
    )
    parser.add_argument(
        "--unknown-fields",
        choices=("drop", "pass"),
        default=os.getenv("CHAT2RESPONSES_UNKNOWN_FIELDS", "drop"),
    )
    parser.add_argument("--no-stream-usage", action="store_true")
    parser.add_argument("--no-split-think-tags", action="store_true")
    parser.add_argument("--insecure", action="store_true", help="Disable upstream TLS verification.")
    parser.add_argument("--no-env-proxy", action="store_true", help="Ignore HTTP(S)_PROXY for upstream requests.")
    parser.add_argument(
        "--no-codex-model-sync",
        action="store_true",
        help="Do not toggle the c2r- prefix on gpt-5.6 models in Codex config.toml.",
    )
    parser.add_argument("-v", "--verbose", action="store_true")
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    return parser


def config_from_args(args: argparse.Namespace) -> ProxyConfig:
    return ProxyConfig(
        upstream=args.upstream,
        listen=args.listen,
        port=args.port,
        timeout=args.timeout,
        api_key_env=args.api_key_env,
        headers_env=args.headers_env,
        reasoning_mode=args.reasoning_mode,
        max_tokens_field=args.max_tokens_field,
        unknown_fields=args.unknown_fields,
        stream_usage=not args.no_stream_usage,
        split_think_tags=not args.no_split_think_tags,
        insecure=args.insecure,
        no_env_proxy=args.no_env_proxy,
        verbose=args.verbose,
    )


def self_test() -> None:
    config = ProxyConfig(upstream="http://127.0.0.1:1")
    request = {
        "model": "chat-model",
        "instructions": "Be concise.",
        "input": [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hello"}]}],
        "tools": [
            {"type": "function", "name": "lookup", "parameters": {"properties": {"q": {"type": "string"}}}},
            {"type": "custom", "name": "apply_patch"},
        ],
        "tool_choice": "auto",
        "parallel_tool_calls": True,
        "stream": True,
    }
    chat, context, dropped = convert_request(request, config)
    assert not dropped
    assert chat["messages"][0]["role"] == "system"
    assert chat["messages"][1]["content"] == "hello"
    assert chat["tools"][0]["function"]["parameters"]["type"] == "object"
    assert chat["stream_options"]["include_usage"] is True

    aliased, _, _ = convert_request({**request, "model": "c2r-gpt-5.6-sol"}, config)
    assert aliased["model"] == "gpt-5.6-sol"

    import tempfile

    with tempfile.TemporaryDirectory() as temp_dir:
        sample_config = os.path.join(temp_dir, "config.toml")
        with open(sample_config, "w", encoding="utf-8", newline="") as handle:
            handle.write(
                'model = "gpt-5.6-sol"\r\n'
                'service_tier = "fast"  # 注释保留\r\n'
                "\r\n"
                "[profiles.p]\n"
                'model = "gpt-5.5"\n'
            )
        assert sync_codex_model_prefix(True, sample_config) == ["gpt-5.6-sol"]
        assert sync_codex_model_prefix(True, sample_config) == []
        with open(sample_config, "r", encoding="utf-8", newline="") as handle:
            synced = handle.read()
        assert 'model = "c2r-gpt-5.6-sol"\r\n' in synced
        assert 'model = "gpt-5.5"\n' in synced
        assert "# 注释保留" in synced
        assert sync_codex_model_prefix(False, sample_config) == ["c2r-gpt-5.6-sol"]
        assert sync_codex_model_prefix(False, sample_config) == []
        with open(sample_config, "r", encoding="utf-8", newline="") as handle:
            assert 'model = "gpt-5.6-sol"\r\n' in handle.read()

    state = ChatStreamState("chat-model", context, True)
    chunks = [
        {"id": "chatcmpl_test", "model": "chat-model", "created": 123, "choices": [{"index": 0, "delta": {"reasoning_content": "Check."}}]},
        {"choices": [{"index": 0, "delta": {"content": "Working."}}]},
        {"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "id": "call_1", "function": {"name": "apply_patch", "arguments": "{\"input\":"}}]}}]},
        {"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"arguments": "\"patch\"}"}}]}, "finish_reason": "tool_calls"}]},
        {"choices": [], "usage": {"prompt_tokens": 3, "completion_tokens": 5, "total_tokens": 8}},
    ]
    wire = b"".join(event for chunk in chunks for event in state.feed(chunk))
    wire += b"".join(state.finalize())
    text = wire.decode("utf-8")
    assert "event: response.created" in text
    assert "event: response.reasoning_summary_text.delta" in text
    assert "event: response.output_text.delta" in text
    assert "event: response.custom_tool_call_input.done" in text
    assert "event: response.completed" in text
    assert state.final_response is not None
    assert state.final_response["usage"]["total_tokens"] == 8
    assert any(item["type"] == "custom_tool_call" for item in state.final_response["output"])

    nonstream = chat_response_to_responses(
        {
            "id": "chatcmpl_nonstream",
            "model": "chat-model",
            "created": 123,
            "choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        },
        context,
    )
    assert nonstream["status"] == "completed"
    assert nonstream["output"][0]["content"][0]["text"] == "ok"
    anthropic_cache = chat_usage_to_responses(
        {
            "input_tokens": 20,
            "output_tokens": 2,
            "cache_read_input_tokens": 12,
            "cache_creation_input_tokens": 4,
        }
    )
    assert anthropic_cache["input_tokens_details"]["cached_tokens"] == 12
    assert anthropic_cache["input_tokens_details"]["cache_write_tokens"] == 4
    deepseek_cache = chat_usage_to_responses(
        {"prompt_tokens": 20, "prompt_cache_hit_tokens": 8}
    )
    assert deepseek_cache["input_tokens_details"]["cached_tokens"] == 8

    header_server = CompatibilityServer(
        ProxyConfig(
            upstream="http://127.0.0.1:1",
            listen="127.0.0.1",
            port=0,
            api_key="upstream-test-value",
            extra_headers={"X-Configured": "yes", "Content-Length": "999"},
            no_env_proxy=True,
        )
    )
    try:
        forwarded = header_server.upstream_headers(
            {
                "User-Agent": "codex-cli/test",
                "originator": "codex_cli_rs",
                "X-Codex-Metadata": "kept",
                "api-key": "inbound-api-key",
                "Authorization": "Bearer inbound-value",
                "Host": "127.0.0.1:8765",
                "Content-Length": "123",
                "Content-Encoding": "gzip",
                "Connection": "keep-alive, X-Local-Hop",
                "X-Local-Hop": "remove",
            },
            True,
        )
    finally:
        header_server.server_close()
    assert forwarded["User-Agent"] == "codex-cli/test"
    assert forwarded["originator"] == "codex_cli_rs"
    assert forwarded["X-Codex-Metadata"] == "kept"
    assert forwarded["api-key"] == "inbound-api-key"
    assert forwarded["Authorization"] == "Bearer upstream-test-value"
    assert forwarded["Accept"] == "text/event-stream"
    assert forwarded["X-Configured"] == "yes"
    forwarded_names = {name.lower() for name in forwarded}
    assert "host" not in forwarded_names
    assert "content-length" not in forwarded_names
    assert "content-encoding" not in forwarded_names
    assert "connection" not in forwarded_names
    assert "x-local-hop" not in forwarded_names
    print("self-test: ok")


def main(argv: list[str] | None = None) -> int:
    args = make_parser().parse_args(argv)
    if args.self_test:
        self_test()
        return 0
    if not args.upstream:
        print("error: --upstream or CHAT2RESPONSES_UPSTREAM is required", file=sys.stderr)
        return 2
    config = config_from_args(args)
    logging.basicConfig(
        level=logging.DEBUG if config.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    try:
        server = CompatibilityServer(config)
    except (ConversionError, OSError, ValueError) as error:
        LOGGER.error("Cannot start proxy: %s", error)
        return 2
    if config.listen not in {"127.0.0.1", "::1", "localhost"}:
        LOGGER.warning("Proxy is listening on a non-loopback address: %s", config.listen)
    LOGGER.info(
        "Listening on http://%s:%s/v1 -> %s",
        config.listen,
        config.port,
        public_upstream(server.upstream_endpoint),
    )
    LOGGER.info("Stop with Ctrl+C; health: http://%s:%s/healthz", config.listen, config.port)
    codex_model_sync = not args.no_codex_model_sync
    if codex_model_sync:
        prefixed = sync_codex_model_prefix(True)
        if prefixed:
            LOGGER.info("Codex config.toml: added %s prefix to %s", MODEL_ALIAS_PREFIX, ", ".join(prefixed))
    try:
        server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        LOGGER.info("Stopping")
    finally:
        server.server_close()
        if codex_model_sync:
            restored = sync_codex_model_prefix(False)
            if restored:
                LOGGER.info("Codex config.toml: removed %s prefix from %s", MODEL_ALIAS_PREFIX, ", ".join(restored))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
