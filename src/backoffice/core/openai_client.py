<<<<<<< HEAD
"""OpenAI implementation of contracts.tools.LLM. Models and key come from env vars only."""
from __future__ import annotations

import base64
import os
import subprocess

from backoffice.contracts.tools import LLMInvalidOutput, MediaItem, T

_EXT = {"audio/ogg": "ogg", "audio/mpeg": "mp3", "audio/mp4": "m4a", "audio/amr": "amr",
        "audio/wav": "wav", "audio/webm": "webm", "audio/x-m4a": "m4a"}


class OpenAILLM:
    def __init__(self, client=None):
        self._client = client

    @property
    def client(self):
        if self._client is None:
            from openai import OpenAI
            self._client = OpenAI(api_key=os.environ["OPENAI_API_KEY"])
        return self._client

    def complete(self, system: str, user: str, schema: type[T], images: list[MediaItem] | None = None) -> T:
        content: list[dict] = [{"type": "text", "text": user}]
        for im in images or []:
            b64 = base64.b64encode(im.data).decode()
            content.append({"type": "image_url", "image_url": {"url": f"data:{im.content_type};base64,{b64}"}})
        messages = [{"role": "system", "content": system}, {"role": "user", "content": content}]
        model = os.environ["OPENAI_MODEL"]
        cause = ""
        for attempt in range(2):  # retry once on 429 / 5xx / timeout / connection; other 4xx fail at once
            try:
                resp = self.client.chat.completions.parse(model=model, messages=messages, response_format=schema)
                return schema.model_validate_json(resp.choices[0].message.content or "")  # our own validation
            except ValueError:  # bad JSON / pydantic ValidationError: not retried
                break
            except Exception as e:
                status = getattr(e, "status_code", None)  # only class + status: never the message/body/key
                cause = f"llm_error: {type(e).__name__}" + (f" {status}" if status else "")
                if attempt == 1 or (status and status != 429 and status < 500):
                    break
        un = getattr(schema, "unclear", None)
        if un is None:
            raise LLMInvalidOutput(schema.__name__)
        return un(cause) if cause else un()

    def transcribe(self, audio: MediaItem) -> str:
        model = os.environ["OPENAI_TRANSCRIBE_MODEL"]
        ext = _EXT.get(audio.content_type.split(";")[0].strip().lower(), "ogg")
        try:
            r = self.client.audio.transcriptions.create(model=model, file=(f"audio.{ext}", audio.data, audio.content_type))
        except Exception as e:  # format rejected -> convert with ffmpeg to mp3 and retry once
            if "400" not in str(e) and "format" not in str(e).lower():
                raise
            mp3 = subprocess.run(["ffmpeg", "-loglevel", "error", "-i", "pipe:0", "-f", "mp3", "pipe:1"],
                                 input=audio.data, capture_output=True, check=True).stdout
            r = self.client.audio.transcriptions.create(model=model, file=("audio.mp3", mp3, "audio/mpeg"))
        return r.text
=======
"""OpenAI-backed implementation of ``contracts.tools.LLM``.

Every reasoning step uses Structured Outputs (``response_format=<pydantic model>``). If the
model refuses or returns output that does not validate, the schema's ``unclear()`` is
returned so the pipeline never acts on invalid output. Model names come only from env vars;
nothing is hardcoded.
"""
from __future__ import annotations

import base64
import json
import os

from pydantic import BaseModel, ValidationError

from ..contracts.tools import LLMInvalidOutput, MediaItem


def _data_uri(media: MediaItem) -> str:
    encoded = base64.b64encode(media.data).decode("ascii")
    return f"data:{media.content_type or 'application/octet-stream'};base64,{encoded}"


def _unclear_or_raise(schema: type[BaseModel], exc: Exception) -> BaseModel:
    unclear = getattr(schema, "unclear", None)
    if callable(unclear):
        try:
            return unclear()
        except Exception:
            pass
    raise LLMInvalidOutput(str(exc)) from exc


class OpenAIClient:
    """``LLM`` implementation. Lazy client so importing never needs a key."""

    def __init__(self, client=None, model: str | None = None,
                 transcribe_model: str | None = None) -> None:
        self._client = client
        self._model = model or os.environ.get("OPENAI_MODEL", "")
        self._transcribe_model = transcribe_model or os.environ.get("OPENAI_TRANSCRIBE_MODEL", "")

    def _sdk(self):
        if self._client is None:
            from openai import OpenAI
            self._client = OpenAI()  # reads OPENAI_API_KEY from the environment
        return self._client

    def complete(self, system: str, user: str, schema, images: list[MediaItem] | None = None):
        if not self._model:
            raise RuntimeError("OPENAI_MODEL is not set (see .env.example)")
        messages: list[dict] = [{"role": "system", "content": system}]
        if images:
            content: list[dict] = [{"type": "text", "text": user}]
            content += [{"type": "image_url", "image_url": {"url": _data_uri(m)}} for m in images]
            messages.append({"role": "user", "content": content})
        else:
            messages.append({"role": "user", "content": user})

        try:
            completion = self._sdk().beta.chat.completions.parse(
                model=self._model, messages=messages, response_format=schema)
            message = completion.choices[0].message
            if getattr(message, "refusal", None):
                return _unclear_or_raise(schema, ValueError("model refused"))
            parsed = getattr(message, "parsed", None)
            if parsed is None:
                return _unclear_or_raise(schema, ValueError("no parsed output"))
            if not isinstance(parsed, schema):
                return schema.model_validate(parsed)
            return parsed
        except (ValidationError, json.JSONDecodeError, ValueError) as exc:
            return _unclear_or_raise(schema, exc)
        except Exception as exc:  # API/network failures are treated as "unclear", never acted on
            return _unclear_or_raise(schema, exc)

    def transcribe(self, audio: MediaItem) -> str:
        if not self._transcribe_model:
            raise RuntimeError("OPENAI_TRANSCRIBE_MODEL is not set (see .env.example)")
        extension = {
            "audio/ogg": ".ogg", "audio/mpeg": ".mp3", "audio/mp4": ".m4a",
            "audio/wav": ".wav", "audio/webm": ".webm", "audio/opus": ".opus",
        }.get((audio.content_type or "").lower(), ".ogg")
        result = self._sdk().audio.transcriptions.create(
            model=self._transcribe_model,
            file=(f"note{extension}", audio.data, audio.content_type or "audio/ogg"),
        )
        text = getattr(result, "text", None)
        if text is None:
            text = str(result)
        return text
>>>>>>> ca2eb7e (messages)
