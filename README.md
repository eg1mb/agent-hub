# agent-hub

`claude` (Claude Code), `codex` (OpenAI Codex), `agy` (Antigravity CLI) 세 에이전트가 로컬 허브(`<HUB_HOME>/data/`, 기본 `~/.agent-hub/data/`)와 Notion 데이터베이스를 통해 작업 이력·결정·핸드오프를 공유하는 표준 라이브러리 전용 Python 3.11+ CLI입니다.

## 주요 특징

- **제로 외부 의존성**: Python 3.11+ 표준 라이브러리만 사용합니다.
- **무손실 동기 저장 + 비동기 요약/전송**: Stop 훅은 로컬 턴 파일을 `0600` 권한으로 원자적 저장한 뒤 즉시 종료(일반 JSONL 50ms 미만 목표)하고, 단일 백그라운드 워커가 `agy -p` 요약과 Notion 업로드를 재시도·백오프와 함께 처리합니다.
- **경로 Allowlist (옵션 2)**: 프로젝트 `.notion-logger.json` 또는 `config.json`의 `default_db_allowlist`에 매칭된 경로만 기록하고, `/tmp` 등 비허용 경로는 즉시 `skip`합니다.
- **공유 창구(순수 읽기 전용)**: `hub recent`, `hub show`, `hub handoff`는 락·캐시 쓰기 없이 조회만 수행해 샌드박스 안에서 안전하게 실행할 수 있습니다.
- **안전한 훅 관리**: `hub setup`과 `hub remove`는 `agent-hub`가 추가한 항목만 관리하며, 기존 훅·설정을 덮어쓰지 않고 수정 직전 안전 사본(`backups/`)을 저장합니다.

## 빠른 시작

```bash
# 1. 개발/테스트 실행 (macOS arm64 검증 대상)
python3 -m unittest discover -s tests -v

# 2. 초기 설치 (대화형으로 기본 DB 및 작업 루트 allowlist 설정)
PYTHONPATH=src python3 -m agent_hub setup

# 3. 상태 및 경로 allowlist 확인
hub status
hub allowlist list

# 4. 현재 프로젝트의 최근 기록 / 핸드오프 조회
hub recent
hub handoff
hub recent --all
```

> `setup`은 macOS/Linux에서 `~/.local/bin`이 `$PATH`에 들어 있으면 `hub`·`agent-hub` 심볼릭 링크를 자동 생성합니다(없으면 셸 rc 파일을 건드리지 않고 `export PATH=...` 안내만 출력합니다). Windows에서는 `HKCU\Environment\Path`에 `<HUB_HOME>\bin`을 추가합니다. 이 동작을 건너뛰려면 `--no-path` 옵션을 사용하세요.

## 지원 플랫폼 상태

- **macOS (arm64)**: v1 검증 대상
- **Linux / Windows**: 이식성 규칙(표준 경로 API, `fcntl`/`msvcrt` 잠금 분기, 무-셸 훅 명령)에 맞춰 구현되었으나 실기 테스트 전 **[미검증]**

## 참고 (Inspired by)

초기 Claude Code Stop 훅으로 Notion 데이터베이스에 작업 이력을 자동 기록하는 구조는 [ImcommIT(CodingVillainKor)](https://github.com/CodingVillainKor)의 *Claude Code × Notion* 유튜브 영상 시리즈에서 영감을 받아, 멀티에이전트 로컬 허브 및 비동기 워커 구조로 확장·재구성했습니다.

- [Claude code X Notion](https://www.youtube.com/watch?v=B9xAVn0Rakc) — Automatically summarize claude code works on notion by hook
- [Claude code X Notion 2](https://www.youtube.com/watch?v=tCqVm_wakPo) — Notion database setting
- [Claude code X Notion 3](https://www.youtube.com/watch?v=B2cDUYqmP6I) — Automatically summarize claude code works on notion by stop hook
