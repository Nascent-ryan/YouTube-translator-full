from __future__ import annotations

import re
from dataclasses import dataclass
from html import unescape

from youtube_translator_desktop.models import SubtitleDocument

from .subtitle_downloader_v3 import DownloadResult


TIMESTAMP_PATTERN = re.compile(
    r"^(?P<start>\d{2}:\d{2}:\d{2}\.\d{3})\s+-->\s+(?P<end>\d{2}:\d{2}:\d{2}\.\d{3})"
)
TAG_PATTERN = re.compile(r"<[^>]+>")
VOICE_TAG_PATTERN = re.compile(r"<v(?:\.[^\s.>]+)*[ \t]+(?P<voice>[^>]+)>|</v>")
SPEAKER_LABEL_PATTERN = re.compile(r"(?:[^\W_]|[ .&'’()/\-])+")
NUMBER_PATTERN = re.compile(r"\d")
KEYWORD_PATTERN = re.compile(r"[가-힣A-Za-z0-9-]{3,}")
PARTICLE_SUFFIXES = (
    "에서는",
    "으로는",
    "에게는",
    "까지는",
    "부터는",
    "이라고",
    "처럼",
    "에서",
    "으로",
    "에게",
    "까지",
    "부터",
    "보다",
    "마저",
    "조차",
    "에는",
    "들은",
    "라는",
    "하고",
    "과의",
    "와의",
    "이다",
    "였다",
    "이며",
    "에서의",
    "들의",
    "이나",
    "만의",
    "만은",
    "만도",
    "에는",
    "으로",
    "에서",
    "에게",
    "처럼",
    "라도",
    "이라",
    "와는",
    "과는",
    "와의",
    "과의",
    "는",
    "은",
    "이",
    "가",
    "을",
    "를",
    "에",
    "의",
    "도",
    "만",
    "과",
    "와",
)

QUESTION_HINTS_KO = ("왜", "어떻게", "무엇", "얼마", "가능한가", "있나", "보시죠", "설명", "공유")
QUESTION_HINTS_EN = ("why", "how", "what", "can you", "do you", "are there", "could you", "would you")
INSIGHT_HINTS = (
    "cpu",
    "gpu",
    "bottleneck",
    "hyper scaler",
    "hyperscaler",
    "neo cloud",
    "agent",
    "reinforcement learning",
    "inference",
    "capacity",
    "cluster",
    "deploy",
)
STOPWORDS = {
    "그리고",
    "그래서",
    "하지만",
    "그런데",
    "이제",
    "정말",
    "그냥",
    "대한",
    "있음",
    "하는",
    "한다",
    "한다고",
    "이야기",
    "설명",
    "부분",
    "내용",
    "사용",
    "최근",
    "시장",
    "전체",
    "문제",
}
TITLE_LABELS = {
    "github": "GitHub 안정성",
    "githubs": "GitHub 안정성",
    "microsoft": "마이크로소프트 전략",
    "마이크로소프트": "마이크로소프트 전략",
    "깃허브": "GitHub 안정성",
    "cpu": "CPU 수요",
    "클러스터": "클러스터 운영",
    "gpu": "GPU 병목",
    "bottleneck": "병목 문제",
    "bottlenecks": "병목 문제",
    "neo": "네오클라우드",
    "neocloud": "네오클라우드",
    "cloud": "클라우드 인프라",
    "hyperscaler": "하이퍼스케일러",
    "hyperscalers": "하이퍼스케일러",
    "agent": "에이전트 워크로드",
    "agents": "에이전트 워크로드",
    "inference": "추론 인프라",
    "cluster": "클러스터 운영",
    "clusters": "클러스터 운영",
    "deployment": "배포 구조",
    "deploy": "배포 구조",
    "deploys": "배포 구조",
    "workload": "워크로드 변화",
    "workloads": "워크로드 변화",
    "datacenter": "데이터센터 구조",
    "server": "서버 운영",
    "servers": "서버 운영",
    "training": "학습 인프라",
    "rl": "강화학습 워크로드",
    "reinforcement": "강화학습 워크로드",
}
TITLE_PRIORITIES = {
    "GitHub 안정성": 100,
    "마이크로소프트 전략": 95,
    "CPU 수요": 90,
    "GPU 병목": 88,
    "병목 문제": 86,
    "네오클라우드": 84,
    "하이퍼스케일러": 82,
    "에이전트 워크로드": 80,
    "추론 인프라": 78,
    "배포 구조": 76,
    "클러스터 운영": 74,
    "워크로드 변화": 72,
    "데이터센터 구조": 70,
    "학습 인프라": 68,
    "서버 운영": 66,
    "클라우드 인프라": 64,
}


@dataclass(slots=True)
class VttSegment:
    start: str
    end: str
    text: str
    speaker: str | None = None


def normalize_speaker_label(label: str) -> str | None:
    label = " ".join(label.split())
    if 0 < len(label) <= 80 and SPEAKER_LABEL_PATTERN.fullmatch(label) and any(c.isalpha() for c in label):
        return label
    return None


@dataclass(slots=True)
class DialogueTurn:
    speaker: str
    text: str
    original_text: str | None = None


@dataclass(slots=True)
class TopicBlock:
    title: str
    turns: list[DialogueTurn]


@dataclass(slots=True)
class QuoteCandidate:
    topic_index: int
    turn_index: int
    score: int
    translated_text: str
    original_text: str


@dataclass(slots=True)
class VttConverter:
    merge_window_seconds: int = 16

    def convert(self, download_result: DownloadResult) -> SubtitleDocument:
        translated_segments = self.merge_segments(
            self.parse_segments(download_result.vtt_path.read_text(encoding="utf-8"))
        )
        original_segments = self._load_original_segments(download_result)
        turns = self._build_turns(translated_segments, original_segments)
        topic_blocks = self._group_topics(turns)
        plain_text = "\n".join(turn.text for turn in turns)
        markdown_text = self.render_markdown(download_result, topic_blocks, plain_text)

        return SubtitleDocument(
            metadata=download_result.metadata,
            vtt_path=download_result.vtt_path,
            markdown_text=markdown_text,
            plain_text=plain_text,
            segment_count=len(turns),
        )

    def parse_segments(self, raw_text: str) -> list[VttSegment]:
        segments: list[VttSegment] = []
        current_timestamp: tuple[str, str] | None = None
        current_lines: list[str] = []

        def flush_cue() -> None:
            if current_timestamp and current_lines:
                segments.extend(self._parse_cue(*current_timestamp, " ".join(current_lines)))
            current_lines.clear()

        for line in raw_text.lstrip("\ufeff").splitlines():
            stripped = line.strip()
            if not stripped or stripped == "WEBVTT":
                flush_cue()
                current_timestamp = None
                continue

            timestamp_match = TIMESTAMP_PATTERN.match(stripped)
            if timestamp_match:
                flush_cue()
                current_timestamp = (timestamp_match.group("start"), timestamp_match.group("end"))
                continue

            if current_timestamp and not stripped.isdigit():
                current_lines.append(stripped)

        flush_cue()
        return segments

    def _parse_cue(self, start: str, end: str, text: str) -> list[VttSegment]:
        segments: list[VttSegment] = []
        speaker = None
        offset = 0
        for tag in VOICE_TAG_PATTERN.finditer(text):
            spoken = self._clean_text(text[offset:tag.start()])
            if spoken:
                segments.append(VttSegment(start, end, spoken, speaker))
            voice = tag.group("voice")
            speaker = normalize_speaker_label(unescape(voice)) if voice else None
            offset = tag.end()
        spoken = self._clean_text(text[offset:])
        if spoken:
            segments.append(VttSegment(start, end, spoken, speaker))
        return segments

    def merge_segments(self, segments: list[VttSegment], *, deduplicate: bool = True) -> list[VttSegment]:
        if not segments:
            return []

        merged: list[VttSegment] = [segments[0]]
        for segment in segments[1:]:
            previous = merged[-1]
            if segment.speaker != previous.speaker:
                merged.append(segment)
                continue
            current_text = self._remove_overlap(previous.text, segment.text) if deduplicate else segment.text
            if not current_text:
                continue

            if self._to_seconds(segment.start) - self._to_seconds(previous.start) <= self.merge_window_seconds:
                merged[-1] = VttSegment(
                    start=previous.start,
                    end=segment.end,
                    text=f"{previous.text} {current_text}".strip(),
                    speaker=segment.speaker,
                )
            else:
                merged.append(VttSegment(segment.start, segment.end, current_text, segment.speaker))
        return merged

    def render_markdown(
        self,
        download_result: DownloadResult,
        topic_blocks: list[TopicBlock],
        plain_text: str,
    ) -> str:
        metadata = download_result.metadata
        title = metadata.title or f"YouTube Video ({metadata.video_id})"
        selected_quotes = self._select_quotes(topic_blocks)
        topic_sections = "\n\n".join(
            self._render_topic_block(block, index + 1)
            for index, block in enumerate(topic_blocks)
        )
        notable_quotes = self._render_notable_quotes(selected_quotes)

        return f"""# {title}

## 영상 정보
- 링크: {metadata.url}
- 영상 ID: {metadata.video_id}
- 채널명: {metadata.channel_name or "정보 없음"}
- 출력 기준: 한국어 번역 정리
- 사용 자막 파일: {download_result.vtt_path.name}
- 발화 수: {sum(len(block.turns) for block in topic_blocks)}

## 전체 정리
{topic_sections}

## 인상적인 원문
{notable_quotes}

## 전체 번역 텍스트
{plain_text}
"""

    def _render_topic_block(self, block: TopicBlock, index: int) -> str:
        lines = [f"### 주제 {index}. {block.title}"]
        current_speaker = None
        for turn in block.turns:
            if turn.speaker != current_speaker:
                lines.append(f"**{turn.speaker}**")
                current_speaker = turn.speaker
            lines.append(f"- {turn.text}")
        return "\n".join(lines)

    def _render_notable_quotes(self, candidates: list[QuoteCandidate]) -> str:
        if not candidates:
            return "- 별도 병기할 원문 없음"

        lines: list[str] = []
        for candidate in candidates:
            lines.append(f'- "{candidate.original_text}"')
            lines.append(f"  - 번역: {candidate.translated_text}")
        return "\n".join(lines)

    def _select_quotes(self, topic_blocks: list[TopicBlock]) -> list[QuoteCandidate]:
        candidates: list[QuoteCandidate] = []
        for topic_index, block in enumerate(topic_blocks):
            best_for_topic: QuoteCandidate | None = None
            for turn_index, turn in enumerate(block.turns):
                score = self._quote_score(turn.text, turn.original_text)
                if score <= 0 or turn.original_text is None:
                    continue
                candidate = QuoteCandidate(
                    topic_index=topic_index,
                    turn_index=turn_index,
                    score=score,
                    translated_text=turn.text,
                    original_text=turn.original_text,
                )
                if best_for_topic is None or candidate.score > best_for_topic.score:
                    best_for_topic = candidate
            if best_for_topic:
                candidates.append(best_for_topic)

        if not candidates:
            return []

        candidates.sort(key=lambda item: (item.score, -item.topic_index, -item.turn_index), reverse=True)
        top_candidate = candidates[0]
        return [top_candidate] if top_candidate.score >= 6 else []

    def _build_turns(
        self,
        translated_segments: list[VttSegment],
        original_segments: list[VttSegment],
    ) -> list[DialogueTurn]:
        turns: list[DialogueTurn] = []
        current_speaker = "게스트"

        for segment in translated_segments:
            original = self._find_matching_original(segment, original_segments)
            original_text = original.text if original else ""
            if self._is_question(segment.text, original_text):
                current_speaker = "진행자"
            elif turns and turns[-1].speaker == "진행자":
                current_speaker = "게스트"

            turns.append(
                DialogueTurn(
                    speaker=current_speaker,
                    text=segment.text,
                    original_text=original.text if original else None,
                )
            )
        return turns

    def _group_topics(self, turns: list[DialogueTurn]) -> list[TopicBlock]:
        if not turns:
            return []

        blocks: list[TopicBlock] = []
        current_turns: list[DialogueTurn] = [turns[0]]
        current_keywords = self._keywords(turns[0].text)

        for turn in turns[1:]:
            turn_keywords = self._keywords(turn.text)
            similarity = self._similarity(current_keywords, turn_keywords)
            speaker_changed = turn.speaker != current_turns[-1].speaker
            should_split = similarity < 0.18 and len(current_turns) >= 3 and speaker_changed

            if should_split:
                blocks.append(TopicBlock(title=self._make_topic_title(current_turns), turns=current_turns))
                current_turns = [turn]
                current_keywords = turn_keywords
            else:
                current_turns.append(turn)
                current_keywords |= turn_keywords

        blocks.append(TopicBlock(title=self._make_topic_title(current_turns), turns=current_turns))
        return blocks

    def _make_topic_title(self, turns: list[DialogueTurn]) -> str:
        labels: list[str] = []
        seen: set[str] = set()
        tokens = self._title_tokens(" ".join(turn.text for turn in turns))
        for token in tokens:
            label = self._keyword_to_title_label(token)
            if label and label not in seen:
                labels.append(label)
                seen.add(label)

        if labels:
            labels.sort(key=lambda item: (-TITLE_PRIORITIES.get(item, 0), item))
            if len(labels) == 1:
                return labels[0]
            return f"{labels[0]}{self._topic_joiner(labels[0])}{labels[1]}"

        keywords = self._keywords(" ".join(turn.text for turn in turns))
        ordered = sorted((self._display_keyword(word) for word in keywords), key=lambda item: (-len(item), item))
        if not ordered:
            return "주요 논의"
        return ordered[0]

    def _title_tokens(self, text: str) -> list[str]:
        tokens: list[str] = []
        for raw_word in KEYWORD_PATTERN.findall(text.lower()):
            cleaned = self._strip_particle(raw_word)
            if len(cleaned) < 3 or cleaned in STOPWORDS:
                continue
            tokens.append(cleaned)
        return tokens

    def _keyword_to_title_label(self, token: str) -> str | None:
        if token in TITLE_LABELS:
            return TITLE_LABELS[token]
        if token.endswith("github"):
            return "GitHub 안정성"
        if token.endswith("microsoft"):
            return "마이크로소프트 전략"
        if token.startswith("cpu"):
            return "CPU 수요"
        if token.startswith("gpu"):
            return "GPU 병목"
        if token.startswith("agent"):
            return "에이전트 워크로드"
        if token.startswith("cluster"):
            return "클러스터 운영"
        return None

    def _display_keyword(self, keyword: str) -> str:
        if keyword.isascii():
            return keyword.upper() if len(keyword) <= 4 else keyword.capitalize()
        return keyword

    def _topic_joiner(self, text: str) -> str:
        last_char = text[-1]
        if not ("가" <= last_char <= "힣"):
            return "와 "
        has_batchim = (ord(last_char) - ord("가")) % 28 != 0
        return "과 " if has_batchim else "와 "

    def _strip_particle(self, word: str) -> str:
        for suffix in PARTICLE_SUFFIXES:
            if word.endswith(suffix) and len(word) - len(suffix) >= 2:
                return word[: -len(suffix)]
        return word

    def _keywords(self, text: str) -> set[str]:
        words = {self._strip_particle(match.group(0).lower()) for match in KEYWORD_PATTERN.finditer(text)}
        return {word for word in words if len(word) >= 3 and word not in STOPWORDS}

    def _similarity(self, left: set[str], right: set[str]) -> float:
        if not left or not right:
            return 0.0
        intersection = len(left & right)
        union = len(left | right)
        return intersection / union if union else 0.0

    def _load_original_segments(self, download_result: DownloadResult) -> list[VttSegment]:
        for path in download_result.related_vtt_paths:
            if path == download_result.vtt_path:
                continue
            if ".en." in path.name or ".en-" in path.name or path.name.endswith(".en.vtt"):
                return self.merge_segments(self.parse_segments(path.read_text(encoding="utf-8")))
        return []

    def _find_matching_original(
        self,
        translated_segment: VttSegment,
        original_segments: list[VttSegment],
    ) -> VttSegment | None:
        target = self._to_seconds(translated_segment.start)
        for original in original_segments:
            if abs(self._to_seconds(original.start) - target) <= 8:
                return original
        return None

    def _is_question(self, translated_text: str, original_text: str) -> bool:
        lower_ko = translated_text.lower()
        lower_en = original_text.lower()
        if "?" in translated_text or "?" in original_text:
            return True
        if any(token in lower_ko for token in QUESTION_HINTS_KO):
            return True
        return any(token in lower_en for token in QUESTION_HINTS_EN)

    def _quote_score(self, translated_text: str, original_text: str | None) -> int:
        if not original_text:
            return 0

        lower_original = original_text.lower()
        score = 0

        if NUMBER_PATTERN.search(original_text):
            score += 3
        if any(token in lower_original for token in INSIGHT_HINTS):
            score += 3
        if len(original_text) >= 140 and len(translated_text) >= 90:
            score += 2
        if any(token in lower_original for token in ("must", "need", "only", "never", "always")):
            score += 1

        return score

    def _clean_text(self, text: str) -> str:
        text = TAG_PATTERN.sub("", text)
        text = unescape(text)
        text = re.sub(r"\s+", " ", text).strip()
        text = self._dedupe_within_line(text)
        return self._collapse_repeated_phrases(text)

    def _dedupe_within_line(self, text: str) -> str:
        words = text.split()
        result: list[str] = []
        for word in words:
            if result and self._normalize_word(result[-1]) == self._normalize_word(word):
                continue
            result.append(word)
            max_span = min(10, len(result) // 2)
            for span in range(max_span, 2, -1):
                left = [self._normalize_word(item) for item in result[-2 * span : -span]]
                right = [self._normalize_word(item) for item in result[-span:]]
                if left == right:
                    result = result[:-span]
                    break
        return " ".join(result)

    def _collapse_repeated_phrases(self, text: str) -> str:
        previous = None
        current = text
        while current != previous:
            previous = current
            current = re.sub(r"\b([가-힣A-Za-z]+)\s+\1\b", r"\1", current)
            current = re.sub(
                r"(?P<phrase>[가-힣A-Za-z0-9\s]{8,80}?)\s+(?P=phrase)",
                r"\g<phrase>",
                current,
            )
        return current.strip()

    def _remove_overlap(self, previous_text: str, current_text: str) -> str:
        if current_text in previous_text:
            return ""
        previous_words = previous_text.split()
        current_words = current_text.split()
        max_overlap = min(len(previous_words), len(current_words), 16)
        for overlap in range(max_overlap, 2, -1):
            left = [self._normalize_word(item) for item in previous_words[-overlap:]]
            right = [self._normalize_word(item) for item in current_words[:overlap]]
            if left == right:
                current_words = current_words[overlap:]
                break
        return " ".join(current_words).strip()

    def _normalize_word(self, word: str) -> str:
        return re.sub(r"[\W_]+", "", word).lower()

    def _to_seconds(self, timestamp: str) -> float:
        hours, minutes, rest = timestamp.split(":")
        seconds, milliseconds = rest.split(".")
        return int(hours) * 3600 + int(minutes) * 60 + int(seconds) + int(milliseconds) / 1000
