"""Gemini model protocol, official google-genai SDK adapter, and offline fake model."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any, Protocol

import httpx

from app.boundaries.platform import LivePlatformBoundaryBlockedError, PlatformBoundaries
from app.config import Settings
from app.engine.models import ModelTurnResponse, ToolCallRequest


class GeminiError(RuntimeError):
    """Base exception for Gemini model invocation failures."""


class GeminiConfigurationError(GeminiError):
    """Raised when GEMINI_API_KEY is missing in live mode."""


class GeminiAPIError(GeminiError):
    """Raised when an upstream Gemini API invocation fails."""


class GeminiTimeoutError(GeminiError):
    """Raised when a Gemini API request times out."""


class GeminiModelProtocol(Protocol):
    """Contract implemented by both live ``GoogleGenAIClient`` and offline ``FakeGeminiModel``."""

    model_name: str
    is_live: bool

    def generate(
        self,
        *,
        system_instruction: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        temperature: float = 0.2,
    ) -> ModelTurnResponse:
        ...


def build_genai_tools(tool_specs: list[dict[str, Any]]) -> list[Any]:
    """Convert JSON-schema tool specs into official ``google.genai.types.Tool`` objects."""
    from google.genai import types

    if not tool_specs:
        return []
    declarations = [
        types.FunctionDeclaration(
            name=str(spec["name"]),
            description=str(spec.get("description", "")),
            parameters_json_schema=spec.get("parameters"),
        )
        for spec in tool_specs
    ]
    return [types.Tool(function_declarations=declarations)]


def build_genai_contents(messages: list[dict[str, Any]]) -> list[Any]:
    """Convert canonical engine message dicts into ``google.genai.types.Content`` items."""
    from google.genai import types

    contents: list[types.Content] = []
    for msg in messages:
        role = str(msg.get("role", "user"))

        raw_content = msg.get("raw_model_content")
        if role == "model" and isinstance(raw_content, types.Content):
            contents.append(raw_content)
            continue

        parts: list[types.Part] = []
        if role == "tool":
            for tr in msg.get("tool_responses", []):
                parts.append(
                    types.Part.from_function_response(
                        name=str(tr["name"]),
                        response=dict(tr.get("response") or {}),
                    )
                )
            if parts:
                contents.append(types.Content(role="user", parts=parts))
            continue

        text = str(msg.get("text") or "").strip()
        if text:
            parts.append(types.Part.from_text(text=text))

        for tc in msg.get("tool_calls", []):
            parts.append(
                types.Part.from_function_call(
                    name=str(tc["name"]),
                    args=dict(tc.get("arguments") or tc.get("args") or {}),
                )
            )

        if parts:
            sdk_role = "model" if role in {"model", "assistant"} else "user"
            contents.append(types.Content(role=sdk_role, parts=parts))

    return contents


def _extract_model_response(response: Any) -> ModelTurnResponse:
    """Normalize a ``google.genai`` GenerateContentResponse or stub into ``ModelTurnResponse``."""
    tool_calls: list[ToolCallRequest] = []
    text_chunks: list[str] = []
    raw_model_content: Any | None = None
    finish_reason = "STOP"

    candidates = getattr(response, "candidates", None) or []
    if candidates:
        first_candidate = candidates[0]
        raw_finish = getattr(first_candidate, "finish_reason", None)
        if raw_finish is not None:
            finish_reason = str(raw_finish)
        raw_model_content = getattr(first_candidate, "content", None)
        parts = getattr(raw_model_content, "parts", None) or []
        for idx, part in enumerate(parts):
            fn_call = getattr(part, "function_call", None)
            if fn_call is not None and getattr(fn_call, "name", None):
                raw_args = getattr(fn_call, "args", None)
                args_dict = dict(raw_args) if isinstance(raw_args, dict) else {}
                call_id = getattr(fn_call, "id", None) or f"fc_{idx + 1}"
                tool_calls.append(
                    ToolCallRequest(
                        call_id=str(call_id),
                        name=str(fn_call.name),
                        arguments=args_dict,
                    )
                )
            part_text = getattr(part, "text", None)
            is_thought = bool(getattr(part, "thought", False))
            if part_text and not is_thought:
                cleaned = str(part_text).strip()
                if cleaned:
                    text_chunks.append(cleaned)

    if not tool_calls:
        top_level_calls = getattr(response, "function_calls", None) or []
        for idx, fn_call in enumerate(top_level_calls):
            name = str(getattr(fn_call, "name", "") or "").strip()
            if name:
                raw_args = getattr(fn_call, "args", None)
                args_dict = dict(raw_args) if isinstance(raw_args, dict) else {}
                call_id = getattr(fn_call, "id", None) or f"fc_{idx + 1}"
                tool_calls.append(
                    ToolCallRequest(
                        call_id=str(call_id),
                        name=name,
                        arguments=args_dict,
                    )
                )

    if not text_chunks and not tool_calls:
        try:
            top_text = str(getattr(response, "text", "") or "").strip()
        except (AttributeError, ValueError, TypeError):
            top_text = ""
        if top_text:
            text_chunks.append(top_text)

    usage: dict[str, Any] = {}
    usage_meta = getattr(response, "usage_metadata", None)
    if usage_meta is not None:
        for field_name in (
            "prompt_token_count",
            "candidates_token_count",
            "total_token_count",
        ):
            val = getattr(usage_meta, field_name, None)
            if val is not None:
                usage[field_name] = val

    return ModelTurnResponse(
        text="\n".join(text_chunks).strip(),
        tool_calls=tool_calls,
        finish_reason=finish_reason,
        usage=usage,
        raw_model_content=raw_model_content,
    )


class GoogleGenAIClient:
    """Live Gemini client built on the official ``google-genai`` SDK.

    Strictly honors ``PlatformBoundaries``: when ``PLATFORM_BOUNDARY_MODE=dummy``,
    live calls raise ``LivePlatformBoundaryBlockedError`` without network I/O.
    """

    is_live = True

    def __init__(
        self,
        *,
        api_key: str,
        model_name: str = "gemini-2.5-flash",
        boundaries: PlatformBoundaries | None = None,
        sdk_client: Any | None = None,
    ) -> None:
        self._api_key = api_key.strip()
        self.model_name = model_name.strip() or "gemini-2.5-flash"
        self._boundaries = boundaries
        self._sdk_client = sdk_client

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        *,
        boundaries: PlatformBoundaries | None = None,
        sdk_client: Any | None = None,
    ) -> GoogleGenAIClient:
        return cls(
            api_key=settings.gemini_api_key.get_secret_value(),
            model_name=settings.gemini_model,
            boundaries=boundaries,
            sdk_client=sdk_client,
        )

    def _resolve_sdk_client(self) -> Any:
        if self._boundaries is not None:
            self._boundaries.assert_live_allowed("gemini_generate_content")
        if self._sdk_client is not None:
            return self._sdk_client
        if not self._api_key:
            raise GeminiConfigurationError(
                "Missing GEMINI_API_KEY required for live Gemini API calls."
            )
        from google import genai

        self._sdk_client = genai.Client(api_key=self._api_key)
        return self._sdk_client

    def generate(
        self,
        *,
        system_instruction: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        temperature: float = 0.2,
    ) -> ModelTurnResponse:
        sdk_client = self._resolve_sdk_client()

        from google.genai import types

        sdk_contents = build_genai_contents(messages)
        sdk_tools = build_genai_tools(tools)
        config = types.GenerateContentConfig(
            system_instruction=system_instruction,
            tools=sdk_tools or None,
            temperature=temperature,
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
        )

        try:
            response = sdk_client.models.generate_content(
                model=self.model_name,
                contents=sdk_contents,
                config=config,
            )
        except LivePlatformBoundaryBlockedError:
            raise
        except TimeoutError:
            raise
        except httpx.TimeoutException as exc:
            raise GeminiTimeoutError(f"Gemini API timeout ({type(exc).__name__})") from exc
        except Exception as exc:
            raise GeminiAPIError(f"Gemini API error ({type(exc).__name__})") from exc

        return _extract_model_response(response)


FakeStep = (
    ModelTurnResponse
    | Exception
    | Callable[[str, list[dict[str, Any]], list[dict[str, Any]]], ModelTurnResponse]
)


class FakeGeminiModel:
    """Deterministic offline fake Gemini model for unit and integration tests."""

    is_live = False

    def __init__(
        self,
        steps: Sequence[FakeStep] | None = None,
        *,
        handler: (
            Callable[[str, list[dict[str, Any]], list[dict[str, Any]]], ModelTurnResponse] | None
        ) = None,
        model_name: str = "fake-gemini-2.5-flash",
    ) -> None:
        self.model_name = model_name
        self._steps: list[FakeStep] = list(steps or [])
        self._handler = handler
        self._cursor = 0
        self.recorded_calls: list[dict[str, Any]] = []

    def enqueue(self, *steps: FakeStep) -> None:
        """Append scripted responses or exceptions to the fake model queue."""
        self._steps.extend(steps)

    def generate(
        self,
        *,
        system_instruction: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        temperature: float = 0.2,
    ) -> ModelTurnResponse:
        snapshot_messages = [dict(m) for m in messages]
        self.recorded_calls.append(
            {
                "system_instruction": system_instruction,
                "messages": snapshot_messages,
                "tools": list(tools),
                "temperature": temperature,
            }
        )

        if self._cursor < len(self._steps):
            step = self._steps[self._cursor]
            self._cursor += 1
            if isinstance(step, Exception):
                raise step
            if callable(step):
                return step(system_instruction, snapshot_messages, tools)
            return step

        if self._handler is not None:
            return self._handler(system_instruction, snapshot_messages, tools)

        raise GeminiAPIError("FakeGeminiModel has no scripted step remaining.")
