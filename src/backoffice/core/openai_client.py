"""OpenAI implementation of contracts.tools.LLM. Models and key come from env vars only."""
from __future__ import annotations

import base64
import os
import subprocess

from backoffice.contracts.llm_steps import ResearchResult, ResearchSource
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

    def research(self, question: str) -> ResearchResult:
        """Responses API web_search. Raises on failure; the caller says "not available". https sources only."""
        from .prompts import RESEARCH_SYSTEM
        r = self.client.responses.create(model=os.environ["OPENAI_MODEL"], tools=[{"type": "web_search"}],
                                         instructions=RESEARCH_SYSTEM, input=question)
        seen: dict[str, str] = {}
        for out in getattr(r, "output", None) or []:
            for part in getattr(out, "content", None) or []:
                for a in getattr(part, "annotations", None) or []:
                    url = getattr(a, "url", "") or ""
                    if getattr(a, "type", "") == "url_citation" and url.startswith("https://"):
                        seen.setdefault(url, getattr(a, "title", "") or "")
        return ResearchResult(answer=r.output_text or "",
                              sources=[ResearchSource(title=t, url=u) for u, t in list(seen.items())[:8]])
