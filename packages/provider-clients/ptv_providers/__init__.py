"""Provider client wrappers for Prompt-To-Native-VR."""

from .anthropic_client import AnthropicClient, AnthropicConfig, StructuredCall
from .google_image_client import GoogleImageClient, GoogleImageConfig, ImageResult
from .gemini_vision_client import (
    DEFAULT_GEMINI_VISION_MODEL,
    GeminiVisionClient,
    GeminiVisionConfig,
    VisionImage,
)
from .tripo_client import (
    TripoClient,
    TripoConfig,
    TripoRigCheck,
    TripoTaskResult,
    animation_intents,
    presets_for_rig,
    resolve_animations,
    resolve_tripo_motions,
    rig_model_for_type,
)
from .uthana_client import (
    AutoRigFlags,
    CreatedCharacter,
    MotionRecord,
    UthanaClient,
    UthanaClientError,
    backoff_seconds,
    classify_error,
    load_uthana_api_key,
)
from .openai_client import OpenAIClient, OpenAIConfig
from .llm_client import LlmClient, build_default_llm_client
from .errors import ProviderConfigError, ProviderCallError

__all__ = [
    "AnthropicClient",
    "AnthropicConfig",
    "StructuredCall",
    "GoogleImageClient",
    "GoogleImageConfig",
    "ImageResult",
    "DEFAULT_GEMINI_VISION_MODEL",
    "GeminiVisionClient",
    "GeminiVisionConfig",
    "VisionImage",
    "TripoClient",
    "TripoConfig",
    "TripoRigCheck",
    "TripoTaskResult",
    "animation_intents",
    "presets_for_rig",
    "resolve_animations",
    "resolve_tripo_motions",
    "rig_model_for_type",
    "AutoRigFlags",
    "CreatedCharacter",
    "MotionRecord",
    "UthanaClient",
    "UthanaClientError",
    "backoff_seconds",
    "classify_error",
    "load_uthana_api_key",
    "OpenAIClient",
    "OpenAIConfig",
    "LlmClient",
    "build_default_llm_client",
    "ProviderConfigError",
    "ProviderCallError",
]
