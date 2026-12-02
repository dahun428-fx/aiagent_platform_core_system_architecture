# observability/ — Agent Observability

서비스들이 OTel로 보낸 span을 받아 trace id로 돌려주는 로컬 수집기.

## 파일

- `collector.py`: `POST /v1/traces`(OTLP/HTTP), `GET /v1/traces/<id>`.

## 의존 허용

`common`

규칙은 [`impl/layers.json`](../layers.json)에 있고 `test_layers.py`가 코드와 이 절을 함께 검사한다. 바꿀 때는 셋을 같은 PR에서 바꾼다.

## 테스트

`python -m unittest discover -s impl/tests -p test_observability.py` 처럼 해당 파일만 돌리고, 끝에 `make test-impl`로 전체를 한 번 돌린다. 관련 테스트: `test_observability.py`

## 고칠 때 주의

- span 이름·속성은 OTel GenAI 시맨틱 규약(`invoke_agent`, `execute_tool`, `chat`)을 따른다. 자세한 버전은 `impl/STANDARDS.md`.
