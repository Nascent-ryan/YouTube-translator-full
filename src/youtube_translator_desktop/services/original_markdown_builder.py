from __future__ import annotations

from dataclasses import dataclass

from .dialogue import SourceTranscript, dialogue_paragraphs, participant_metadata
from .subtitle_downloader_v3 import DownloadResult
from .vtt_converter_v11 import VttConverter


@dataclass(slots=True)
class OriginalMarkdownBuilder:
    def build(
        self, download_result: DownloadResult, converter: VttConverter, source: SourceTranscript | None = None,
        *, allow_other_languages: bool = False,
    ) -> str | None:
        english_vtt = self._find_english_vtt(download_result)
        original_vtt = english_vtt or (download_result.vtt_path if allow_other_languages else None)
        if original_vtt is None:
            return None

        aligned = source if source and source.path == original_vtt else None
        segments = aligned.segments if aligned else converter.merge_segments(
            converter.parse_segments(original_vtt.read_text(encoding="utf-8"))
        )
        if not segments:
            return None

        if any(segment.speaker for segment in segments):
            paragraphs = dialogue_paragraphs(
                [(segment.speaker, segment.text) for segment in segments], self._group_paragraphs
            )
        else:
            paragraphs = self._group_paragraphs([segment.text for segment in segments])
        metadata = download_result.metadata
        title = metadata.title or f"YouTube Video ({metadata.video_id})"
        participants = participant_metadata(aligned.participants, "Interviewer(s)", "Interviewee(s)") if aligned else ""

        original_title = "English Original" if english_vtt else "Original Captions"
        transcript_heading = "English Transcript" if english_vtt else "Original Transcript"
        body = "\n\n".join(paragraphs)
        return f"""# {title} ({original_title})

## Video Info
- Link: {metadata.url}
- Video ID: {metadata.video_id}
- Channel: {metadata.channel_name or "Unknown"}{participants}
- Subtitle File: {original_vtt.name}

## {transcript_heading}
{body}
"""

    def _find_english_vtt(self, download_result: DownloadResult):
        for path in download_result.related_vtt_paths:
            name = path.name.lower()
            if ".en." in name or ".en-" in name or name.endswith(".en.vtt"):
                return path
        return None

    def _group_paragraphs(self, texts: list[str]) -> list[str]:
        paragraphs: list[str] = []
        current: list[str] = []
        for text in texts:
            current.append(text)
            if len(current) >= 3:
                paragraphs.append(" ".join(current).strip())
                current = []
        if current:
            paragraphs.append(" ".join(current).strip())
        return paragraphs
