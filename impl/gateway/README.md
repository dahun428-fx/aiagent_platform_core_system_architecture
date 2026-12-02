# gateway/ — Agent Gateway

모델·도구로 나가는 유일한 관문. 호출마다 identity·정책·quota·timeout·trace를 적용한다. 모델 API 키는 여기에만 있다.

## 파일

- `model_route.py`: 모델 경로(재시도, circuit breaker, rate limit).
- `tool_route.py`: 도구 경로(등록된 도구, scope, 승인, 멱등성). 도구 등록 API `GET/POST /v1/tools`(등록은 내부 서명, PostgreSQL `tool_registry`). 검색 도구(`kind: retrieval`)는 knowledgeId를 호출한 Agent로 정하고 문서마다 Guardrails rag 지점에 묻는다.
- `ledger.py`: 도구 실행 기록(PostgreSQL `tool_effects`).
- `claude_upstream.py`: 실제 모델 어댑터(`make live`). 가짜 모델과 같은 `/v1/chat` 모양으로 Anthropic Messages API를 부른다. 모델 API 키(`ANTHROPIC_*`)는 이 프로세스에만 있다.

## 의존 허용

`common`, `telemetry`

규칙은 [`impl/layers.json`](../layers.json)에 있고 `test_layers.py`가 코드와 이 절을 함께 검사한다. 바꿀 때는 셋을 같은 PR에서 바꾼다.

## 테스트

`python -m unittest discover -s impl/tests -p test_platform.py` 처럼 해당 파일만 돌리고, 끝에 `make test-impl`로 전체를 한 번 돌린다. 관련 테스트: `test_platform.py`, `test_live_model.py`(어댑터·키 격리), `test_scenarios.py`(시나리오 표 `scenarios/scenarios.json`)

## 고칠 때 주의

- 오류 본문은 RFC 9457, upstream 주소·원문 오류를 응답에 넣지 않는다.
- 테스트에서 실제 모델을 부르지 않는다. SDK client를 가짜로 바꾸거나 `ANTHROPIC_BASE_URL`을 가짜 서버로 둔다.
- 숫자(timeout, 재시도, 한도)를 바꾸면 `scenarios.json`의 기대값도 같은 PR에서 바꾼다.
