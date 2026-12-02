# `make setup`으로 만든 .venv/bin/python 이 있으면 그것을, 없으면 python3 을 쓴다. PYTHON=... 으로 바꿀 수 있다.
PYTHON ?= $(if $(wildcard .venv/bin/python),.venv/bin/python,python3)

.PHONY: setup scenarios skeleton eval tune devtools onboard demo push-demo live stack test-impl db

MODEL ?= fake

# .venv 를 만들고 Python 의존성(jsonschema 등)을 설치한다.
# uv 가 있으면 uv 를 쓴다. 없으면 venv 와 ensurepip 를 따로 실행해서, pip 설치가 실패할 때 실제 오류가 보이게 한다.
setup:
	@if command -v uv >/dev/null 2>&1; then \
		uv venv --clear .venv && uv pip install --python .venv/bin/python -r requirements-dev.txt; \
	else \
		python3 -m venv --clear --without-pip .venv && \
		.venv/bin/python -m ensurepip --upgrade --default-pip && \
		.venv/bin/python -m pip install -r requirements-dev.txt; \
	fi

# 새 로컬 스택에 모든 시나리오를 실행하고 통과·실패 표를 출력한다.
scenarios:
	$(PYTHON) impl/scenarios/run.py

# 관통 시나리오 10단계를 확인해 단계별 초록·빨강·아직 없음 표를 출력한다(스켈레톤이 얼마나 자랐는지).
skeleton:
	$(PYTHON) impl/skeleton/skeleton.py

# golden dataset으로 invoice-summary를 평가해 과제별 결과·점수·실패 분류를 출력하고, 결과를 Registry에 저장한다.
eval:
	$(PYTHON) impl/evaluation/evaluate.py

# v1 평가 → 실패 분류로 v2 후보 → Runtime에 후보 배포 → 재평가 → 등록 게이트를 한 바퀴 실행하고 결과를 출력한다.
tune:
	$(PYTHON) impl/tuning/tune.py

# 스택을 띄우고 브라우저에서 DevTools 화면(http://127.0.0.1:8710)을 연다: 10단계, Agent 버전·평가, 호출 trace, 평가·튜닝.
devtools:
	$(PYTHON) impl/devtools/server.py

# 처음 온 개발자용: 스택을 띄우고 예제 Agent(ai-coach-guide)를 agentctl push로 올린 뒤 DevTools 채팅 화면을 연다.
# 질문마다 답(출처 포함), 호출 trace, 모델 token 수를 본다. 실제 모델: ANTHROPIC_API_KEY=... make onboard MODEL=claude (요금이 든다)
onboard:
	$(PYTHON) impl/devtools/server.py --onboard --model $(MODEL)

# 스택을 띄우고 브라우저에서 시나리오 화면(http://127.0.0.1:8700)을 연다.
demo:
	$(PYTHON) impl/demo/server.py

# 로컬 스택에서 예제 Agent(examples/agents/ai-coach-guide)를 agentctl push로 올리고, 검사·등록·거부·호출 결과를 단계별로 출력한다.
push-demo:
	$(PYTHON) impl/demo/push_demo.py

# 실제 모델(Claude)로 스택을 띄우고 예제 Agent를 push한 뒤 질문 하나에 답을 받는다. ANTHROPIC_API_KEY가 필요하고 요금이 든다.
# 질문 바꾸기: make live Q="AI코치는 누가 써?"  키는 Agent Gateway의 Claude upstream 프로세스에만 넘어간다.
live:
	$(PYTHON) impl/demo/live_demo.py "$(Q)"

# 로컬 스택(가짜 모델·도구, Agent Gateway 모델·도구 경로, Platform APIs)을 띄운 채로 둔다.
stack:
	$(PYTHON) impl/stack.py

# impl/ 자동 테스트를 실행한다.
test-impl:
	$(PYTHON) -m unittest discover -s impl/tests -v

# Docker로 로컬 PostgreSQL을 띄운다(선택). 쓰려면 IMPL_DATABASE_URL=postgresql://impl:impl@127.0.0.1:55432/impl 을 함께 준다.
# 주지 않으면 stack.py가 설치된 PostgreSQL(initdb)로 실행마다 임시 DB를 만들고 끝나면 지운다.
db:
	docker compose -f impl/compose.yaml up -d
