from pathlib import Path

from youtube_translator_desktop.models import MAX_VIDEO_DESCRIPTION_CHARS
from youtube_translator_desktop.services.subtitle_downloader_v3 import SubtitleDownloader


def test_missing_vtt_error_keeps_ytdlp_login_diagnostic() -> None:
    downloader = SubtitleDownloader()

    message = downloader._build_missing_vtt_error(
        "ERROR: [youtube] Sign in to confirm you're not a bot"
    )

    assert "로그인" in message


def test_missing_vtt_error_keeps_ytdlp_subtitle_diagnostic() -> None:
    downloader = SubtitleDownloader()

    message = downloader._build_missing_vtt_error("WARNING: There are no subtitles for the requested languages")

    assert "자막" in message


def test_requested_format_error_explains_missing_cookie_file() -> None:
    downloader = SubtitleDownloader(cookies_path=Path("missing-cookies.txt"))

    message = downloader._build_download_error("ERROR: Requested format is not available")

    assert "쿠키" in message


def test_subtitle_downloader_uses_canonical_youtube_url() -> None:
    downloader = SubtitleDownloader()

    assert downloader._canonical_video_url("dQw4w9WgXcQ") == "https://www.youtube.com/watch?v=dQw4w9WgXcQ"


def test_subtitle_downloader_requests_original_auto_caption() -> None:
    downloader = SubtitleDownloader()

    assert ".*-orig" in downloader.subtitle_languages


def test_metadata_preserves_the_video_description_within_prompt_budget() -> None:
    description = "An interview led by the event moderators. " * 200
    metadata = SubtitleDownloader()._metadata_from_payload(
        {"title": "Guest interview", "channel": "Archive", "description": description},
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "dQw4w9WgXcQ",
    )

    assert metadata.description == description[:MAX_VIDEO_DESCRIPTION_CHARS]


def test_rate_limit_error_is_not_reported_as_missing_subtitles() -> None:
    downloader = SubtitleDownloader()

    message = downloader._build_download_error("ERROR: HTTP Error 429: Too Many Requests")

    assert "429" in message
    assert "자막이 없습니다" not in message


def test_po_token_error_is_not_reported_as_missing_subtitles() -> None:
    downloader = SubtitleDownloader()

    message = downloader._build_download_error("WARNING: subtitles require a PO Token")

    assert "PO Token" in message
    assert "자막이 없습니다" not in message


def test_pot_provider_url_is_forwarded_to_ytdlp(monkeypatch) -> None:
    monkeypatch.setenv("YTDLP_POT_PROVIDER_URL", "http://127.0.0.1:4416/")
    downloader = SubtitleDownloader()

    assert downloader._pot_provider_args() == [
        "--extractor-args",
        "youtubepot-bgutilhttp:base_url=http://127.0.0.1:4416",
    ]


def test_creator_caption_matching_source_language_is_preferred() -> None:
    downloader = SubtitleDownloader()

    language = downloader._infer_language(
        {
            "language": "en",
            "subtitles": {"en-US": [{}]},
            "automatic_captions": {"ko": [{}], "en-orig": [{}]},
        }
    )

    assert language == "en-US"


def test_original_automatic_caption_is_preferred_over_translation() -> None:
    downloader = SubtitleDownloader()

    language = downloader._infer_language(
        {
            "language": "en",
            "subtitles": {},
            "automatic_captions": {"ko": [{}], "en-orig": [{}], "en": [{}]},
        }
    )

    assert language == "en-orig"


def test_proxy_url_is_forwarded_to_ytdlp() -> None:
    downloader = SubtitleDownloader(proxy_url="http://user:pass@proxy.example:8080")

    assert downloader._proxy_args() == [
        "--proxy",
        "http://user:pass@proxy.example:8080",
    ]


def test_browser_download_selects_vtt_for_inferred_language() -> None:
    downloader = SubtitleDownloader()
    payload = {
        "subtitles": {
            "en-US": [
                {"ext": "json3", "url": "https://www.youtube.com/api/timedtext?fmt=json3"},
                {"ext": "vtt", "url": "https://www.youtube.com/api/timedtext?fmt=vtt"},
            ]
        },
        "automatic_captions": {"ko": [{"ext": "vtt", "url": "https://example.com/ko.vtt"}]},
    }

    selected = downloader._select_browser_vtt(payload, "en-US")

    assert selected == {"ext": "vtt", "url": "https://www.youtube.com/api/timedtext?fmt=vtt"}


def test_browser_download_only_accepts_youtube_subtitle_hosts() -> None:
    downloader = SubtitleDownloader()

    assert downloader._is_youtube_subtitle_url("https://www.youtube.com/api/timedtext?id=sample")
    assert downloader._is_youtube_subtitle_url("https://sub.googlevideo.com/timedtext?id=sample")
    assert not downloader._is_youtube_subtitle_url("https://example.com/subtitle.vtt")
