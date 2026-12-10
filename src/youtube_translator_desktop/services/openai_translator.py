from __future__ import annotations

import json
from contextvars import ContextVar
from time import monotonic
from dataclasses import dataclass, replace
from html import escape
from pathlib import Path
from typing import Any

from .dialogue import INTERVIEW_INSTRUCTIONS, INTERVIEW_SCHEMA, SourceTranscript, prepare_transcript
from .errors import TranslationError
from .subtitle_downloader_v3 import DownloadResult
from .vtt_converter_v5 import VttConverter, VttSegment


# Request-local, even when the web server handles multiple videos concurrently.
_JOB_STARTED: ContextVar[float | None] = ContextVar("translation_job_started", default=None)


TRANSLATION_SCHEMA = {
    "type": "object",
    "properties": {
        "translations": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "integer"},
                    "ko": {"type": "string"},
                },
                "required": ["id", "ko"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["translations"],
    "additionalProperties": False,
}


class _RetryableBatchError(TranslationError):
    """Raised when a smaller translation batch may recover the response."""


@dataclass(slots=True)
class TranslationResult:
    subtitles: DownloadResult
    source: SourceTranscript


@dataclass(slots=True)
class OpenAITranslator:
    api_key: str | None
    model: str = "gpt-5-mini"
    max_batch_chars: int = 3000
    max_output_tokens: int = 8000
    max_split_depth: int = 6
    client: Any | None = None
    job_timeout_seconds: float | None = None

    def is_enabled(self) -> bool:
        return bool(self.api_key)

    def translate(
        self, download_result: DownloadResult, output_dir: Path, converter: VttConverter
    ) -> TranslationResult | None:
        if not self.is_enabled():
            return None
        token = _JOB_STARTED.set(monotonic() if self.job_timeout_seconds is not None else None)
        try:
            return self._translate(download_result, output_dir, converter)
        finally:
            _JOB_STARTED.reset(token)

    def _translate(
        self, download_result: DownloadResult, output_dir: Path, converter: VttConverter
    ) -> TranslationResult:
        source_path = self._find_source_vtt(download_result)
        if source_path is None:
            raise TranslationError("한국어로 번역할 자막 파일을 찾지 못했습니다.")

        source = prepare_transcript(source_path, converter, self._classify_dialogue, metadata=download_result.metadata)
        segments = source.segments
        if not segments:
            raise TranslationError("한국어로 번역할 자막 내용이 없습니다.")

        translated_texts = self._translate_batches([segment.text for segment in segments])
        translated_vtt = self._write_translated_vtt(download_result, output_dir, segments, translated_texts)
        metadata = replace(download_result.metadata, language_code="openai-ko", interview_participants=source.participants)
        related_paths = [translated_vtt, *download_result.related_vtt_paths]
        subtitles = DownloadResult(metadata=metadata, vtt_path=translated_vtt, related_vtt_paths=related_paths)
        return TranslationResult(subtitles, source)

    def _classify_dialogue(self, window: dict[str, Any]) -> Any:
        try:
            response = self._request_response(optional_attribution=True,
                model=self.model,
                input=[
                    {"role": "system", "content": INTERVIEW_INSTRUCTIONS},
                    {"role": "user", "content": json.dumps(window, ensure_ascii=False)},
                ],
                text={"format": {
                    "type": "json_schema", "name": "youtube_speaker_attribution",
                    "schema": INTERVIEW_SCHEMA, "strict": True,
                }},
                max_output_tokens=4500,
                store=False,
            )
            if (self._field(response, "status") not in (None, "completed")
                    or self._field(response, "error") or self._has_refusal(response)):
                return None
            return json.loads(self._field(response, "output_text", "") or "")
        except Exception:
            # Speaker inference is optional; keep the full translation if it fails.
            return None

    def _translate_batches(self, texts: list[str]) -> list[str]:
        translated: list[str] = []
        for batch_start, batch in self._batches(texts):
            translated.extend(self._translate_batch_with_recovery(batch_start, batch))
        if len(translated) != len(texts):
            raise TranslationError("OpenAI 번역 결과의 문장 수가 원문과 일치하지 않습니다. 다시 시도해 주세요.")
        return translated

    def _translate_batch_with_recovery(
        self,
        batch_start: int,
        batch: list[str],
        depth: int = 0,
    ) -> list[str]:
        try:
            return self._translate_batch(batch_start, batch)
        except _RetryableBatchError as exc:
            if len(batch) <= 1 or depth >= self.max_split_depth:
                raise TranslationError(
                    "OpenAI가 일부 자막을 완전한 한국어 번역으로 반환하지 못했습니다. 다시 시도해 주세요."
                ) from exc

            midpoint = len(batch) // 2
            left = self._translate_batch_with_recovery(batch_start, batch[:midpoint], depth + 1)
            right = self._translate_batch_with_recovery(
                batch_start + midpoint,
                batch[midpoint:],
                depth + 1,
            )
            return [*left, *right]

    def _translate_batch(self, batch_start: int, batch: list[str]) -> list[str]:
        items = [{"id": batch_start + index, "text": text} for index, text in enumerate(batch)]

        try:
            response = self._request_response(
                model=self.model,
                input=[
                    {"role": "system", "content": self._build_instructions()},
                    {"role": "user", "content": json.dumps({"items": items}, ensure_ascii=False)},
                ],
                text={
                    "format": {
                        "type": "json_schema",
                        "name": "youtube_subtitle_translation",
                        "schema": self._translation_schema(len(batch)),
                        "strict": True,
                    }
                },
                max_output_tokens=self.max_output_tokens,
                store=False,
            )
        except TranslationError:
            raise
        except Exception as exc:  # pragma: no cover - SDK/network errors vary.
            raise self._request_error(exc) from None

        if self._has_refusal(response):
            raise TranslationError("OpenAI가 해당 자막의 번역을 거절했습니다.")
        status = self._field(response, "status")
        if status and status != "completed":
            raise _RetryableBatchError("OpenAI translation response was incomplete.")
        if self._field(response, "error"):
            raise TranslationError("OpenAI 번역 응답에 오류가 포함되었습니다. 다시 시도해 주세요.")
        output_text = self._field(response, "output_text", "") or ""
        return self._parse_translation_response(output_text, batch_start, batch)

    def _request_response(self, *, optional_attribution: bool = False, **kwargs: Any) -> Any:
        started = _JOB_STARTED.get()
        if started is None or self.job_timeout_seconds is None:
            return self._get_client().responses.create(**kwargs)

        elapsed = monotonic() - started
        budget = min(self.job_timeout_seconds, 45) if optional_attribution else self.job_timeout_seconds
        remaining = budget - elapsed
        if remaining <= 0:
            raise TranslationError("한국어 번역 제한 시간을 넘겼습니다. 원문으로 계속할 수 있습니다.")
        client = self._get_client()
        return client.with_options(timeout=min(30.0, remaining), max_retries=0).responses.create(**kwargs)

    def _get_client(self) -> Any:
        if self.client is not None:
            return self.client
        try:
            from openai import OpenAI
        except ImportError as exc:
            raise TranslationError("OpenAI 패키지가 설치되지 않았습니다. 프로그램을 다시 설치해 주세요.") from exc
        self.client = OpenAI(api_key=self.api_key)
        return self.client

    def _build_instructions(self) -> str:
        return (
            "You are translating YouTube transcript segments from their source language to Korean.\n"
            "Translate every item into natural Korean full-translation prose.\n"
            "Do not summarize, omit, add speaker labels, add bullets, or add timestamps.\n"
            "Preserve technical terms such as CPU, GPU, TSMC, GitHub, RL, inference, and datacenter when useful.\n"
            "Return exactly one translation for every input item, preserve every id, and never merge items."
        )

    @staticmethod
    def _translation_schema(item_count: int) -> dict[str, Any]:
        translations_schema = TRANSLATION_SCHEMA["properties"]["translations"]
        return {
            **TRANSLATION_SCHEMA,
            "properties": {
                **TRANSLATION_SCHEMA["properties"],
                "translations": {
                    **translations_schema,
                    "minItems": item_count,
                    "maxItems": item_count,
                },
            },
        }

    def _parse_translation_response(
        self,
        output_text: str,
        batch_start: int,
        source_batch: list[str],
    ) -> list[str]:
        cleaned = output_text.strip()
        if cleaned.startswith("```"):
            cleaned = cleaned.strip("`")
            if cleaned.lower().startswith("json"):
                cleaned = cleaned[4:].strip()

        try:
            payload = json.loads(cleaned)
            translations = payload.get("translations", [])
        except (json.JSONDecodeError, AttributeError) as exc:
            raise _RetryableBatchError("OpenAI translation response was not valid JSON.") from exc

        if not isinstance(translations, list) or len(translations) != len(source_batch):
            raise _RetryableBatchError("OpenAI translation response did not match the requested batch.")

        translated_by_id: dict[int, str] = {}
        for item in translations:
            if not isinstance(item, dict):
                raise _RetryableBatchError("OpenAI translation response contained an invalid item.")
            item_id = item.get("id")
            value = str(item.get("ko") or "").strip()
            if isinstance(item_id, bool) or not isinstance(item_id, int) or item_id in translated_by_id or not value:
                raise _RetryableBatchError("OpenAI translation response contained an invalid item.")
            translated_by_id[item_id] = value

        expected_ids = list(range(batch_start, batch_start + len(source_batch)))
        if set(translated_by_id) != set(expected_ids):
            raise _RetryableBatchError("OpenAI translation response contained unexpected ids.")
        values = [translated_by_id[item_id] for item_id in expected_ids]

        source_letters = sum(character.isalpha() for text in source_batch for character in text)
        if source_letters >= 20 and not any("가" <= character <= "힣" for text in values for character in text):
            raise _RetryableBatchError("OpenAI translation response did not contain Korean text.")
        return values

    def _find_source_vtt(self, download_result: DownloadResult) -> Path | None:
        english_path = self._find_english_vtt(download_result)
        if english_path is not None:
            return english_path
        if download_result.vtt_path.exists():
            return download_result.vtt_path
        return next((path for path in download_result.related_vtt_paths if path.exists()), None)

    def _batches(self, texts: list[str]) -> list[tuple[int, list[str]]]:
        batches: list[tuple[int, list[str]]] = []
        current: list[str] = []
        current_start = 0
        current_chars = 0

        for index, text in enumerate(texts):
            projected = current_chars + len(text)
            if current and projected > self.max_batch_chars:
                batches.append((current_start, current))
                current = []
                current_start = index
                current_chars = 0
            current.append(text)
            current_chars += len(text)

        if current:
            batches.append((current_start, current))
        return batches

    def _find_english_vtt(self, download_result: DownloadResult) -> Path | None:
        candidates = []
        for path in download_result.related_vtt_paths:
            name = path.name.lower()
            if ".en." in name or ".en-" in name or name.endswith(".en.vtt"):
                candidates.append(path)
        return candidates[0] if candidates else None

    @staticmethod
    def _field(value: Any, name: str, default: Any = None) -> Any:
        if isinstance(value, dict):
            return value.get(name, default)
        return getattr(value, name, default)

    def _has_refusal(self, response: Any) -> bool:
        for output in self._field(response, "output", []) or []:
            if self._field(output, "type") == "refusal":
                return True
            for content in self._field(output, "content", []) or []:
                if self._field(content, "type") == "refusal" or self._field(content, "refusal"):
                    return True
        return False

    @staticmethod
    def _request_error(exc: Exception) -> TranslationError:
        name = type(exc).__name__
        status = getattr(exc, "status_code", None)
        if name in {"AuthenticationError", "PermissionDeniedError"} or status in {401, 403}:
            message = "OpenAI 인증에 실패했습니다. 설정된 API 키와 프로젝트 권한을 확인해 주세요."
        elif name == "RateLimitError" or status == 429:
            message = "OpenAI 사용 한도 또는 요청 제한에 도달했습니다. 결제·잔액을 확인하거나 잠시 후 다시 시도해 주세요."
        elif name in {"APITimeoutError", "APIConnectionError", "TimeoutError", "ConnectionError"}:
            message = "OpenAI 연결이 실패하거나 응답 시간이 초과되었습니다. 잠시 후 다시 시도해 주세요."
        elif name in {"BadRequestError", "NotFoundError"} or status in {400, 404}:
            message = "OpenAI 요청을 처리할 수 없습니다. 설정된 모델 이름과 사용 권한을 확인해 주세요."
        else:
            message = "OpenAI 번역 요청에 실패했습니다. 잠시 후 다시 시도해 주세요."
        return TranslationError(message)

    def _write_translated_vtt(
        self,
        download_result: DownloadResult,
        output_dir: Path,
        segments: list[VttSegment],
        translated_texts: list[str],
    ) -> Path:
        work_dir = output_dir / "downloads"
        work_dir.mkdir(parents=True, exist_ok=True)
        path = work_dir / f"{download_result.metadata.video_id}.openai-ko.vtt"

        lines = ["WEBVTT", ""]
        for index, (segment, text) in enumerate(zip(segments, translated_texts), start=1):
            lines.append(str(index))
            lines.append(f"{segment.start} --> {segment.end}")
            spoken = escape(" ".join(text.splitlines()).strip(), quote=False)
            if segment.speaker:
                spoken = f"<v {escape(segment.speaker, quote=False)}>{spoken}</v>"
            lines.append(spoken)
            lines.append("")

        path.write_text("\n".join(lines), encoding="utf-8")
        return path
