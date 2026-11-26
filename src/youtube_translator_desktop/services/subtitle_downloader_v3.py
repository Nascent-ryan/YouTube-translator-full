from __future__ import annotations

import json
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from urllib.error import URLError
from urllib.parse import quote_plus, urlparse
from urllib.request import urlopen

from youtube_translator_desktop.models import MAX_VIDEO_DESCRIPTION_CHARS, VideoMetadata

from .errors import TranscriptError
from .url_utils import extract_video_id


@dataclass(slots=True)
class DownloadResult:
    metadata: VideoMetadata
    vtt_path: Path
    related_vtt_paths: list[Path]


@dataclass(slots=True)
class BrowserSubtitleSource:
    metadata: VideoMetadata
    subtitle_url: str
    subtitle_format: str


@dataclass(slots=True)
class SubtitleDownloader:
    subtitle_languages: tuple[str, ...] = ("ko", "en", "en-US", "en-GB", ".*-orig")
    cookies_path: Path | None = None
    proxy_url: str | None = None

    def prepare_browser_download(self, url: str) -> BrowserSubtitleSource:
        """Resolve one source-language VTT without downloading it on the server."""
        video_id = extract_video_id(url)
        canonical_url = self._canonical_video_url(video_id)
        yt_dlp = self._resolve_yt_dlp()
        payload, diagnostic = self._fetch_info_payload(yt_dlp, canonical_url)
        if payload is None:
            raise TranscriptError(self._build_missing_vtt_error(diagnostic))

        metadata = self._metadata_from_payload(payload, canonical_url, video_id)
        track = self._select_browser_vtt(payload, metadata.language_code)
        if track is None:
            raise TranscriptError(
                "YouTube 응답에서 브라우저로 받을 수 있는 VTT 자막 주소를 찾지 못했습니다. "
                "영상의 자막 설정 또는 서버 접근 제한을 확인해 주세요."
            )

        subtitle_url = str(track.get("url") or "").strip()
        if not self._is_youtube_subtitle_url(subtitle_url):
            raise TranscriptError("YouTube가 안전하게 전달할 수 있는 자막 주소를 제공하지 않았습니다.")

        return BrowserSubtitleSource(
            metadata=metadata,
            subtitle_url=subtitle_url,
            subtitle_format="vtt",
        )

    def download(self, url: str, output_dir: Path) -> DownloadResult:
        video_id = extract_video_id(url)
        canonical_url = self._canonical_video_url(video_id)
        yt_dlp = self._resolve_yt_dlp()
        work_dir = output_dir / "downloads"
        work_dir.mkdir(parents=True, exist_ok=True)

        metadata = self._fetch_metadata(yt_dlp, canonical_url, video_id)
        has_cookies = bool(self.cookies_path and self.cookies_path.exists())
        attempts = (True, False) if has_cookies else (False,)
        diagnostics: list[str] = []

        for use_cookies in attempts:
            completed = subprocess.run(
                self._subtitle_command(
                    yt_dlp=yt_dlp,
                    canonical_url=canonical_url,
                    work_dir=work_dir,
                    use_cookies=use_cookies,
                    subtitle_language=metadata.language_code,
                ),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=self._clean_subprocess_env(),
            )
            related_paths = sorted(work_dir.glob(f"{video_id}*.vtt"))
            selected_path = self._find_vtt_path(related_paths)
            if selected_path is not None:
                return DownloadResult(
                    metadata=metadata,
                    vtt_path=selected_path,
                    related_vtt_paths=related_paths,
                )

            mode = "cookies" if use_cookies else "no-cookies"
            diagnostic = completed.stderr.strip() or completed.stdout.strip()
            diagnostics.append(f"[{mode}] {diagnostic}".strip())
            if self._is_rate_limited(diagnostic):
                break

        raise TranscriptError(self._build_missing_vtt_error("\n\n".join(diagnostics)))

    def _subtitle_command(
        self,
        yt_dlp: list[str],
        canonical_url: str,
        work_dir: Path,
        use_cookies: bool,
        subtitle_language: str | None,
    ) -> list[str]:
        command = [
            *yt_dlp,
            *self._js_runtime_args(),
            *self._pot_provider_args(),
            *self._proxy_args(),
            "--ignore-no-formats-error",
            "--no-part",
            "--skip-download",
            "--write-auto-subs",
            "--write-subs",
            "--sub-langs",
            subtitle_language or ".*-orig",
            "--sub-format",
            "vtt",
            "--sleep-subtitles",
            "1",
            "--output",
            str(work_dir / "%(id)s.%(ext)s"),
        ]
        if use_cookies and self.cookies_path:
            command.extend(["--cookies", str(self.cookies_path)])
        command.append(canonical_url)
        return command

    def _canonical_video_url(self, video_id: str) -> str:
        return f"https://www.youtube.com/watch?v={video_id}"

    def _resolve_yt_dlp(self) -> list[str]:
        executable = shutil.which("yt-dlp")
        if executable:
            return [executable]

        embedded_exe = Path(".venv") / "Scripts" / "yt-dlp.exe"
        if embedded_exe.exists():
            return [str(embedded_exe)]

        embedded_python = Path(".venv") / "Scripts" / "python.exe"
        if embedded_python.exists() and self._python_has_yt_dlp(embedded_python):
            return [str(embedded_python), "-m", "yt_dlp"]

        raise TranscriptError(
            "yt-dlp가 설치되어 있지 않습니다. `.venv\\Scripts\\python.exe -m pip install yt-dlp` 후 다시 시도해 주세요."
        )

    def _python_has_yt_dlp(self, python_executable: Path) -> bool:
        completed = subprocess.run(
            [
                str(python_executable),
                "-c",
                "import importlib.util; raise SystemExit(0 if importlib.util.find_spec('yt_dlp') else 1)",
            ],
            capture_output=True,
            text=True,
            env=self._clean_subprocess_env(),
        )
        return completed.returncode == 0

    def _fetch_metadata(self, yt_dlp: list[str], url: str, video_id: str) -> VideoMetadata:
        payload, _ = self._fetch_info_payload(yt_dlp, url)
        if payload is None:
            return self._fetch_oembed_metadata(url, video_id)

        return self._metadata_from_payload(payload, url, video_id)

    def _metadata_from_payload(self, payload: dict, url: str, video_id: str) -> VideoMetadata:
        description = payload.get("description")
        return VideoMetadata(
            video_id=video_id,
            url=url,
            title=payload.get("title") or f"YouTube Video ({video_id})",
            channel_name=payload.get("channel") or payload.get("uploader"),
            language_code=self._infer_language(payload),
            description=description.strip()[:MAX_VIDEO_DESCRIPTION_CHARS] if isinstance(description, str) else None,
        )

    def _fetch_info_payload(self, yt_dlp: list[str], url: str) -> tuple[dict | None, str]:
        has_cookies = bool(self.cookies_path and self.cookies_path.exists())
        attempts = (True, False) if has_cookies else (False,)
        diagnostics: list[str] = []

        for use_cookies in attempts:
            command = [
                *yt_dlp,
                *self._js_runtime_args(),
                *self._pot_provider_args(),
                *self._proxy_args(),
                "--ignore-no-formats-error",
                "--dump-single-json",
                "--skip-download",
            ]
            if use_cookies and self.cookies_path:
                command.extend(["--cookies", str(self.cookies_path)])
            command.append(url)

            completed = subprocess.run(
                command,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=self._clean_subprocess_env(),
            )
            if completed.returncode == 0:
                try:
                    payload = json.loads(completed.stdout)
                except json.JSONDecodeError:
                    payload = None
                if isinstance(payload, dict):
                    return payload, ""

            mode = "cookies" if use_cookies else "no-cookies"
            diagnostic = completed.stderr.strip() or completed.stdout.strip()
            diagnostics.append(f"[{mode}] {diagnostic}".strip())
            if self._is_rate_limited(diagnostic):
                break

        return None, "\n\n".join(diagnostics)

    def _fetch_oembed_metadata(self, url: str, video_id: str) -> VideoMetadata:
        oembed_url = f"https://www.youtube.com/oembed?url={quote_plus(url)}&format=json"
        try:
            with urlopen(oembed_url, timeout=5) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except (OSError, URLError, ValueError):
            return VideoMetadata(video_id=video_id, url=url, title=f"YouTube Video ({video_id})")

        return VideoMetadata(
            video_id=video_id,
            url=url,
            title=payload.get("title") or f"YouTube Video ({video_id})",
            channel_name=payload.get("author_name"),
            language_code=None,
        )

    def _find_vtt_path(self, paths: list[Path]) -> Path | None:
        if not paths:
            return None

        markers = (".ko.", ".ko-", ".ko.vtt", ".en.", ".en-", ".en.vtt")
        for marker in markers:
            for path in paths:
                if marker in path.name:
                    return path
        return paths[0]

    def _build_download_error(self, stderr: str) -> str:
        lowered = stderr.lower()
        if "unable to connect to proxy" in lowered:
            return "시스템 프록시 설정 때문에 YouTube 연결에 실패했습니다."
        if "unable to rename file" in lowered:
            return "OneDrive 또는 Windows가 다운로드 파일 이름 변경을 막고 있습니다."
        if "http error 429" in lowered or "too many requests" in lowered:
            return (
                "YouTube가 현재 서버의 자막 요청을 일시적으로 제한했습니다(HTTP 429). "
                "Render 공유 IP 제한이므로 잠시 후 다시 시도하거나 서버에 YTDLP_PROXY_URL을 설정해 주세요."
            )
        if "po token" in lowered:
            return (
                "YouTube가 서버 자막 요청에 추가 검증(PO Token)을 요구했습니다. "
                "영상에 자막은 있지만 현재 Render 서버에서는 자막 주소를 사용할 수 없습니다."
            )
        if "no subtitles for the requested languages" in lowered:
            return (
                "YouTube 응답에서 요청한 언어의 자막 주소를 받지 못했습니다. "
                "실제 자막 부재가 아니라 서버 접근 제한 또는 원문 언어 코드 변경일 수 있습니다."
            )
        if "subtitles" in lowered and "not available" in lowered:
            return (
                "YouTube가 이번 요청에 자막 주소를 제공하지 않았습니다. "
                "영상의 자막 부재보다 서버 접근 제한일 가능성이 큽니다."
            )
        if "video unavailable" in lowered:
            return "이 영상을 사용할 수 없습니다. 비공개 또는 지역 제한 영상일 수 있습니다."
        if "requested format is not available" in lowered:
            if not self.cookies_path or not self.cookies_path.exists():
                return (
                    "YouTube 자막 요청이 제한됐고, 서버에서 쿠키 파일을 읽지 못하고 있습니다. "
                    "Render Secret File과 YTDLP_COOKIES_PATH 설정을 확인해 주세요."
                )
            return "자막은 받을 수 있지만 YouTube 응답 형식이 불안정합니다. 다시 시도해 주세요."
        if "sign in" in lowered:
            if self.cookies_path and self.cookies_path.exists():
                return "쿠키를 사용했지만 로그인 세션이 만료되었거나 이 영상 접근 권한이 부족합니다."
            return "로그인이 필요한 영상입니다. cookies.txt를 연결해 주세요."
        return f"yt-dlp로 자막을 다운로드하지 못했습니다: {stderr.strip()}"

    def _build_missing_vtt_error(self, diagnostic: str) -> str:
        """Keep yt-dlp's useful diagnosis when it exits without subtitle files."""
        if diagnostic:
            return self._build_download_error(diagnostic)
        return "다운로드된 VTT 자막 파일을 찾지 못했습니다. 자막 언어 또는 YouTube 접근 제한을 확인해 주세요."

    def _infer_language(self, payload: dict) -> str | None:
        subtitles = payload.get("subtitles") or {}
        automatic = payload.get("automatic_captions") or {}
        subtitle_languages = list(subtitles.keys())
        automatic_languages = list(automatic.keys())
        declared_language = str(payload.get("language") or "").strip()

        # Prefer creator-provided captions matching the video's source language.
        if declared_language:
            for language in subtitle_languages:
                if language == declared_language or language.startswith(f"{declared_language}-"):
                    return language

        if subtitle_languages:
            return subtitle_languages[0]

        for language in automatic_languages:
            if language.endswith("-orig"):
                return language

        if declared_language:
            for language in automatic_languages:
                if language == declared_language or language.startswith(f"{declared_language}-"):
                    return language

        return automatic_languages[0] if automatic_languages else None

    def _select_browser_vtt(self, payload: dict, language_code: str | None) -> dict | None:
        subtitles = payload.get("subtitles") or {}
        automatic = payload.get("automatic_captions") or {}
        catalogs = (subtitles, automatic)

        if language_code:
            for catalog in catalogs:
                selected = self._find_vtt_track(catalog.get(language_code) or [])
                if selected:
                    return selected

        for catalog in catalogs:
            for tracks in catalog.values():
                selected = self._find_vtt_track(tracks or [])
                if selected:
                    return selected
        return None

    def _find_vtt_track(self, tracks: list[dict]) -> dict | None:
        return next((track for track in tracks if track.get("ext") == "vtt" and track.get("url")), None)

    def _is_youtube_subtitle_url(self, url: str) -> bool:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        return parsed.scheme == "https" and (
            host == "youtube.com"
            or host.endswith(".youtube.com")
            or host == "googlevideo.com"
            or host.endswith(".googlevideo.com")
        )

    def _js_runtime_args(self) -> list[str]:
        deno = shutil.which("deno")
        if deno:
            return ["--js-runtimes", f"deno:{deno}"]

        node = shutil.which("node")
        if not node:
            return []
        try:
            completed = subprocess.run(
                [node, "--version"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=self._clean_subprocess_env(),
            )
            major = int(completed.stdout.strip().lstrip("v").split(".", 1)[0])
        except (OSError, ValueError):
            return []
        return ["--js-runtimes", f"node:{node}"] if major >= 22 else []

    def _pot_provider_args(self) -> list[str]:
        base_url = os.getenv("YTDLP_POT_PROVIDER_URL", "").strip().rstrip("/")
        if not base_url:
            return []
        return [
            "--extractor-args",
            f"youtubepot-bgutilhttp:base_url={base_url}",
        ]

    def _proxy_args(self) -> list[str]:
        proxy_url = (self.proxy_url or "").strip()
        return ["--proxy", proxy_url] if proxy_url else []

    def _is_rate_limited(self, diagnostic: str) -> bool:
        lowered = diagnostic.lower()
        return "http error 429" in lowered or "too many requests" in lowered

    def _clean_subprocess_env(self) -> dict[str, str]:
        env = os.environ.copy()
        for key in (
            "HTTP_PROXY",
            "HTTPS_PROXY",
            "ALL_PROXY",
            "http_proxy",
            "https_proxy",
            "all_proxy",
        ):
            env.pop(key, None)
        env["NO_PROXY"] = "*"
        env["no_proxy"] = "*"
        return env
