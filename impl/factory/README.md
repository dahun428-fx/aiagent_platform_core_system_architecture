# factory/ — Agent Factory

Agent를 A2A 1.0 Agent Card로 등록하고 버전별로 조회한다(Registry). 개발자가 올린 Agent 패키지를 검사해 패키지 저장소에 넣는다.

## 파일

- `registry.py`: `POST /v1/agents`, `GET /v1/agents/<name>[/versions/<v>]`. 카드 검사는 `a2a-sdk`의 `AgentCard`.
- `package.py`: 패키지 묶기(`build`, 같은 폴더면 같은 digest)·검사(`inspect`: 파일 구성, Manifest·Agent Card, 이름·버전 일치, 요청한 도구, 비밀값)·패키지 저장소(`PackageStore`).
- `agentctl.py`: 개발자 명령. `pack`, `push`(정문 API `POST /v1/agent-packages`, `agents.publish` scope).
- `invoice-summary.card.json`, `seed/`: 예제 카드.

## 의존 허용

`common`

규칙은 [`impl/layers.json`](../layers.json)에 있고 `test_layers.py`가 코드와 이 절을 함께 검사한다. 바꿀 때는 셋을 같은 PR에서 바꾼다.

## 테스트

`python -m unittest discover -s impl/tests -p test_registry.py` 처럼 해당 파일만 돌리고, 끝에 `make test-impl`로 전체를 한 번 돌린다. 관련 테스트: `test_registry.py`, `test_packages.py`

## 고칠 때 주의

- 같은 (이름, 버전)을 다른 내용으로 덮어쓰지 않는다(409). 새 버전은 새 줄. 패키지 저장소도 같다.
- 검사 거부 이유(`detail`)는 개발자가 바로 고칠 수 있게 구체적으로 쓰되, 비밀값 자체는 응답에 넣지 않는다.
