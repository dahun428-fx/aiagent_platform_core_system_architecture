# fakes/ — 가짜 upstream

Gateway 뒤의 모델·도구 역할을 하는 가짜 서버. 시나리오가 고장(지연, 끊김, 5xx)을 주입한다. 실제 모델도 비밀값도 없다.

## 파일

- `fake_model.py`: `POST /v1/chat`, `/_stats`, `/_reset`.
- `fake_tool.py`: 읽기·쓰기 가짜 도구.

## 의존 허용

`common`

규칙은 [`impl/layers.json`](../layers.json)에 있고 `test_layers.py`가 코드와 이 절을 함께 검사한다. 바꿀 때는 셋을 같은 PR에서 바꾼다.

## 테스트

`python -m unittest discover -s impl/tests -p test_scenarios.py` 처럼 해당 파일만 돌리고, 끝에 `make test-impl`로 전체를 한 번 돌린다. 관련 테스트: `test_scenarios.py`

## 고칠 때 주의

- CI는 항상 여기 가짜 모델을 쓴다.
