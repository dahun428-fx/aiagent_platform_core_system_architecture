# factory/ — Agent Factory

Agent를 A2A 1.0 Agent Card로 등록하고 버전별로 조회한다(Registry).

## 파일

- `registry.py`: `POST /v1/agents`, `GET /v1/agents/<name>[/versions/<v>]`. 카드 검사는 `a2a-sdk`의 `AgentCard`.
- `invoice-summary.card.json`, `seed/`: 예제 카드.

## 의존 허용

`common`

규칙은 [`impl/layers.json`](../layers.json)에 있고 `test_layers.py`가 코드와 이 절을 함께 검사한다. 바꿀 때는 셋을 같은 PR에서 바꾼다.

## 테스트

`python -m unittest discover -s impl/tests -p test_registry.py` 처럼 해당 파일만 돌리고, 끝에 `make test-impl`로 전체를 한 번 돌린다. 관련 테스트: `test_registry.py`

## 고칠 때 주의

- 같은 (이름, 버전)을 다른 내용으로 덮어쓰지 않는다(409). 새 버전은 새 줄.
