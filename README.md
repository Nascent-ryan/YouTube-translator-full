# YouTube 번역 정리 데스크톱 앱

YouTube 링크를 입력하면 자막을 가져와 한국어 중심의 정리를 생성하고 Markdown으로 저장하는 PySide6 데스크톱 앱입니다.

## 기능

- YouTube URL 1차 검증
- YouTube 자막 우선 수집
- OpenAI API 기반 한국어 정리 생성
- 긴 자막 chunk 분할 처리
- 앱 화면 미리보기 + Markdown 파일 저장
- `.env` 기반 API 키 / 기본 저장 경로 설정

## 설치

```bash
python -m venv .venv
.venv\Scripts\activate
pip install -e .[dev]
copy .env.example .env
```

`.env`에 `OPENAI_API_KEY`를 채워 주세요.

Render 등 공유 서버에서 YouTube가 `HTTP 429`를 반환한다면, 신뢰할 수 있는 프록시 주소를
`YTDLP_PROXY_URL` 환경변수에 설정할 수 있습니다. 예: `http://user:password@host:port`.

## 실행

```bash
python -m youtube_translator_desktop
```

## 테스트

```bash
pytest
```

## 프로젝트 구조

```text
src/youtube_translator_desktop/
  app.py
  config.py
  models.py
  services/
  ui/
```

## 현재 범위

- v1은 자막 우선만 지원합니다.
- 자막이 없거나 너무 짧으면 앱이 실패 사유를 표시합니다.
- STT fallback은 후속 버전에서 확장할 수 있도록 인터페이스만 분리해 두었습니다.

## 웹에서 긴 영상과 영어 원문 받기

- **원문 Markdown만 받기**는 YouTube 자막을 그대로 정리한 파일을 제공하며 OpenAI를 호출하지 않습니다. 영어 트랙이 없으면 실제 제공된 자막 언어를 표시합니다. 이 경로는 화자 추정을 하지 않습니다.
- **정리 시작**은 먼저 원문 다운로드를 제공하고 그다음 한국어 정리를 시도합니다. 번역이 끝나지 않아도 탭이 열려 있는 동안 원문 파일을 받을 수 있습니다.
- 영상 정보 및 자막 요청은 각 30초, 웹 OpenAI 작업은 5분의 처리 예산을 둡니다. 긴 영상의 한국어 번역은 여전히 이 예산을 넘길 수 있습니다.
- Render 무료 웹 서비스의 첫 접속 대기는 번역과 별개입니다. 서버 재시작 전에 보관할 Markdown을 내려받으세요.
