# guardrails/ — Guardrails

집행 지점 4곳(모델, 도구, RAG, Runtime)이 같은 API로 묻는 결정적 검사 서비스.

## 파일

- `guard.py`: `POST /v1/data/guardrails/decision`(OPA Data API 모양) → `{allow, reasons}`.

## 의존 허용

`common`, `telemetry`

규칙은 [`impl/layers.json`](../layers.json)에 있고 `test_layers.py`가 코드와 이 절을 함께 검사한다. 바꿀 때는 셋을 같은 PR에서 바꾼다.

## 테스트

`python -m unittest discover -s impl/tests -p test_guardrails.py` 처럼 해당 파일만 돌리고, 끝에 `make test-impl`로 전체를 한 번 돌린다. 관련 테스트: `test_guardrails.py`

## 고칠 때 주의

- 규칙마다 `owasp` 번호를 붙인다. 감사 기록에 검사한 내용(원문)은 남기지 않는다.
