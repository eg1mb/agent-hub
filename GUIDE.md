# agent-hub 사용 가이드

`agent-hub`의 Notion 데이터베이스 구성, 초기 설치, 전역・레포별 환경 설정, CLI 명령어 레퍼런스를 정리한 문서입니다.

## 목차

1. [사전 준비](#1-사전-준비)
2. [Notion 데이터베이스 설정](#2-notion-데이터베이스-설정)
3. [설치 및 초기 구성](#3-설치-및-초기-구성)
4. [환경 설정](#4-환경-설정)
5. [명령어 레퍼런스](#5-명령어-레퍼런스)
6. [로컬 저장 구조 및 동작 흐름](#6-로컬-저장-구조-및-동작-흐름)

---

## 1. 사전 준비

- **Python 3.11+** (외부 패키지 설치 불필요 — 표준 라이브러리만 사용)
- 기록 대상 에이전트 CLI 설치 (사용할 에이전트만 설치되어 있으면 됩니다)
  - Claude Code (`claude`)
  - OpenAI Codex (`codex`)
  - Antigravity CLI (`agy`)
- **Notion Integration 토큰 발급 및 저장**
  1. [Notion Integrations](https://www.notion.so/profile/integrations)에서 내부 Integration을 생성하고 시크릿 토큰을 복사합니다.
  2. 토큰을 로컬 파일(기본 경로: `~/keyfiles/notion_token.txt`)에 저장하고 권한을 제한합니다.
     ```bash
     mkdir -p ~/keyfiles
     printf '%s\n' '<YOUR_NOTION_TOKEN>' > ~/keyfiles/notion_token.txt
     chmod 600 ~/keyfiles/notion_token.txt
     ```
  3. 작업 기록용 Notion 데이터베이스가 위치한 상위 페이지 우측 상단 `...` → `연결(Connections)`에서 생성한 Integration을 추가합니다.

---

## 2. Notion 데이터베이스 설정

작업 기록용 데이터베이스(인라인 또는 전체 페이지 DB)를 생성하고, 아래와 같이 속성을 구성합니다. 개인・업무 등 용도별로 DB를 여러 개 두고 레포 설정으로 분기할 수 있습니다.

### 속성 스키마

| 속성 이름 | Notion 타입 | 필수 여부 | 상세 설정 | 비고 |
| :--- | :--- | :---: | :--- | :--- |
| `작업` | `title` (제목) | 필수 | 기본 제목 속성 | 세션 요약 제목(15자 내외 한국어). 부모・자식 행 모두 동일 제목 사용 |
| `프로젝트` | `select` (선택) | 필수 | — | `.notion-logger.json`의 `project_name` 또는 프로젝트 루트 폴더명(신규 프로젝트 자동 생성) |
| `날짜` | `date` (날짜) | 필수 | `YYYY-MM-DD` | 일자별 자식 행에만 기록 |
| `세션 ID` | `rich_text` (텍스트) | 필수 | — | 에이전트 세션 ID 저장 |
| `상위 항목` (또는 `Parent item`) | `relation` (자기 참조 `dual_property`) | 필수 | DB 메뉴에서 **하위 항목(Sub-items)** 활성화 | 부모 행(세션)과 자식 행(일자별 기록) 연결 |
| `에이전트` | `select` (선택) 또는 `rich_text` | 선택 | — | `config.json`의 `notion.write_agent_property: true`일 때만 기록 |

### 페이지 계층 구조

- **부모 행 (세션)**: 세션당 1개 생성 (`날짜` 비움, 세션 대표 제목 유지)
- **자식 행 (일자별)**: 같은 세션이라도 날짜가 바뀌면 일자별 자식 행을 자동 생성하고 `상위 항목`으로 부모 행과 연결
- **본문 블록**: 각 턴이 `[HH:MM] 요약` 불릿과 하위 토글 3종(`📌 결정사항`, `🤝 핸드오프`, `🔧 파일・명령 N건`)으로 기록됨

### Data Source ID 확인 방법

`agent-hub`는 Notion API `2026-12-01` 기준으로 **Data Source ID**를 사용합니다. (구형 `database_id`는 거부됩니다.)

1. 대상 Notion 데이터베이스 우측 상단 `...` → **설정** → **데이터 소스 관리**
2. 사용할 데이터 소스 옆 `...` → **데이터 소스 ID 복사**

---

## 3. 설치 및 초기 구성

저장소를 클론한 뒤 `setup`을 실행하면 `<HUB_HOME>`(기본 `~/.agent-hub`, 환경 변수 `AGENT_HUB_HOME`으로 변경 가능)을 초기화하고 `bin/`・`lib/`・공유 스킬(`SKILL.md`)・Stop 훅을 설치합니다.

```bash
git clone https://github.com/eg1mb/agent-hub.git
cd agent-hub

# 대화형 초기 설치 (기본 Data Source ID 및 허용 경로 등록 안내 포함)
PYTHONPATH=src python3 -m agent_hub setup

# 비대화형 설치 (CI・재배포용)
PYTHONPATH=src python3 -m agent_hub setup --non-interactive
```

- **최초 실행 동작**: `config.json`이 없을 때 `--agent`를 지정하지 않으면 디스크에 실제로 존재하는 기본 에이전트 경로(`~/.claude`, `~/.codex`, `~/.gemini/config`)만 자동 등록합니다. 특정 에이전트만 설치하려면 `--agent claude`처럼 지정합니다.
- **PATH 등록**: macOS・Linux에서는 `~/.local/bin`이 `$PATH`에 포함되어 있으면 `hub`・`agent-hub` 심볼릭 링크를 자동 생성합니다. Windows에서는 사용자 `PATH`에 `<HUB_HOME>\bin`을 추가합니다. 이를 생략하려면 `--no-path`를 붙입니다.
- **설치 확인**:
  ```bash
  hub status
  ```

### 다중 프로필 및 허용 경로 추가

```bash
# 미등록 ~/.claude*, ~/.codex*, ~/.gemini/config 후보 스캔 후 대화형 추가
hub profile add

# 비대화형 프로필 추가
hub profile add claude ~/.claude-personal --name personal

# .notion-logger.json이 없어도 전역 기본 DB로 기록할 작업 루트 추가
hub allowlist add ~/workspace --mode prefix
```

---

## 4. 환경 설정

- **전역 설정**: `<HUB_HOME>/config.json` (기본 `~/.agent-hub/config.json`)
- **레포별 설정**: 해당 레포의 `.git`이 위치한 루트(또는 상위 작업 디렉토리)의 `.notion-logger.json`

### 전역 설정 (`<HUB_HOME>/config.json`)

전체 예시([`examples/config.example.json`](./examples/config.example.json) 참고):

```json
{
  "schema_version": 1,
  "default_db_allowlist": [
    { "path": "/Users/you/workspace", "mode": "prefix" }
  ],
  "notion": {
    "data_source_id": "xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx",
    "token_path": "~/keyfiles/notion_token.txt",
    "timeout_sec": 30,
    "write_agent_property": true
  },
  "summary": {
    "enabled": true,
    "agent": "agy",
    "model": "",
    "effort": "",
    "timeout_sec": 90
  },
  "subagent_policy": "skip",
  "non_interactive_policy": "skip",
  "profiles": [
    { "agent": "claude", "name": "default", "path": "~/.claude", "enabled": true },
    { "agent": "codex", "name": "default", "path": "~/.codex", "enabled": true },
    { "agent": "agy", "name": "default", "path": "~/.gemini/config", "enabled": true }
  ]
}
```

| 키 | 타입 / 기본값 | 설명 |
| :--- | :--- | :--- |
| `schema_version` | `int` / `1` | 설정 파일 스키마 버전 (자동 관리) |
| `default_db_allowlist` | `list` / `[]` | `.notion-logger.json`이 없는 경로 중 전역 `notion.data_source_id`로 기록할 경로 목록 (`{path, mode}` 형식: `prefix`는 하위 전체, `exact`는 해당 폴더만 적용. `hub allowlist`로 관리) |
| `profiles` | `list` / (존재하는 기본 경로) | 훅을 관리할 에이전트 프로필 목록 (`{agent, name, path, enabled}` 형식, `hub profile`로 관리) |
| `subagent_policy` | `str` / `"skip"` | 서브에이전트 턴 기록 정책 (`"skip"`이면 생략, `"log"` 등 그 외 값이면 기록 — Claude・Codex・agy) |
| `non_interactive_policy` | `str` / `"skip"` | 비대화형 실행(`claude -p`, `codex exec` 등) 기록 정책 (`"skip"`이면 생략, 그 외 값이면 기록 — Claude・Codex) |
| `notion.data_source_id` | `str` / `""` | 전역 기본 Notion Data Source ID (Notion DB 메뉴: `설정 → 데이터 소스 관리 → 소스 옆 ... → 데이터 소스 ID 복사`). 비어 있으면 전역 업로드를 건너뛰고 로컬(`local_only`)에만 저장하며, API 버전은 `2026-12-01`로 고정 |
| `notion.token_path` | `str` / `"~/keyfiles/notion_token.txt"` | 전역 기본 Notion API 토큰 파일 경로 (레포 설정에 `token_path`가 없을 때 사용) |
| `notion.timeout_sec` | `int` / `30` | Notion API 요청 타임아웃(초) |
| `notion.write_agent_property` | `bool` / `false` | `true`이고 대상 Data Source에 `에이전트` 속성(`select`・`rich_text`)이 있을 때만 에이전트명 자동 기입 |
| `summary.enabled` | `bool` / `true` | `false`이면 AI 요약을 생략하고 원문 응답 앞 200자를 그대로 기록 |
| `summary.agent` | `str` / `"agy"` | 요약에 사용할 에이전트 CLI (`agy`・`claude`・`codex`) |
| `summary.model` | `str` / `""` | 요약 에이전트에 전달할 모델명 (비어 있으면 해당 에이전트 기본 모델 사용) |
| `summary.effort` | `str` / `""` | 요약 추론 강도 (`low`・`medium`・`high` 등, 비어 있으면 에이전트 기본값 사용) |
| `summary.timeout_sec` | `int` / `90` | 요약 프로세스 제한 시간(초, 최소 `10`) |

> **요약 격리 정책**: 요약 실행 시 `agent-hub`는 항상 빈 임시 디렉토리에서 실행하고, 자식 프로세스에만 `AGENT_HUB_SKIP=1`을 주입하며, 에이전트별 도구 차단・비저장 옵션(`agy --sandbox --settings`, `claude --safe-mode --tools "" --no-session-persistence`, `codex exec --ephemeral --sandbox read-only --ignore-user-config`)을 강제 적용합니다.

### 레포별 설정 (`<repo_root>/.notion-logger.json`)

1. **별도 DB 분기** (예: 개인 DB・회사 DB 분리)
   ```json
   {
     "data_source_id": "yyyyyyyy-yyyy-yyyy-yyyy-yyyyyyyyyyyy",
     "token_path": "~/keyfiles/notion_token.txt",
     "project_name": "agent-hub",
     "enabled": true
   }
   ```
2. **로컬 전용 기록** (Notion 업로드 비활성화, 로컬 조회만 사용)
   ```json
   {
     "enabled": false,
     "project_name": "local-experiment"
   }
   ```

| 키 | 타입 / 기본값 | 설명 |
| :--- | :--- | :--- |
| `data_source_id` | `str` / `""` | 이 레포에서 사용할 Notion Data Source ID. 생략 시 전역 `config.json`의 `notion.data_source_id` 사용 |
| `token_path` | `str` / `""` | 별도 워크스페이스용 토큰 파일 경로. 생략 시 전역 `config.json`의 `notion.token_path` 사용 |
| `project_name` | `str` / `""` | Notion `프로젝트` 속성 및 로컬 조회(`hub recent --project`)에 사용할 프로젝트명. 생략 시 루트 폴더명 사용 |
| `enabled` | `bool` / `true` | `false`로 지정하면 Notion 업로드를 건너뛰고 로컬(`local_only`)에만 기록 (`hub recent`・`hub handoff`로 조회 가능) |

- **탐색 범위**: 현재 작업 디렉토리(`cwd`)에서 `.git`이 있는 레포 루트까지 상위로 올라가며 `.notion-logger.json` 탐색 (`~`・`<HUB_HOME>`은 제외)
- **오류 시 안전 차단(Fail-Closed)**: 레포 `.notion-logger.json`에 JSON 문법 오류, 잘못된 `data_source_id`, 구형 `database_id`가 있으면 전역 DB로 우회하지 않고 로컬에 저장한 뒤 `failed` 처리
- **전역 DB 기본 적용**: 레포 설정이 없으면 `default_db_allowlist`에 등록된 경로만 전역 `notion.data_source_id`로 기록하고, 그 외 경로(`/tmp` 등)는 자동 스킵

---

## 5. 명령어 레퍼런스

아래 명령어의 `hub` 대신 `agent-hub`를 사용해도 동일하게 동작합니다.

### 설치・진단・해제

| 명령어 | 옵션 | 설명 |
| :--- | :--- | :--- |
| `hub setup` | `--agent {all,claude,codex,agy}` (기본 `all`)<br>`--non-interactive`<br>`--dry-run`<br>`--no-path` | `<HUB_HOME>` 초기화 및 `bin`・`lib`・`SKILL.md`・프로필 Stop 훅 설치. 최초 실행 시 `--agent`를 지정하지 않으면 존재하는 기본 에이전트 경로만 자동 등록하고, 지정하면 해당 에이전트만 등록 (`--no-path`: PATH 등록・심링크 생략) |
| `hub status` | `--json` | 훅 등록 여부, 전역 Notion・요약 설정(`config.json`), 허용 경로(`allowlist`), 턴 처리 상태(`pending`・`failed`・`synced`・`local_only`) 진단 (읽기 전용) |
| `hub remove` | `--agent {all,claude,codex,agy}` (기본 `all`)<br>`--profile <name>`<br>`--dry-run` | `agent-hub`가 설치한 훅, `agy` 권한 규칙, 공유 스킬, PATH 심링크만 선택 해제 (`config.json`과 로컬 턴 데이터는 보존) |

### 프로필 관리

| 명령어 | 인자 / 옵션 | 설명 |
| :--- | :--- | :--- |
| `hub profile add` | `[<agent> <path> [--name <alias>]]` | `agent`는 `claude`・`codex`・`agy` 중 선택. 인자 없이 실행하면 미등록 후보를 스캔해 대화형으로 추가하며, 인자를 지정하면 경로 형식(`.claude*`/`claude*`, `.codex*`/`codex*`, `agy`는 `~/.gemini/config`)과 alias 중복을 검증한 뒤 Stop 훅 설치 및 등록 |
| `hub profile remove` | `<agent> <name_or_path>` | 해당 프로필의 Stop 훅을 제거한 뒤 `config.json`에서 삭제 (`agy`의 마지막 프로필이면 전역 `read_file` 권한 규칙도 함께 제거). 대상 파일이 없으면 정상 통과하고, JSON 문법 오류가 있으면 안전하게 중단 |
| `hub profile list` | (없음) | `config.json`에 등록된 프로필 목록 출력 |
| `hub profile scan` | (없음) | `~/.claude*`, `~/.codex*`, `~/.gemini/config` 경로에서 등록 가능한 프로필 후보 스캔 (읽기 전용) |

### 기본 DB 허용 경로 관리

| 명령어 | 인자 / 옵션 | 설명 |
| :--- | :--- | :--- |
| `hub allowlist add` | `<path> [--mode {prefix,exact}]` (기본 `prefix`) | `.notion-logger.json`이 없는 경로라도 전역 `notion.data_source_id`로 기록되도록 추가 (`prefix`: 하위 전체, `exact`: 해당 폴더만) |
| `hub allowlist remove` | `<path>` | 등록된 허용 경로 제거 |
| `hub allowlist list` | (없음) | 등록된 허용 경로 목록 출력 |

### 기록 조회

| 명령어 | 인자 / 옵션 | 설명 |
| :--- | :--- | :--- |
| `hub recent` | `--all`<br>`--project <name>`<br>`--path <dir>`<br>`--agent <name>`<br>`--limit <N>` (기본 `10`)<br>`--json` | 최근 작업 턴 목록 조회 (읽기 전용・파일 잠금 없음). 옵션이 없으면 현재 프로젝트 루트 기준으로 조회하며, `--path`는 실제 디렉토리 존재 여부와 무관하게 기록된 경로와 매칭 |
| `hub handoff` | `--all`<br>`--project <name>`<br>`--path <dir>`<br>`--agent <name>`<br>`--limit <N>` (기본 `5`)<br>`--json` | 최근 핸드오프와 주요 결정사항 조회 (`hub recent`와 옵션 동일, 읽기 전용) |
| `hub show` | `<turn_key> [--raw] [--json]` | 특정 턴 상세 조회 (`--raw`: 원문 프롬프트・응답・액션 포함) |

### 동기화・정리

| 명령어 | 옵션 | 설명 |
| :--- | :--- | :--- |
| `hub sync` | `--dry-run` | 미완료・실패(`pending`・`failed`・요약 실패) 턴을 현재 설정 기준으로 다시 확인해 즉시 재시도 (완료된 `synced`와 의도적 `local_only` 제외). 누락된 턴은 발생 시간순으로 제자리에 삽입하고, 요약 실패로 원문이 올라간 블록은 요약 성공 시 제자리 갱신 |
| `hub gc` | `--older-than <Nd>` (기본 `30d`)<br>`--purge-agy-history`<br>`--dry-run` | 처리가 끝난(`synced`・`local_only`) 오래된 로컬 턴 파일 정리 (`--purge-agy-history`: 연결된 `agy -p` 요약 대화 기록까지 함께 삭제) |

### Agent 도구 (내부 진입점)

| 명령어 | 인자 | 설명 |
| :--- | :--- | :--- |
| `hub hook` | `<claude\|codex\|agy>` | 각 에이전트의 Stop 훅이 호출하는 내부 진입점. 턴을 로컬에 즉시 저장한 뒤 `hub worker`를 분리 실행하고 종료 |
| `hub worker` | (없음) | Stop 훅이 분리된 자식 프로세스로 실행하는 비동기 처리기. 요약과 Notion 업로드를 수행하며, 일시 오류는 1회 재시도 후 실패 시 `failed`로 기록 |

---

## 6. 로컬 저장 구조 및 동작 흐름

### `<HUB_HOME>` 디렉토리 구조

```text
~/.agent-hub/
├── config.json                          # 전역 설정 (0600)
├── bin/
│   ├── agent-hub                        # 실행 래퍼 (Windows는 agent-hub.cmd)
│   └── hub                              # agent-hub 별칭
├── lib/agent_hub/                       # 설치된 Python 패키지 사본
└── data/
    ├── turns/YYYY-MM-DD/*.json          # 턴별 로컬 원본・요약・동기화 상태 (0600)
    ├── state/
    │   ├── db_schema_cache.json         # Notion Data Source 스키마 캐시
    │   ├── session_map.json             # 세션 ↔ 부모/일자 페이지 매핑
    │   ├── dedup_index.json             # 중복 저장 방지 및 액션 커서
    │   ├── profile_status.json          # 프로필별 마지막 수신 시각
    │   └── worker.lock                  # 동시 워커 실행 방지 락
    ├── logs/                            # 훅・워커 실행 로그 (hub.log, worker.log)
    └── backups/                         # 외부 설정 파일 수정 전 자동 백업
```

### 처리 흐름

1. 에이전트 턴 종료 시 Stop 훅이 `hub hook <agent>`를 호출합니다.
2. 허용 경로(`.notion-logger.json` 또는 `default_db_allowlist`)에 해당하면 `<HUB_HOME>/data/turns/YYYY-MM-DD/`에 턴 JSON을 원자적으로 저장(`0600`)하고, 분리된 자식 프로세스로 `hub worker`를 실행한 뒤 즉시 종료합니다.
3. `hub worker`는 설정된 에이전트(`summary.agent`)로 제목・요약・결정사항・핸드오프를 생성하고 Notion Data Source에 업로드합니다. 일시적 네트워크・5xx・짧은 429(15초 이하) 오류는 프로세스 내에서 1회 재시도하며, 실패 시 `failed`로 기록합니다.
4. 실패하거나 누락된 턴은 `hub sync`로 언제든 재시도할 수 있으며, 시간순 `position` 지정으로 기존 기록 사이 제자리에 삽입됩니다.
5. `setup` 시 설치되는 공유 스킬([`skills/agent-hub/SKILL.md`](./skills/agent-hub/SKILL.md) → `~/.agents/skills/agent-hub/SKILL.md`)을 통해 다른 에이전트나 새 세션에서도 `hub handoff`・`hub recent`로 이전 작업 맥락을 바로 이어 읽을 수 있습니다.
