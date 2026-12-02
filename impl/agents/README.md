# agents/ — Agent 코드

플랫폼에 올라가는 Agent 자체다. 폴더 하나 = Agent 하나(`agent.py` + `agent-manifest.json`). 지금은 `invoice-summary` 하나.

## 파일

- `invoice-summary/agent.py`: `handle(ctx, message)`. 도구는 `ctx.call_tool`, 모델은 `ctx.generate`로만 부른다.
- `invoice-summary/agent-manifest.json`: 이름·버전·필요한 도구·scope.

## 의존 허용

없음. Agent 코드는 플랫폼 모듈을 import 하지 않고 Runtime이 넘겨 주는 ctx만 쓴다. 그래야 다른 저장소에서 만든 Agent도 같은 방식으로 올릴 수 있다.

규칙은 [`impl/layers.json`](../layers.json)에 있고 `test_layers.py`가 코드와 이 절을 함께 검사한다. 바꿀 때는 셋을 같은 PR에서 바꾼다.

## 테스트

`python -m unittest discover -s impl/tests -p test_agent_runtime.py` 처럼 해당 파일만 돌리고, 끝에 `make test-impl`로 전체를 한 번 돌린다. 관련 테스트: `test_agent_runtime.py`

## 고칠 때 주의

- API 키, 주소, 비밀값을 코드에 넣지 않는다. 모델·도구는 전부 Gateway를 거친다.
