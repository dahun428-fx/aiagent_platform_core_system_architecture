# AGENTS.md — AI 코딩 도구용 작업 안내

Claude, Codex 같은 AI 코딩 도구가 이 저장소에서 작업할 때 처음 읽는 파일이다. 사람도 같은 내용을 따른다. `CLAUDE.md`는 이 파일을 가리키기만 한다.

## 이 저장소

AI Agent Platform Core System의 정의 문서(가이드 포털)와 그 구현 스켈레톤이 함께 있다.

| 위치 | 내용 |
|---|---|
| `docs/`, `adr/`, `contracts/`, `portal/` | 가이드 본문, 결정 기록, 계약(JSON Schema·OpenAPI), 생성된 오프라인 포털 |
| `impl/` | 10개 Core System 층을 얇게 관통하는 실행 가능한 구현. 시작점은 [`impl/README.md`](impl/README.md) |
| `examples/agents/` | 개발자 저장소에서 만드는 Agent 예제(플랫폼 모듈을 import 하지 않음). `impl/factory/agentctl.py push`로 올린다 |
| `scripts/` | 포털 빌드, 용어 검사, `agentctl.py`(Agent Manifest 검사 CLI) |
| `tests/` | 계약·포털·패키징 테스트 |

## 명령

| 하는 일 | 명령 |
|---|---|
| 의존성 설치 | `make setup` |
| impl 전체 테스트 | `make test-impl` (= `python -m unittest discover -s impl/tests -v`) |
| impl 테스트 한 파일 | `python -m unittest discover -s impl/tests -p test_layers.py` |
| 계약·포털 테스트 | `python -m unittest discover -s tests -v` |
| 관통 시나리오 10단계 | `make skeleton` |
| Agent 올리기 흐름 | `make push-demo` (예제 `examples/agents/ai-coach-guide`) |
| 처음 온 개발자 화면 | `make onboard` (예제 Agent를 올리고 DevTools 채팅. `MODEL=claude`면 실제 모델) |
| 실제 모델로 묻기 | `ANTHROPIC_API_KEY=... make live Q="질문"` (요금이 든다. CI·테스트는 부르지 않는다) |
| 장애 시나리오 표 | `make scenarios` |
| 포털 다시 만들기 | `python scripts/build_portal.py --write` (docs를 바꿨으면 결과도 커밋) |
| 용어 검사 | `python scripts/check_terms.py` |

impl 스택은 PostgreSQL(`initdb`)을 실행마다 임시로 띄운다. root 계정에서는 `initdb`가 거부되므로 일반 사용자로 돌린다.

## impl 층 지도

층 폴더마다 `README.md`가 있다(역할, 파일, 의존 허용, 테스트, 고칠 때 주의). 층을 고치기 전에 그 README를 먼저 읽는다.

| 층 | 폴더 |
|---|---|
| Agent 코드 | `impl/agents/` |
| Agent Factory (Registry) | `impl/factory/` |
| Agent Runtime | `impl/runtime/` |
| Agent Gateway (모델·도구 경로) | `impl/gateway/` |
| Agent Tools (MCP 서버) | `impl/tools/` |
| Agent Identity | `impl/identity/` |
| Guardrails | `impl/guardrails/` |
| Agent Observability | `impl/observability/` |
| Agent Evaluation | `impl/evaluation/` |
| Agent Tuning | `impl/tuning/` |
| DevTools | `impl/devtools/` |
| 가짜 upstream | `impl/fakes/` |

Agent Platform APIs(정문)는 `impl/platform_api.py`, 로컬 스택 조립은 `impl/stack.py`, 공통 HTTP·서명 도우미는 `impl/common.py`, OTel 도우미는 `impl/telemetry.py`다.

**층 사이 import 규칙은 [`impl/layers.json`](impl/layers.json) 한 곳에 있다.** `impl/tests/test_layers.py`가 코드와 각 층 README의 "의존 허용" 절을 이 표와 맞춘다. 새 층 폴더를 만들거나 import를 늘리면 `layers.json`, 그 층 README, 코드를 같은 PR에서 바꾼다.

## 지킬 것

- **TDD.** 실패하는 테스트(또는 시나리오)를 먼저 커밋하고, 구현은 다음 커밋에 한다.
- **계약은 표준, 엔진은 교체 가능.** 헤더·토큰·span 이름·오류 본문은 [`impl/STANDARDS.md`](impl/STANDARDS.md)의 고정 버전을 따른다. 버전을 올리면 그 파일과 시나리오를 같은 PR에서 바꾼다.
- **키는 Gateway에만.** Agent 코드(`impl/agents/`)는 플랫폼 모듈을 import 하지 않고 Runtime이 넘기는 `ctx`로만 모델·도구를 부른다. 모델 API 키는 Gateway의 Claude upstream 프로세스(`impl/gateway/claude_upstream.py`) 환경 변수에만 둔다. stack.py가 `ANTHROPIC_*`를 그 프로세스에만 넘긴다.
- **CI는 가짜 모델.** 실제 모델 호출은 로컬에서 명시적으로 켤 때만 한다. 테스트가 네트워크나 키에 의존하면 안 된다.
- **비밀값 금지.** 키·토큰·비밀번호를 코드, 테스트 데이터, 문서, 커밋에 넣지 않는다.
- **새 의존성은 버전 고정.** `requirements-dev.txt`에 정확한 버전으로 넣고 PR 본문에 이유를 적는다.
- **문서 용어.** 가이드 문체·용어는 [`WRITING.md`](WRITING.md)와 [`terms.json`](terms.json)을 따른다. 특정 벤더 제품명은 가이드에 쓰지 않는다(벤더 중립).
- **Windows CI.** CI는 Ubuntu와 Windows에서 돈다. 시간 창을 재는 테스트는 여유를 두고, 마지막에 끝나는 span(정문 `POST`)까지 기다린다.
