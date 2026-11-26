import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from youtube_translator_desktop.config import AppConfig
from youtube_translator_desktop.models import VideoMetadata
from youtube_translator_desktop.services.dialogue import prepare_transcript
from youtube_translator_desktop.services.openai_translator import OpenAITranslator
from youtube_translator_desktop.services.vtt_converter_v13 import VttConverter
from youtube_translator_desktop.web_app import create_app


INTERVIEW = """WEBVTT

00:00:00.000 --> 00:00:02.000
I'm Alex Rivera. Why did you expand the service? I'm the operations director.

00:00:02.500 --> 00:00:04.000
Our users needed a regional data center. Does that answer your question?

00:00:04.500 --> 00:00:08.000
Yes. What have you learned?
"""


def _classifications():
    return {
        "is_interview": True,
        "turns": [
            {"start": 0, "role": "interviewer"},
            {"start": 2, "role": "interviewee"},
            {"start": 5, "role": "interviewer"},
        ],
        "identities": [
            {"role": "interviewer", "label": "Alex Rivera", "evidence": "I'm Alex Rivera.", "source": "transcript"},
            {"role": "interviewee", "label": "operations director", "evidence": "I'm the operations director.",
             "source": "transcript"},
        ],
    }


def test_web_exports_the_same_dialogue_in_both_files(tmp_path):
    formats = []

    def respond(**kwargs):
        output_format = kwargs["text"]["format"]
        formats.append(output_format["name"])
        request = json.loads(kwargs["input"][1]["content"])
        if output_format["name"] == "youtube_speaker_attribution":
            assert output_format["strict"] is True
            assert request["fragments"][2]["text"] == "I'm the operations director."
            assert request["video"] == {
                "title": "Interview", "channel": "Event Channel", "description": "A conversation about operations.",
            }
            payload = _classifications()
        else:
            korean = [
                "알렉스 리베라입니다. 서비스를 왜 확장했나요?",
                "저는 운영 책임자입니다. 사용자에게 지역 데이터센터가 필요했습니다. 질문에 답이 되었나요?",
                "네. 무엇을 배웠나요?",
            ]
            assert len(request["items"]) == len(korean)
            assert "Does that answer your question?" in request["items"][1]["text"]
            payload = {"translations": [{"id": item["id"], "ko": ko} for item, ko in zip(request["items"], korean)]}
        return SimpleNamespace(status="completed", output_text=json.dumps(payload))

    config = AppConfig(default_output_dir=tmp_path, cookies_path=None)
    app = create_app(config)
    app.state.web_state.pipeline.openai_translator = OpenAITranslator(
        "test", client=SimpleNamespace(responses=SimpleNamespace(create=respond))
    )
    with TestClient(app) as client:
        response = client.post("/api/convert-vtt", json={
            "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "video_id": "dQw4w9WgXcQ", "title": "Interview", "language_code": "en", "vtt_text": INTERVIEW,
            "channel": "Event Channel", "description": "A conversation about operations.",
        })
        assert response.status_code == 200, response.text
        result = response.json()
        korean = client.get(result["download_url"]).text.replace("\r\n", "\n")
        original = client.get(result["original_download_url"]).text.replace("\r\n", "\n")

    for markdown in [korean, original]:
        assert [line for line in markdown.splitlines() if line.startswith("**")] == [
            "**Alex Rivera**", "**operations director**", "**Alex Rivera**",
        ]
        assert "00:00:" not in markdown
    assert "**operations director**\n\n저는 운영 책임자입니다. 사용자에게 지역 데이터센터가 필요했습니다." in korean
    assert "**operations director**\n\nI'm the operations director. Our users" in original
    assert "**Alex Rivera**\n\nYes. What have you learned?" in original
    assert "- 진행자: Alex Rivera\n- 인터뷰이: operations director" in korean
    assert "- Interviewer(s): Alex Rivera\n- Interviewee(s): operations director" in original
    assert '<div class="speaker">Alex Rivera</div>' in result["rendered_html"]
    assert result["warnings"] is None
    assert formats == ["youtube_speaker_attribution", "youtube_subtitle_translation"]


def test_explicit_vtt_voices_are_authoritative_even_in_the_same_cue(tmp_path):
    path = tmp_path / "voices.en.vtt"
    path.write_text("WEBVTT\n\n00:00:00.000 --> 00:00:03.000\n"
                    "<v.primary A &amp; B>Same words.</v> <v Alex>Same words.</v>\n", encoding="utf-8")
    source = prepare_transcript(path, VttConverter(), lambda _: pytest.fail("Already labelled"))

    assert [(segment.speaker, segment.text) for segment in source.segments] == [
        ("A & B", "Same words."), ("Alex", "Same words."),
    ]


def test_unverified_names_and_unknown_spans_do_not_get_invented_labels(tmp_path):
    path = tmp_path / "interview.en.vtt"
    path.write_text(INTERVIEW, encoding="utf-8")
    payload = _classifications()
    payload["turns"].insert(2, {"start": 4, "role": "unknown"})
    payload["identities"] = [
        {"role": "interviewer", "label": "John Doe", "evidence": "I'm John Doe.", "source": "transcript"},
        {"role": "interviewee", "label": "Alex Rivera", "evidence": "Alex Rivera", "source": "transcript"},
    ]
    source = prepare_transcript(path, VttConverter(), lambda _: payload)

    assert [segment.speaker for segment in source.segments] == ["Interviewer", "Interviewee", None, "Interviewer"]
    assert source.segments[2].text == "Does that answer your question?"


@pytest.mark.parametrize("payload,failed", [
    ({"is_interview": False, "turns": [], "identities": []}, False),
    (None, True),
    ({"is_interview": True, "turns": [{"start": 1, "role": "interviewee"}]}, True),
    ({"is_interview": True, "turns": [{"start": 0, "role": "interviewee"}]}, False),
])
def test_monologues_and_inconclusive_analysis_keep_original_paragraph_input(tmp_path, payload, failed):
    path = tmp_path / "unlabelled.en.vtt"
    path.write_text(INTERVIEW, encoding="utf-8")
    converter = VttConverter()
    source = prepare_transcript(path, converter, lambda _: payload)

    assert source.segments == converter.merge_segments(converter.parse_segments(INTERVIEW))
    assert source.analysis_failed is failed


def test_role_and_nearby_transcript_carry_over_between_windows(tmp_path):
    path = tmp_path / "long.en.vtt"
    cues = [f"00:00:00.000 --> 00:00:01.000\nFragment number {index}.\n\n" for index in range(122)]
    path.write_text("WEBVTT\n\n" + "".join(cues), encoding="utf-8")
    requests = []

    def classify(window):
        requests.append(window)
        turns = [{"start": window["start"], "role": "interviewer" if not window["start"] else "interviewee"}]
        if not window["start"]:
            turns.append({"start": 1, "role": "interviewee"})
        return {"is_interview": True, "turns": turns, "identities": []}

    source = prepare_transcript(path, VttConverter(), classify)

    assert [request["start"] for request in requests] == [0, 120]
    assert requests[1]["previous_role"] == "interviewee"
    assert requests[1]["fragments"][0]["id"] == 108
    assert source.segments[-1].speaker == "Interviewee"
    assert source.segments[-1].text.endswith("Fragment number 121.")


def _event_transcript(tmp_path):
    path = tmp_path / "event.en.vtt"
    utterances = ["How is the trip?", "Thanks, Pat. It went well.", "Morgan here. What did you see?", "Is the team well?"]
    cues = [f"00:00:{index:02d}.000 --> 00:00:{index:02d}.900\n{text}\n\n" for index, text in enumerate(utterances)]
    path.write_text("WEBVTT\n\n" + "".join(cues), encoding="utf-8")
    return path


def test_metadata_names_a_guest_and_two_hosts_without_naming_the_uploader(tmp_path):
    metadata = VideoMetadata(
        video_id="sample00001", url="https://youtu.be/sample00001", title="Dana Lee (Full New Interview)",
        channel_name="Taylor Chen Archive",
        description="Interview hosted by Pat Lee and Morgan Cruz during the summit.",
    )
    payload = {
        "is_interview": True,
        "shared_roles": ["interviewer"],
        "turns": [
            {"start": 0, "role": "interviewer", "label": "Pat Lee"},
            {"start": 1, "role": "interviewee", "label": "Dana Lee"},
            {"start": 3, "role": "interviewer", "label": "Morgan Cruz"},
            {"start": 5, "role": "interviewer", "label": "Taylor Chen"},
        ],
        "identities": [
            {"role": "interviewee", "label": "Dana Lee", "evidence": "Dana Lee (Full New Interview)", "source": "title"},
            {"role": "interviewer", "label": "Pat Lee", "evidence": "hosted by Pat Lee and Morgan Cruz",
             "source": "description"},
            {"role": "interviewer", "label": "Morgan Cruz", "evidence": "hosted by Pat Lee and Morgan Cruz",
             "source": "description"},
            {"role": "interviewer", "label": "Taylor Chen", "evidence": "Taylor Chen Archive", "source": "channel"},
        ],
    }

    source = prepare_transcript(_event_transcript(tmp_path), VttConverter(), lambda _: payload, metadata=metadata)

    assert [segment.speaker for segment in source.segments] == ["Pat Lee", "Dana Lee", "Morgan Cruz", "Interviewer"]
    assert source.participants.interviewers == ("Pat Lee", "Morgan Cruz")
    assert source.participants.interviewees == ("Dana Lee",)


def test_shared_role_keeps_unidentified_turn_generic_even_if_one_host_is_known(tmp_path):
    metadata = VideoMetadata(video_id="sample00001", url="https://youtu.be/sample00001", title="Interview",
                             description="Hosted by Pat Lee and a guest moderator.")
    payload = {
        "is_interview": True,
        "shared_roles": ["interviewer"],
        "turns": [
            {"start": 0, "role": "interviewer", "label": "Pat Lee"},
            {"start": 1, "role": "interviewee", "label": None},
            {"start": 3, "role": "interviewer", "label": None},
        ],
        "identities": [
            {"role": "interviewer", "label": "Pat Lee", "evidence": "Hosted by Pat Lee and a guest moderator.",
             "source": "description"},
        ],
    }

    source = prepare_transcript(_event_transcript(tmp_path), VttConverter(), lambda _: payload, metadata=metadata)

    assert [segment.speaker for segment in source.segments] == ["Pat Lee", "Interviewee", "Interviewer"]
