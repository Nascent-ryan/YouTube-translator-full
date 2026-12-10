import json
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from youtube_translator_desktop.models import VideoMetadata
from youtube_translator_desktop.services.errors import TranslationError
from youtube_translator_desktop.services.openai_translator import OpenAITranslator
from youtube_translator_desktop.services.pipeline import GenerationPipeline
from youtube_translator_desktop.services.subtitle_downloader_v3 import DownloadResult


def _work_dir(prefix: str) -> Path:
    path = Path(".pytest_tmp") / f"{prefix}_{uuid4().hex}"
    path.mkdir(parents=True, exist_ok=True)
    return path


def test_openai_translator_is_disabled_without_key() -> None:
    translator = OpenAITranslator(api_key=None)

    assert not translator.is_enabled()


def test_openai_translator_finds_english_vtt() -> None:
    work_dir = _work_dir("openai_translator")
    english_path = work_dir / "sample.en.vtt"
    korean_path = work_dir / "sample.ko.vtt"
    english_path.write_text("WEBVTT\n", encoding="utf-8")
    korean_path.write_text("WEBVTT\n", encoding="utf-8")
    download_result = DownloadResult(
        metadata=VideoMetadata(video_id="sample", url="https://youtu.be/sample", title="Sample"),
        vtt_path=korean_path,
        related_vtt_paths=[korean_path, english_path],
    )

    translator = OpenAITranslator(api_key="test")

    assert translator._find_english_vtt(download_result) == english_path


def test_openai_translator_batches_by_character_count() -> None:
    translator = OpenAITranslator(api_key="test", max_batch_chars=10)

    batches = translator._batches(["12345", "67890", "abc"])

    assert batches == [(0, ["12345", "67890"]), (2, ["abc"])]


def test_openai_translator_uses_strict_schema_and_preserves_id_order() -> None:
    class FakeResponses:
        def __init__(self) -> None:
            self.kwargs = None

        def create(self, **kwargs):
            self.kwargs = kwargs
            return SimpleNamespace(
                status="completed",
                error=None,
                output=[],
                output_text=json.dumps(
                    {
                        "translations": [
                            {"id": 6, "ko": "두 번째 문장임"},
                            {"id": 5, "ko": "첫 번째 문장임"},
                        ]
                    },
                    ensure_ascii=False,
                ),
            )

    responses = FakeResponses()
    translator = OpenAITranslator(
        api_key="test",
        client=SimpleNamespace(responses=responses),
    )

    translated = translator._translate_batch(
        5,
        ["This is the first source sentence.", "This is the second source sentence."],
    )

    assert translated == ["첫 번째 문장임", "두 번째 문장임"]
    assert responses.kwargs["text"]["format"]["type"] == "json_schema"
    assert responses.kwargs["text"]["format"]["strict"] is True
    translations_schema = responses.kwargs["text"]["format"]["schema"]["properties"]["translations"]
    assert translations_schema["minItems"] == 2
    assert translations_schema["maxItems"] == 2
    assert responses.kwargs["store"] is False


def test_openai_translator_splits_a_batch_when_items_are_missing() -> None:
    class FakeResponses:
        def __init__(self) -> None:
            self.batch_sizes: list[int] = []

        def create(self, **kwargs):
            items = json.loads(kwargs["input"][1]["content"])["items"]
            self.batch_sizes.append(len(items))
            returned_items = items if len(items) == 1 else items[:1]
            translations = [
                {"id": item["id"], "ko": f"한국어 번역 {item['id']}"}
                for item in returned_items
            ]
            return SimpleNamespace(
                status="completed",
                error=None,
                output=[],
                output_text=json.dumps({"translations": translations}, ensure_ascii=False),
            )

    responses = FakeResponses()
    translator = OpenAITranslator(
        api_key="test",
        client=SimpleNamespace(responses=responses),
    )

    translated = translator._translate_batches(
        ["The first source sentence is long enough.", "The second source sentence is also long enough."]
    )

    assert translated == ["한국어 번역 0", "한국어 번역 1"]
    assert responses.batch_sizes == [2, 1, 1]


def test_openai_translator_uses_selected_non_english_vtt_as_fallback() -> None:
    work_dir = _work_dir("non_english_vtt")
    arabic_path = work_dir / "sample.ar.browser.vtt"
    arabic_path.write_text("WEBVTT\n", encoding="utf-8")
    download_result = DownloadResult(
        metadata=VideoMetadata(video_id="sample", url="https://youtu.be/sample", title="Sample"),
        vtt_path=arabic_path,
        related_vtt_paths=[arabic_path],
    )

    translator = OpenAITranslator(api_key="test")

    assert translator._find_source_vtt(download_result) == arabic_path


def test_pipeline_does_not_fall_back_to_source_text_when_translation_fails() -> None:
    class FailingTranslator:
        @staticmethod
        def is_enabled() -> bool:
            return True

        @staticmethod
        def translate(*args, **kwargs):
            raise TranslationError("번역 실패")

    work_dir = _work_dir("translation_failure")
    source_path = work_dir / "sample.en.vtt"
    source_path.write_text("WEBVTT\n", encoding="utf-8")
    download_result = DownloadResult(
        metadata=VideoMetadata(video_id="sample", url="https://youtu.be/sample", title="Sample"),
        vtt_path=source_path,
        related_vtt_paths=[source_path],
    )
    pipeline = GenerationPipeline(
        subtitle_downloader=None,
        vtt_converter=None,
        postprocessor=None,
        markdown_exporter=None,
        original_markdown_builder=None,
        openai_translator=FailingTranslator(),
    )

    with pytest.raises(TranslationError, match="번역 실패"):
        pipeline.run_download_result(download_result, work_dir)



def test_web_job_limits_sdk_request_time_and_disables_hidden_retries(monkeypatch):
    from types import SimpleNamespace
    import pytest
    from youtube_translator_desktop.services import openai_translator as module
    from youtube_translator_desktop.services.errors import TranslationError

    now = [40.0]
    calls = []

    def with_options(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(responses=SimpleNamespace(create=lambda **payload: payload))

    monkeypatch.setattr(module, "monotonic", lambda: now[0])
    translator = module.OpenAITranslator(
        "test", client=SimpleNamespace(with_options=with_options), job_timeout_seconds=60,
    )
    token = module._JOB_STARTED.set(0.0)
    try:
        assert translator._request_response(optional_attribution=True, model="test") == {"model": "test"}
        assert calls[-1] == {"timeout": 5.0, "max_retries": 0}
        now[0] = 50.0
        with pytest.raises(TranslationError, match="제한 시간"):
            translator._request_response(optional_attribution=True, model="test")
        assert translator._request_response(model="test") == {"model": "test"}
        assert calls[-1] == {"timeout": 10.0, "max_retries": 0}
        now[0] = 60.0
        with pytest.raises(TranslationError, match="제한 시간"):
            translator._request_response(model="test")
    finally:
        module._JOB_STARTED.reset(token)
