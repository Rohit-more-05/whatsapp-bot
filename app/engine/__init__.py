"""Gemini booking and FAQ engine package."""

from app.engine.conversation import (
    TEK_TRANZIT_SYSTEM_PROMPT,
    ConversationEngine,
    GeminiBookingFAQEngine,
    GeminiInboundMessageHandler,
)
from app.engine.gemini_client import (
    FakeGeminiModel,
    GeminiAPIError,
    GeminiConfigurationError,
    GeminiError,
    GeminiModelProtocol,
    GeminiTimeoutError,
    GoogleGenAIClient,
    build_genai_contents,
    build_genai_tools,
)
from app.engine.models import (
    REQUIRED_TRIP_FIELDS,
    ConversationRequest,
    ConversationResponse,
    ModelTurnResponse,
    SuggestedAction,
    ToolCallRequest,
    ToolExecutionResult,
    TripDraft,
)
from app.engine.tools import (
    TOOL_SPECS,
    TekTranzitToolbox,
    TekTranzitToolContext,
    load_trip_draft,
    mask_session_id,
    save_trip_draft,
)

__all__ = [
    "REQUIRED_TRIP_FIELDS",
    "TEK_TRANZIT_SYSTEM_PROMPT",
    "TOOL_SPECS",
    "ConversationEngine",
    "ConversationRequest",
    "ConversationResponse",
    "FakeGeminiModel",
    "GeminiAPIError",
    "GeminiBookingFAQEngine",
    "GeminiConfigurationError",
    "GeminiError",
    "GeminiInboundMessageHandler",
    "GeminiModelProtocol",
    "GeminiTimeoutError",
    "GoogleGenAIClient",
    "ModelTurnResponse",
    "SuggestedAction",
    "TekTranzitToolContext",
    "TekTranzitToolbox",
    "ToolCallRequest",
    "ToolExecutionResult",
    "TripDraft",
    "build_genai_contents",
    "build_genai_tools",
    "load_trip_draft",
    "mask_session_id",
    "save_trip_draft",
]
