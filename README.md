# agent-hub

`claude` (Claude Code), `codex` (OpenAI Codex), `agy` (Antigravity CLI) 세 에이전트가 로컬 허브(`<HUB_HOME>/data/`, 기본 `~/.agent-hub/data/`)와 Notion 데이터베이스를 통해 작업 이력・결정・핸드오프를 공유하는 Python 3.11+ 표준 라이브러리 전용 CLI입니다.

> 상세 설정, Notion 데이터베이스 구성, 전체 명령어 레퍼런스는 **[`GUIDE.md`](./GUIDE.md)** 를 참고하세요.

## 주요 특징

- **멀티 에이전트・다중 프로필 통합**: `~/.claude`, `~/.codex`, `~/.gemini/config` 자동 탐색 및 `~/.claude*`, `~/.codex*` 다중 프로필 훅 통합 관리 (`hub profile`)
- **로컬 저장 및 비동기 처리**: Stop 훅이 요약・Notion 응답을 기다리지 않고 `<HUB_HOME>/data/turns/`에 `0600` 권한으로 저장한 뒤 즉시 종료(일반 JSONL 50ms 미만 목표)하고, 분리된 자식 프로세스(`hub worker`)가 설정된 에이전트(`agy`・`claude`・`codex`)로 요약과 Notion 업로드를 처리
- **경로별 선택 기록 & DB 분리**: 레포의 `.notion-logger.json` 또는 전역 `default_db_allowlist`에 등록된 경로만 기록하며, 설정에 따라 Notion Data Source(`2026-12-01` API)를 자동 분기하고 무관한 경로(`/tmp` 등)는 자동 스킵
- **에이전트 간 핸드오프 공유**: 읽기 전용・무잠금 조회 CLI(`hub handoff`, `hub recent`, `hub show`)와 공유 스킬([`skills/agent-hub/SKILL.md`](./skills/agent-hub/SKILL.md))로 다른 에이전트가 이전 작업 맥락과 결정을 안전하게 이어 읽음
- **안전한 훅 관리 및 복구**: `hub setup`・`hub remove`는 `agent-hub` 항목만 선택 관리하며 수정 전 `backups/`에 자동 백업. 실패・누락 턴은 `hub sync`로 시간순 제자리에 재동기화

## 빠른 시작

```bash
# 1. 단위 테스트 실행
PYTHONPATH=src python3 -m unittest discover -s tests -v

# 2. 초기 설치 (대화형으로 기본 Data Source ID 및 작업 루트 allowlist 설정)
PYTHONPATH=src python3 -m agent_hub setup

# 3. 상태・허용 경로・프로필 확인
hub status
hub allowlist list
hub profile list

# 4. 현재 프로젝트의 최근 기록 / 핸드오프 조회
hub handoff
hub recent
hub recent --all

# 5. 실패・누락 턴 재동기화
hub sync
```

> `setup`은 macOS/Linux에서 `~/.local/bin`이 `$PATH`에 들어 있으면 `hub`・`agent-hub` 심볼릭 링크를 자동 생성합니다(없으면 셸 rc 파일을 건드리지 않고 `export PATH=...` 안내만 출력합니다). Windows에서는 `HKCU\Environment\Path`에 `<HUB_HOME>\bin`을 추가합니다. 이 동작을 건너뛰려면 `--no-path` 옵션을 사용하세요.

## 문서 및 예시

- [사용 가이드 (`GUIDE.md`)](./GUIDE.md) — Notion DB 스키마, Data Source ID 확인, 전역・레포별 설정, 전체 CLI 명령어 레퍼런스
- [공유 에이전트 스킬 (`skills/agent-hub/SKILL.md`)](./skills/agent-hub/SKILL.md) — 에이전트용 읽기 전용 조회 가이드 및 프롬프트 인젝션 방어 규칙
- [전역 설정 예시 (`examples/config.example.json`)](./examples/config.example.json) / [레포 설정 예시 (`examples/notion-logger.example.json`)](./examples/notion-logger.example.json)

## 지원 플랫폼 상태

- **macOS (arm64)**: 검증 완료
- **Linux / Windows**: 이식성 규칙(표준 경로 API, `fcntl`/`msvcrt` 잠금 분기, 무-셸 훅 명령)에 맞춰 구현되었으나 실기 테스트 전 **[미검증]**

## 참고 (Inspired by)

초기 Claude Code Stop 훅으로 Notion 데이터베이스에 작업 이력을 자동 기록하는 구조는 [ImcommIT(CodingVillainKor)](https://github.com/CodingVillainKor)의 *Claude Code × Notion* 유튜브 영상 시리즈에서 영감을 받아, 멀티 에이전트 로컬 허브 및 비동기 처리 구조로 확장・재구성했습니다.

- [Claude code X Notion](https://www.youtube.com/watch?v=B9xAVn0Rakc) — Automatically summarize claude code works on notion by hook
- [Claude code X Notion 2](https://www.youtube.com/watch?v=tCqVm_wakPo) — Notion database setting
- [Claude code X Notion 3](https://www.youtube.com/watch?v=B2cDUYqmP6I) — Automatically summarize claude code works on notion by stop hook
