"""Public OpenGateway MCP tool contracts and the defaults shared with handlers."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .api import CHAT_FALLBACKS, SEARCH_PRICES, SEARCH_PRICES_DATE
from .mcp_stdio import Tool
from .talks import KEPT_HOURS

if TYPE_CHECKING:
    from .tools import Toolbox

TTS_MODEL = "sionic-ai/qwen3-tts-1.7b"
STT_MODEL = "sionic-ai/qwen3-asr-1.7b"
VIDEO_MODEL = "minimax/MiniMax-H3"
DECIDE_TEXT_MODEL = "sionic-ai/decider-4b"
DECIDE_IMAGE_MODEL = "sionic-ai/jev-omni"
EMBED_MODEL = "sionic-ai/comsat-embed-ko-8b-preview"

VIDEO_SIZES = {
    "16:9": {"480p": "832x468", "768p": "1344x756", "2K": "2560x1440"},
    "9:16": {"480p": "468x832", "768p": "756x1344", "2K": "1440x2560"},
    "1:1": {"480p": "480x480", "768p": "768x768", "2K": "1440x1440"},
    "4:3": {"480p": "640x480", "768p": "1024x768", "2K": "1920x1440"},
    "3:4": {"480p": "480x640", "768p": "768x1024", "2K": "1440x1920"},
    "21:9": {"480p": "1120x480", "768p": "1792x768", "2K": "3360x1440"},
}
ENDPOINTS = {
    "chat": ("chat_completions", "responses"),
    "text_to_speech": ("audio_speech",),
    "transcription": ("audio_transcriptions",),
    "image": ("images_generations",),
    "image_edit": ("images_edits",),
    "video": ("videos",),
    "decision": ("decisions",),
    "embedding": ("embeddings",),
}

SAVE_TO = {
    "type": "string",
    "description": "Absolute folder or file path for the result, such as the workspace. Existing "
    "files are never overwritten. Default: this server's own outputs folder.",
}
PREVIEW = {
    "type": "boolean",
    "description": "Also put the picture itself into the answer when it is under 1 MB. "
    "Default false: the saved file's path is enough for most uses.",
}
ESTIMATE = {
    "type": "boolean",
    "description": "Only return the price: nothing is sent to a model or billed. Default false.",
}


def _strings(description: str, low: int, high: int) -> dict[str, Any]:
    items = {"type": "string"}
    return {
        "type": "array",
        "items": items,
        "minItems": low,
        "maxItems": high,
        "description": description,
    }


def _choice(description: str, *values: str) -> dict[str, Any]:
    return {"type": "string", "enum": list(values), "description": description}


def _string(description: str) -> dict[str, Any]:
    return {"type": "string", "description": description}


# --- the list ----------------------------------------------------------------------------


def build(box: Toolbox) -> list[Tool]:
    image_options = {
        "prompt": _string("What the picture should show, or what to change."),
        "model": _string(
            "Default sionic-ai/flux-3-image-klein, $0.010 per image on 2026-12-26. Others: "
            "opengateway_models with use_for=image or image_edit."
        ),
        "size": _string("landscape (default), square, portrait, auto, or WIDTHxHEIGHT."),
        "quality": _choice("Only some models use it.", "auto", "low", "medium", "high"),
        "background": _choice("Only some models use it.", "auto", "transparent", "opaque"),
        "format": _choice("File format, where the model lets you choose.", "png", "jpeg", "webp"),
        "n": {
            "type": "integer",
            "minimum": 1,
            "maximum": 10,
            "description": "How many pictures; each is billed. Default 1.",
        },
        "save_to": SAVE_TO,
        "preview": PREVIEW,
        "estimate_only": ESTIMATE,
    }
    question = {
        "type": "object",
        "properties": {
            "id": _string("A short name of your own for the answer."),
            "type": _choice("Kind of answer.", "yes_no", "choice", "score"),
            "question": _string("What to judge about the content."),
            "yes_means": _string("yes_no: what counts as yes. Optional."),
            "no_means": _string("yes_no: what counts as no. Optional."),
            "options": {
                "type": "array",
                "description": "choice: two or more options.",
                "items": {
                    "type": "object",
                    "properties": {
                        "name": _string("The option."),
                        "description": _string("When it applies. Optional."),
                    },
                    "required": ["name"],
                },
            },
            "levels": {
                "type": "array",
                "items": {"type": "string"},
                "minItems": 2,
                "maxItems": 10,
                "description": "score: two to ten levels in words, from low to high.",
            },
        },
        "required": ["id", "type", "question"],
    }
    return [
        Tool(
            "opengateway_chat",
            "Ask a model",
            "Send one prompt, with pictures if needed, to any language model on OpenGateway (GPT, "
            "Claude, Gemini, DeepSeek, Qwen and more) and return its answer, tokens and cost. It "
            "can search the web and read text files, ask several models at once (models) and "
            "carry on an earlier chat (conversation). BILLED per token to the user's OpenGateway "
            "balance, and per web search. If the model is blocked, another answers at its own "
            "price, and the result names it in instead_of. The model sees only what you pass "
            "here, not this conversation.",
            {
                "prompt": _string("The whole request, including any context the model needs."),
                "system": _string("Standing instructions for the model. Optional."),
                "model": _string(
                    f"Model ID as owner/name. Default {box.api.settings.chat_model}. "
                    "opengateway_models with use_for=chat lists them with prices."
                ),
                "models": _strings(
                    "Ask all of these at once instead of one model, and get their answers under "
                    "each other to compare. Each is billed. Nobody stands in for a blocked one; "
                    "the others still answer.",
                    2,
                    5,
                ),
                "conversation": _string(
                    "Carry on a chat: the conversation value of the answer you go on from. The "
                    "earlier turns are sent again and billed as input, cheaper when the result's "
                    "tokens_cached shows that the model's cache still had them. The same model "
                    f"answers unless you name another. Chats are kept for {KEPT_HOURS} hours on "
                    "the user's computer."
                ),
                "images": _strings("Absolute paths of pictures the model should see.", 1, 16),
                "files": _strings(
                    "Absolute paths of text files to put under the prompt, 4 MiB together. Files "
                    "that look like they hold secrets are refused.",
                    1,
                    32,
                ),
                "web_search": {
                    "type": "boolean",
                    "description": "Let the model search the web first and name its sources. Each "
                    "search costs extra: "
                    + ", ".join(f"{price} with {m}" for m, price in SEARCH_PRICES.items())
                    + f" on {SEARCH_PRICES_DATE}. Default false.",
                },
                "fallbacks": _strings(
                    "Model IDs that may answer, in this order, when the asked model is blocked "
                    "or busy. "
                    + (
                        f"Default {', '.join(box.api.settings.chat_fallbacks)}. "
                        if box.api.settings.chat_fallbacks
                        else f"Default {' and then '.join(CHAT_FALLBACKS)}, for web searches "
                        "only the first. "
                    )
                    + "Give an empty list when only the asked model will do.",
                    0,
                    8,
                ),
                "max_output_tokens": {"type": "integer", "minimum": 1, "maximum": 200000, "description": "Optional."},
                "temperature": {"type": "number", "minimum": 0, "maximum": 2},
                "reasoning_effort": _choice(
                    "For reasoning models; which values work depends on the model.",
                    "none",
                    "minimal",
                    "low",
                    "medium",
                    "high",
                    "xhigh",
                ),  # fmt: skip
                "json": {"type": "boolean", "description": "Ask for a JSON object as the answer."},
                "save_to": SAVE_TO,
                "estimate_only": ESTIMATE,
            },
            box.chat,
            required=("prompt",),
        ),
        Tool(
            "opengateway_text_to_speech",
            "Text to speech",
            "Turn text into a spoken audio file (TTS) and return its path. BILLED per character to "
            "the user's OpenGateway balance: $10 per 1M characters on 2026-12-26.",
            {
                "text": _string("The words to speak."),
                "voice": _string(
                    "sohee, ryan, aiden, serena, vivian, dylan, eric, uncle_fu or ono_anna. "
                    "Default: one that suits the text's language (sohee for Korean)."
                ),
                "language": _string("Such as Korean or English. Default Auto."),
                "speed": {"type": "number", "minimum": 0.25, "maximum": 4},
                "format": _choice("Default mp3.", "mp3", "wav", "opus", "flac"),
                "model": _string(f"Default {TTS_MODEL}."),
                "save_to": SAVE_TO,
                "estimate_only": ESTIMATE,
            },
            box.speak,
            required=("text",),
        ),
        Tool(
            "opengateway_transcribe",
            "Speech to text",
            "Write down what is said in an audio or video file (STT), up to 100 MiB. BILLED per "
            "minute to the user's OpenGateway balance: $0.002 per minute on 2026-12-26.",
            {
                "audio": _string(
                    "Absolute path of the recording (mp3, m4a, wav, ogg, flac, mp4…)."
                ),
                "language": _string("Language code such as ko or en, if known."),
                "prompt": _string("Names or terms that occur in it, to spell them right."),
                "model": _string(f"Default {STT_MODEL}."),
                "save_to": SAVE_TO,
                "estimate_only": ESTIMATE,
            },
            box.transcribe,
            required=("audio",),
        ),
        Tool(
            "opengateway_generate_image",
            "Generate an image",
            "Create pictures from a description and save them; returns the file paths. BILLED per "
            "image or token to the user's OpenGateway balance.",
            image_options,
            box.generate_image,
            required=("prompt",),
        ),
        Tool(
            "opengateway_edit_image",
            "Edit images",
            "Change existing pictures, or combine several, following a description. The originals "
            "stay as they are; returns the new files' paths. BILLED per image or token to the "
            "user's OpenGateway balance.",
            dict(
                images=_strings("Absolute paths of the pictures to work from.", 1, 16),
                **image_options,
            ),
            box.edit_image,
            required=("images", "prompt"),
        ),
        Tool(
            "opengateway_start_video",
            "Start a video",
            "Order a video of 4 to 15 seconds from a description, or from a first picture. BILLED "
            "per second to the user's OpenGateway balance; with MiniMax H3 on 2026-12-26 $0.038 at "
            "480p, $0.08 at 768p, $0.13 at 2K, so 6 s at 768p cost about $0.48. Tell the user the "
            "price first. Returns a job_id at once; fetch the file with opengateway_video_status.",
            {
                "prompt": _string("What happens in the video, including camera and mood."),
                "image": _string("Absolute path of a picture to start from. Optional."),
                "seconds": {
                    "type": "integer",
                    "minimum": 4,
                    "maximum": 15,
                    "description": "Length. Default 6.",
                },
                "aspect_ratio": _choice("Default 16:9.", *VIDEO_SIZES),
                "resolution": _choice("Default 768p.", "480p", "768p", "2K"),
                "model": _string(f"Default {VIDEO_MODEL}."),
                "new_take": {
                    "type": "boolean",
                    "description": "Order the very same video once more, billed again. Only when "
                    "the user asks for another take.",
                },
                "estimate_only": ESTIMATE,
            },
            box.start_video,
            required=("prompt",),
        ),
        Tool(
            "opengateway_video_status",
            "Check or fetch a video",
            "See how far an ordered video is and save it when it is finished; returns the file "
            "path. FREE. Without job_id it lists the latest orders made from this computer.",
            {
                "job_id": _string("From opengateway_start_video."),
                "wait_seconds": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": 480,
                    "description": "How long to wait here for it to finish. Default 45.",
                },
                "save_to": SAVE_TO,
            },
            box.video_status,
            idempotent=True,
        ),
        Tool(
            "opengateway_decide",
            "Judge content",
            "Get quick, structured judgments instead of prose: the probability of a yes, the best "
            "of several options, or a score on a scale, for up to 64 questions at once about a "
            "text, JSON, pictures or video frames. Good for sorting, moderation and routing. "
            "BILLED per input token to the user's OpenGateway balance; very cheap.",
            {
                "content": _string("What is judged: text, or a JSON object or array as text."),
                "questions": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 64,
                    "items": question,
                    "description": "The questions.",
                },
                "images": _strings("Absolute paths of pictures to judge.", 1, 8),
                "video_frames": _strings("Absolute paths of frames, in order.", 1, 16),
                "fps": {"type": "number", "description": "Frames per second. Default 1."},
                "model": _string(
                    f"Default {DECIDE_TEXT_MODEL}, or {DECIDE_IMAGE_MODEL} with pictures. "
                    "openai/gpt-6-luna also answers these questions."
                ),
                "estimate_only": ESTIMATE,
            },
            box.decide,
            required=("content", "questions"),
        ),
        Tool(
            "opengateway_embed",
            "Embed or rank texts",
            "Turn texts into vectors saved as a JSON file, or rank documents by how well they "
            "match a query. Strong for Korean. BILLED per token to the user's OpenGateway balance.",
            {
                "texts": _strings("Texts to embed; the vectors go to a file.", 1, 2048),
                "query": _string("Ranking: what to look for."),
                "documents": _strings("Ranking: the texts to rank.", 1, 2048),
                "input_type": _choice("For texts. Default document.", "document", "query"),
                "dimensions": {"type": "integer", "minimum": 1, "maximum": 8192, "description": "2048 or 4096."},
                "model": _string(f"Default {EMBED_MODEL}."),
                "save_to": SAVE_TO,
                "estimate_only": ESTIMATE,
            },
            box.embed,
        ),
        Tool(
            "opengateway_credits",
            "OpenGateway balance",
            "Show the balance in US dollars, credits for single models and the key's spending "
            "limits. FREE.",
            {},
            box.credits,
            read_only=True,
        ),
        Tool(
            "opengateway_models",
            "Models and prices",
            "List the models the user's key may use, with prices. FREE.",
            {
                "use_for": _choice("Only models for this job.", *ENDPOINTS),
                "search": _string("Part of a model ID, such as claude or image."),
                "whole_catalog": {
                    "type": "boolean",
                    "description": "Also list models this key may not use. Default false.",
                },
            },
            box.list_models,
            read_only=True,
        ),
        Tool(
            "opengateway_generation_cost",
            "Cost of one answer",
            "Look up what one opengateway_chat answer really cost, by the id it returned. FREE.",
            {"generation_id": _string("The id from opengateway_chat.")},
            box.generation_cost,
            required=("generation_id",),
            read_only=True,
        ),
    ]
