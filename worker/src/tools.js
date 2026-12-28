// Generated from scripts/opengateway_mcp/schemas.py (minus save_to/preview).
export default [
 {
  "name": "opengateway_chat",
  "title": "Ask a model",
  "description": "Send one prompt, with pictures if needed, to any language model on OpenGateway (GPT, Claude, Gemini, DeepSeek, Qwen and more) and return its answer, tokens and cost. BILLED per token to the user's OpenGateway balance. The model sees only what you pass here, not this conversation.",
  "inputSchema": {
   "type": "object",
   "properties": {
    "prompt": {
     "type": "string",
     "description": "The whole request, including any context the model needs."
    },
    "system": {
     "type": "string",
     "description": "Standing instructions for the model. Optional."
    },
    "model": {
     "type": "string",
     "description": "Model ID as owner/name. Default deepseek/deepseek-v4.1-flash-eco. opengateway_models with use_for=chat lists them with prices."
    },
    "images": {
     "type": "array",
     "items": {
      "type": "string"
     },
     "minItems": 1,
     "maxItems": 16,
     "description": "Absolute paths of pictures the model should see."
    },
    "max_output_tokens": {
     "type": "integer",
     "minimum": 1,
     "maximum": 200000,
     "description": "Optional."
    },
    "temperature": {
     "type": "number",
     "minimum": 0,
     "maximum": 2
    },
    "reasoning_effort": {
     "type": "string",
     "enum": [
      "none",
      "minimal",
      "low",
      "medium",
      "high",
      "xhigh"
     ],
     "description": "For reasoning models; which values work depends on the model."
    },
    "json": {
     "type": "boolean",
     "description": "Ask for a JSON object as the answer."
    }
   },
   "additionalProperties": false,
   "required": [
    "prompt"
   ]
  },
  "annotations": {
   "title": "Ask a model",
   "readOnlyHint": false,
   "destructiveHint": false,
   "idempotentHint": false,
   "openWorldHint": true
  }
 },
 {
  "name": "opengateway_text_to_speech",
  "title": "Text to speech",
  "description": "Turn text into a spoken audio file (TTS) and return its path. BILLED per character to the user's OpenGateway balance: $10 per 1M characters on 2026-12-26.",
  "inputSchema": {
   "type": "object",
   "properties": {
    "text": {
     "type": "string",
     "description": "The words to speak."
    },
    "voice": {
     "type": "string",
     "description": "sohee, ryan, aiden, serena, vivian, dylan, eric, uncle_fu or ono_anna. Default: one that suits the text's language (sohee for Korean)."
    },
    "language": {
     "type": "string",
     "description": "Such as Korean or English. Default Auto."
    },
    "speed": {
     "type": "number",
     "minimum": 0.25,
     "maximum": 4
    },
    "format": {
     "type": "string",
     "enum": [
      "mp3",
      "wav",
      "opus",
      "flac"
     ],
     "description": "Default mp3."
    },
    "model": {
     "type": "string",
     "description": "Default sionic-ai/qwen3-tts-1.7b."
    }
   },
   "additionalProperties": false,
   "required": [
    "text"
   ]
  },
  "annotations": {
   "title": "Text to speech",
   "readOnlyHint": false,
   "destructiveHint": false,
   "idempotentHint": false,
   "openWorldHint": true
  }
 },
 {
  "name": "opengateway_transcribe",
  "title": "Speech to text",
  "description": "Write down what is said in an audio or video file (STT), up to 100 MiB. BILLED per minute to the user's OpenGateway balance: $0.002 per minute on 2026-12-26.",
  "inputSchema": {
   "type": "object",
   "properties": {
    "audio": {
     "type": "string",
     "description": "Absolute path of the recording (mp3, m4a, wav, ogg, flac, mp4…)."
    },
    "language": {
     "type": "string",
     "description": "Language code such as ko or en, if known."
    },
    "prompt": {
     "type": "string",
     "description": "Names or terms that occur in it, to spell them right."
    },
    "model": {
     "type": "string",
     "description": "Default sionic-ai/qwen3-asr-1.7b."
    }
   },
   "additionalProperties": false,
   "required": [
    "audio"
   ]
  },
  "annotations": {
   "title": "Speech to text",
   "readOnlyHint": false,
   "destructiveHint": false,
   "idempotentHint": false,
   "openWorldHint": true
  }
 },
 {
  "name": "opengateway_generate_image",
  "title": "Generate an image",
  "description": "Create pictures from a description and save them; returns the file paths. BILLED per image or token to the user's OpenGateway balance.",
  "inputSchema": {
   "type": "object",
   "properties": {
    "prompt": {
     "type": "string",
     "description": "What the picture should show, or what to change."
    },
    "model": {
     "type": "string",
     "description": "Default sionic-ai/flux-3-image-klein, $0.010 per image on 2026-12-26. Others: opengateway_models with use_for=image or image_edit."
    },
    "size": {
     "type": "string",
     "description": "landscape (default), square, portrait, auto, or WIDTHxHEIGHT."
    },
    "quality": {
     "type": "string",
     "enum": [
      "auto",
      "low",
      "medium",
      "high"
     ],
     "description": "Only some models use it."
    },
    "background": {
     "type": "string",
     "enum": [
      "auto",
      "transparent",
      "opaque"
     ],
     "description": "Only some models use it."
    },
    "format": {
     "type": "string",
     "enum": [
      "png",
      "jpeg",
      "webp"
     ],
     "description": "File format, where the model lets you choose."
    },
    "n": {
     "type": "integer",
     "minimum": 1,
     "maximum": 10,
     "description": "How many pictures; each is billed. Default 1."
    }
   },
   "additionalProperties": false,
   "required": [
    "prompt"
   ]
  },
  "annotations": {
   "title": "Generate an image",
   "readOnlyHint": false,
   "destructiveHint": false,
   "idempotentHint": false,
   "openWorldHint": true
  }
 },
 {
  "name": "opengateway_edit_image",
  "title": "Edit images",
  "description": "Change existing pictures, or combine several, following a description. The originals stay as they are; returns the new files' paths. BILLED per image or token to the user's OpenGateway balance.",
  "inputSchema": {
   "type": "object",
   "properties": {
    "images": {
     "type": "array",
     "items": {
      "type": "string"
     },
     "minItems": 1,
     "maxItems": 16,
     "description": "Absolute paths of the pictures to work from."
    },
    "prompt": {
     "type": "string",
     "description": "What the picture should show, or what to change."
    },
    "model": {
     "type": "string",
     "description": "Default sionic-ai/flux-3-image-klein, $0.010 per image on 2026-12-26. Others: opengateway_models with use_for=image or image_edit."
    },
    "size": {
     "type": "string",
     "description": "landscape (default), square, portrait, auto, or WIDTHxHEIGHT."
    },
    "quality": {
     "type": "string",
     "enum": [
      "auto",
      "low",
      "medium",
      "high"
     ],
     "description": "Only some models use it."
    },
    "background": {
     "type": "string",
     "enum": [
      "auto",
      "transparent",
      "opaque"
     ],
     "description": "Only some models use it."
    },
    "format": {
     "type": "string",
     "enum": [
      "png",
      "jpeg",
      "webp"
     ],
     "description": "File format, where the model lets you choose."
    },
    "n": {
     "type": "integer",
     "minimum": 1,
     "maximum": 10,
     "description": "How many pictures; each is billed. Default 1."
    }
   },
   "additionalProperties": false,
   "required": [
    "images",
    "prompt"
   ]
  },
  "annotations": {
   "title": "Edit images",
   "readOnlyHint": false,
   "destructiveHint": false,
   "idempotentHint": false,
   "openWorldHint": true
  }
 },
 {
  "name": "opengateway_start_video",
  "title": "Start a video",
  "description": "Order a video of 4 to 15 seconds from a description, or from a first picture. BILLED per second to the user's OpenGateway balance; with MiniMax H3 on 2026-12-26 $0.038 at 480p, $0.08 at 768p, $0.13 at 2K, so 6 s at 768p cost about $0.48. Tell the user the price first. Returns a job_id at once; fetch the file with opengateway_video_status.",
  "inputSchema": {
   "type": "object",
   "properties": {
    "prompt": {
     "type": "string",
     "description": "What happens in the video, including camera and mood."
    },
    "image": {
     "type": "string",
     "description": "Absolute path of a picture to start from. Optional."
    },
    "seconds": {
     "type": "integer",
     "minimum": 4,
     "maximum": 15,
     "description": "Length. Default 6."
    },
    "aspect_ratio": {
     "type": "string",
     "enum": [
      "16:9",
      "9:16",
      "1:1",
      "4:3",
      "3:4",
      "21:9"
     ],
     "description": "Default 16:9."
    },
    "resolution": {
     "type": "string",
     "enum": [
      "480p",
      "768p",
      "2K"
     ],
     "description": "Default 768p."
    },
    "model": {
     "type": "string",
     "description": "Default minimax/MiniMax-H3."
    },
    "new_take": {
     "type": "boolean",
     "description": "Order the very same video once more, billed again. Only when the user asks for another take."
    }
   },
   "additionalProperties": false,
   "required": [
    "prompt"
   ]
  },
  "annotations": {
   "title": "Start a video",
   "readOnlyHint": false,
   "destructiveHint": false,
   "idempotentHint": false,
   "openWorldHint": true
  }
 },
 {
  "name": "opengateway_video_status",
  "title": "Check or fetch a video",
  "description": "See how far an ordered video is and save it when it is finished; returns the file path. FREE. Without job_id it lists the latest orders made from this computer.",
  "inputSchema": {
   "type": "object",
   "properties": {
    "job_id": {
     "type": "string",
     "description": "From opengateway_start_video."
    },
    "wait_seconds": {
     "type": "integer",
     "minimum": 0,
     "maximum": 480,
     "description": "How long to wait here for it to finish. Default 45."
    }
   },
   "additionalProperties": false
  },
  "annotations": {
   "title": "Check or fetch a video",
   "readOnlyHint": false,
   "destructiveHint": false,
   "idempotentHint": true,
   "openWorldHint": true
  }
 },
 {
  "name": "opengateway_decide",
  "title": "Judge content",
  "description": "Get quick, structured judgments instead of prose: the probability of a yes, the best of several options, or a score on a scale, for up to 64 questions at once about a text, JSON, pictures or video frames. Good for sorting, moderation and routing. BILLED per input token to the user's OpenGateway balance; very cheap.",
  "inputSchema": {
   "type": "object",
   "properties": {
    "content": {
     "type": "string",
     "description": "What is judged: text, or a JSON object or array as text."
    },
    "questions": {
     "type": "array",
     "minItems": 1,
     "maxItems": 64,
     "items": {
      "type": "object",
      "properties": {
       "id": {
        "type": "string",
        "description": "A short name of your own for the answer."
       },
       "type": {
        "type": "string",
        "enum": [
         "yes_no",
         "choice",
         "score"
        ],
        "description": "Kind of answer."
       },
       "question": {
        "type": "string",
        "description": "What to judge about the content."
       },
       "yes_means": {
        "type": "string",
        "description": "yes_no: what counts as yes. Optional."
       },
       "no_means": {
        "type": "string",
        "description": "yes_no: what counts as no. Optional."
       },
       "options": {
        "type": "array",
        "description": "choice: two or more options.",
        "items": {
         "type": "object",
         "properties": {
          "name": {
           "type": "string",
           "description": "The option."
          },
          "description": {
           "type": "string",
           "description": "When it applies. Optional."
          }
         },
         "required": [
          "name"
         ]
        }
       },
       "levels": {
        "type": "array",
        "items": {
         "type": "string"
        },
        "description": "score: two to ten levels in words, from low to high."
       }
      },
      "required": [
       "id",
       "type",
       "question"
      ]
     },
     "description": "The questions."
    },
    "images": {
     "type": "array",
     "items": {
      "type": "string"
     },
     "minItems": 1,
     "maxItems": 8,
     "description": "Absolute paths of pictures to judge."
    },
    "video_frames": {
     "type": "array",
     "items": {
      "type": "string"
     },
     "minItems": 1,
     "maxItems": 16,
     "description": "Absolute paths of frames, in order."
    },
    "fps": {
     "type": "number",
     "description": "Frames per second. Default 1."
    },
    "model": {
     "type": "string",
     "description": "Default sionic-ai/decider-4b, or sionic-ai/jev-omni with pictures. openai/gpt-6-luna also answers these questions."
    }
   },
   "additionalProperties": false,
   "required": [
    "content",
    "questions"
   ]
  },
  "annotations": {
   "title": "Judge content",
   "readOnlyHint": false,
   "destructiveHint": false,
   "idempotentHint": false,
   "openWorldHint": true
  }
 },
 {
  "name": "opengateway_embed",
  "title": "Embed or rank texts",
  "description": "Turn texts into vectors saved as a JSON file, or rank documents by how well they match a query. Strong for Korean. BILLED per token to the user's OpenGateway balance.",
  "inputSchema": {
   "type": "object",
   "properties": {
    "texts": {
     "type": "array",
     "items": {
      "type": "string"
     },
     "minItems": 1,
     "maxItems": 2048,
     "description": "Texts to embed; the vectors go to a file."
    },
    "query": {
     "type": "string",
     "description": "Ranking: what to look for."
    },
    "documents": {
     "type": "array",
     "items": {
      "type": "string"
     },
     "minItems": 1,
     "maxItems": 2048,
     "description": "Ranking: the texts to rank."
    },
    "input_type": {
     "type": "string",
     "enum": [
      "document",
      "query"
     ],
     "description": "For texts. Default document."
    },
    "dimensions": {
     "type": "integer",
     "minimum": 1,
     "maximum": 8192,
     "description": "2048 or 4096."
    },
    "model": {
     "type": "string",
     "description": "Default sionic-ai/comsat-embed-ko-8b-preview."
    }
   },
   "additionalProperties": false
  },
  "annotations": {
   "title": "Embed or rank texts",
   "readOnlyHint": false,
   "destructiveHint": false,
   "idempotentHint": false,
   "openWorldHint": true
  }
 },
 {
  "name": "opengateway_credits",
  "title": "OpenGateway balance",
  "description": "Show the balance in US dollars, credits for single models and the key's spending limits. FREE.",
  "inputSchema": {
   "type": "object",
   "properties": {},
   "additionalProperties": false
  },
  "annotations": {
   "title": "OpenGateway balance",
   "readOnlyHint": true,
   "destructiveHint": false,
   "idempotentHint": true,
   "openWorldHint": true
  }
 },
 {
  "name": "opengateway_models",
  "title": "Models and prices",
  "description": "List the models the user's key may use, with prices. FREE.",
  "inputSchema": {
   "type": "object",
   "properties": {
    "use_for": {
     "type": "string",
     "enum": [
      "chat",
      "text_to_speech",
      "transcription",
      "image",
      "image_edit",
      "video",
      "decision",
      "embedding"
     ],
     "description": "Only models for this job."
    },
    "search": {
     "type": "string",
     "description": "Part of a model ID, such as claude or image."
    },
    "whole_catalog": {
     "type": "boolean",
     "description": "Also list models this key may not use. Default false."
    }
   },
   "additionalProperties": false
  },
  "annotations": {
   "title": "Models and prices",
   "readOnlyHint": true,
   "destructiveHint": false,
   "idempotentHint": true,
   "openWorldHint": true
  }
 },
 {
  "name": "opengateway_generation_cost",
  "title": "Cost of one answer",
  "description": "Look up what one opengateway_chat answer really cost, by the id it returned. FREE.",
  "inputSchema": {
   "type": "object",
   "properties": {
    "generation_id": {
     "type": "string",
     "description": "The id from opengateway_chat."
    }
   },
   "additionalProperties": false,
   "required": [
    "generation_id"
   ]
  },
  "annotations": {
   "title": "Cost of one answer",
   "readOnlyHint": true,
   "destructiveHint": false,
   "idempotentHint": true,
   "openWorldHint": true
  }
 }
];
