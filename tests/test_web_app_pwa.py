from fastapi.testclient import TestClient

from youtube_translator_desktop.config import AppConfig
from youtube_translator_desktop.models import VideoMetadata
from youtube_translator_desktop.services.subtitle_downloader_v3 import BrowserSubtitleSource, SubtitleDownloader
from youtube_translator_desktop.web_app import create_app


def test_web_app_exposes_pwa_assets() -> None:
    client = TestClient(create_app())

    home_response = client.get("/")
    assert home_response.status_code == 200
    assert 'rel="manifest"' in home_response.text
    assert "/sw.js" in home_response.text
    assert 'apple-mobile-web-app-capable' in home_response.text

    manifest_response = client.get("/manifest.webmanifest")
    assert manifest_response.status_code == 200
    assert '"display": "standalone"' in manifest_response.text
    assert '"start_url": "/"' in manifest_response.text
    assert '"/icon.svg"' in manifest_response.text

    sw_response = client.get("/sw.js")
    assert sw_response.status_code == 200
    assert 'CACHE_NAME = "youtube-translator-v9"' in sw_response.text
    assert 'addEventListener("fetch"' in sw_response.text
    assert "cached || networkResponse" in sw_response.text
    assert "event.waitUntil(networkResponse" in sw_response.text

    assert "youtubei/v1/player" in home_response.text
    assert '"Content-Type": "text/plain;charset=UTF-8"' in home_response.text
    assert "audioTrack?.audioIsDefault" in home_response.text
    assert 'const englishTrack = findLanguageTrack("en")' in home_response.text
    assert "const track = englishTrack" in home_response.text
    assert '["shorts", "embed", "live"]' in home_response.text
    assert 'postJson("/api/convert-vtt"' in home_response.text
    assert "details.shortDescription" in home_response.text
    assert "description: source.description" in home_response.text
    assert 'id="original-button"' in home_response.text
    assert home_response.text.index('postJson("/api/original-vtt"') < home_response.text.index('postJson("/api/convert-vtt"')

    icon_response = client.get("/icon.svg")
    assert icon_response.status_code == 200
    assert "<svg" in icon_response.text


def test_prepare_returns_browser_download_source(monkeypatch, tmp_path) -> None:
    def fake_prepare(self, url: str) -> BrowserSubtitleSource:
        return BrowserSubtitleSource(
            metadata=VideoMetadata(
                video_id="dQw4w9WgXcQ",
                url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                title="Sample video",
                channel_name="Sample channel",
                language_code="en-US",
                description="A sample interview description.",
            ),
            subtitle_url="https://www.youtube.com/api/timedtext?fmt=vtt",
            subtitle_format="vtt",
        )

    monkeypatch.setattr(SubtitleDownloader, "prepare_browser_download", fake_prepare)
    config = AppConfig(default_output_dir=tmp_path, cookies_path=None)
    client = TestClient(create_app(config))

    response = client.post("/api/prepare", json={"url": "https://youtu.be/dQw4w9WgXcQ"})

    assert response.status_code == 200
    assert response.json()["subtitle_format"] == "vtt"
    assert response.json()["language_code"] == "en-US"
    assert response.json()["description"] == "A sample interview description."
    assert response.headers["cache-control"] == "no-store"


def test_convert_vtt_runs_existing_pipeline_without_server_download(tmp_path) -> None:
    config = AppConfig(default_output_dir=tmp_path, cookies_path=None)
    client = TestClient(create_app(config))
    vtt_text = """WEBVTT

00:00:00.000 --> 00:00:02.000
Hello from the browser.
"""

    response = client.post(
        "/api/convert-vtt",
        json={
            "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "video_id": "dQw4w9WgXcQ",
            "title": "Sample video",
            "channel": "Sample channel",
            "language_code": "en-US",
            "vtt_text": vtt_text,
        },
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["title"] == "Sample video"
    assert payload["download_url"].startswith("/downloads/")
    assert client.get(payload["download_url"]).status_code == 200
    assert not list(tmp_path.rglob("*.vtt"))



def test_original_vtt_does_not_depend_on_translation(monkeypatch, tmp_path) -> None:
    from youtube_translator_desktop.services.errors import TranslationError
    from youtube_translator_desktop.services.openai_translator import OpenAITranslator

    def timed_out(*args, **kwargs):
        raise TranslationError("한국어 번역 제한 시간")

    monkeypatch.setattr(OpenAITranslator, "translate", timed_out)
    config = AppConfig(default_output_dir=tmp_path, cookies_path=None, openai_api_key="fake",
                       translation_provider="openai")
    client = TestClient(create_app(config))
    body = {
        "url": "https://youtu.be/dQw4w9WgXcQ",
        "video_id": "dQw4w9WgXcQ",
        "title": "Original survives timeout",
        "language_code": "en",
        "vtt_text": "WEBVTT\n\n00:00:00.000 --> 00:00:02.000\nKeep the original sentence.\n",
    }

    original = client.post("/api/original-vtt", json=body)
    assert original.status_code == 200
    assert original.headers["cache-control"] == "no-store"
    assert original.json()["output_name"] == "dQw4w9WgXcQ.en.original.md"
    assert "Keep the original sentence." in original.json()["markdown"]
    assert "English Original" in original.json()["markdown"]

    translated = client.post("/api/convert-vtt", json=body)
    assert translated.status_code == 400
    assert "제한 시간" in translated.json()["detail"]
    assert not list(tmp_path.rglob("*.vtt"))
    assert client.get("/").status_code == 200

    other_language = client.post("/api/original-vtt", json={**body, "language_code": "ko"})
    assert other_language.status_code == 200
    assert "Original Captions" in other_language.json()["markdown"]
    assert "English Original" not in other_language.json()["markdown"]

    invalid = client.post("/api/original-vtt", json={**body, "vtt_text": "not a subtitle"})
    assert invalid.status_code == 400



def test_translation_allows_concurrent_original_download_and_health(monkeypatch, tmp_path) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from youtube_translator_desktop.services.errors import TranslationError
    from youtube_translator_desktop.services.openai_translator import OpenAITranslator

    started, release = Event(), Event()

    def slow_translation(*args, **kwargs):
        started.set()
        assert release.wait(5)
        raise TranslationError("test timeout")

    monkeypatch.setattr(OpenAITranslator, "translate", slow_translation)
    config = AppConfig(default_output_dir=tmp_path, cookies_path=None, openai_api_key="fake",
                       translation_provider="openai")
    app = create_app(config)
    body = {
        "url": "https://youtu.be/dQw4w9WgXcQ", "video_id": "dQw4w9WgXcQ",
        "title": "Concurrent test", "language_code": "en",
        "vtt_text": "WEBVTT\n\n00:00:00.000 --> 00:00:02.000\nKeep this.\n",
    }
    with TestClient(app) as client, ThreadPoolExecutor(max_workers=2) as pool:
        pending = pool.submit(client.post, "/api/convert-vtt", json=body)
        try:
            assert started.wait(2)
            raw = pool.submit(client.post, "/api/original-vtt", json=body).result(timeout=2)
            assert raw.status_code == 200
            assert "Keep this." in raw.json()["markdown"]
            assert pool.submit(client.get, "/").result(timeout=2).status_code == 200
            assert not pending.done()
        finally:
            release.set()
        assert pending.result(timeout=2).status_code == 400
