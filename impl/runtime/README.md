# runtime/ — Agent Runtime

Agent 코드를 정문 API와 다른 프로세스에서 실행하고, 실행마다 A2A Task 상태를 기록한다.

## 파일

- `runtime.py`: `POST /v1/executions`, `GET /v1/tasks/<id>`, `POST /v1/deployments`. Agent에게 `ctx`(call_tool, generate)를 넘긴다. 처음 부르는 버전은 올라온 패키지에서 불러온다.
- `sandbox.py`: `PackageLoader`(Registry에서 패키지를 받아 digest 확인 후 `<work>/<Agent>/<버전>/`에 풂), `ProcessAgent`(Agent 하나를 자식 프로세스로).
- `worker.py`: 자식 프로세스. 표준 입출력 JSON 한 줄씩으로 Runtime과 이야기하고, 모델·도구는 Runtime에 부탁한다.

## 의존 허용

`common`, `telemetry`, `identity`, `factory`(패키지 형식: 풀기·digest만)

규칙은 [`impl/layers.json`](../layers.json)에 있고 `test_layers.py`가 코드와 이 절을 함께 검사한다. 바꿀 때는 셋을 같은 PR에서 바꾼다.

## 테스트

`python -m unittest discover -s impl/tests -p test_agent_runtime.py` 처럼 해당 파일만 돌리고, 끝에 `make test-impl`로 전체를 한 번 돌린다. 관련 테스트: `test_agent_runtime.py`, `test_platform.py`, `test_hot_load.py`

## 고칠 때 주의

- Agent가 Gateway를 우회해 모델·도구를 직접 부를 수 있는 길을 `ctx`에 만들지 않는다.
- Agent 프로세스에 내부 서명 키·DB 주소 같은 환경 변수를 넘기지 않는다(`sandbox.PASS_ENV`만). 격리는 1단계(프로세스·작업 폴더·환경)이고 파일 시스템·네트워크는 아직 막지 않는다.
