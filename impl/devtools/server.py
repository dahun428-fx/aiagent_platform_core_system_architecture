"""DevTools 화면: 로컬 스택 위에서 Agent 하나(invoice-summary)의 등록·호출·추적·평가·튜닝을 한 화면에서 본다(K10).
U6: 개발자가 올린 Agent(예제 ai-coach-guide)와 채팅하며 턴마다 답·trace·token 수를 본다.

python impl/devtools/server.py            http://127.0.0.1:8710 (브라우저를 연다)
python impl/devtools/server.py --port 0   빈 포트 사용. --no-open 이면 브라우저를 열지 않는다
python impl/devtools/server.py --onboard  예제 Agent를 agentctl push로 올린 뒤 화면을 연다(make onboard)
          --model claude                  실제 모델 스택(ANTHROPIC_API_KEY 필요, 요금이 든다). 기본은 가짜 모델

GET  /                       화면 (impl/devtools/index.html)
GET  /api/journey            관통 시나리오 10단계 정의(journey.json)
POST /api/journey            10단계 확인을 새 스택에서 실행(make skeleton과 같음) → {"results": [...]}
GET  /api/agents/<name>      Registry의 모든 버전 [{"card": Agent Card, "evaluations": [평가 결과]}] (K1, K8)
POST /api/invoke             {"content", "version"?, "agent"?} → 정문 API로 부르고 {"status", "body", "traceId", "spans", "usage"} (K2, K7)
                             agent를 비우면 invoice-summary. usage = 모델 경로 span(chat {모델})의 token 수 합계
POST /api/push               예제 Agent를 agentctl push(개발자 토큰) → {"status", "body"} (U2와 같은 길)
POST /api/evaluate           golden dataset으로 기본 버전을 평가하고 Registry에 저장 → 평가 보고서 (K8)
POST /api/tune               기본 버전을 평가한 뒤 튜닝 한 바퀴 → {"baseline": 보고서, "outcome": 튜닝 결과} (K9)

화면은 표준 형식을 그대로 보여 준다: Agent Card(A2A 1.0), 평가 결과(evaluation.schema.json), span(OTLP에서 푼 그대로).
127.0.0.1 에만 바인딩한다. 실행 API는 한 번에 하나씩 돈다(평가·튜닝이 같은 스택의 상태를 바꾸므로).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import threading
import time
import uuid
import webbrowser
from pathlib import Path

HERE = Path(__file__).resolve().parent
IMPL = HERE.parent
sys.path.insert(0, str(IMPL))
sys.path.insert(0, str(IMPL / "skeleton"))
from common import JsonHandler, VERSION_HEADER, call_json, load_ref, serve  # noqa: E402
from evaluation import evaluate  # noqa: E402
from identity import client  # noqa: E402
from tuning import tune  # noqa: E402
import skeleton  # noqa: E402
from stack import Stack  # noqa: E402

PAGE = HERE / "index.html"
AGENT = "invoice-summary"
CARD = IMPL / "factory" / "invoice-summary.card.json"
AGENT_NAME = re.compile(r"[a-z][a-z0-9.-]{1,63}")
AGENT_PATH = re.compile(r"/api/agents/(" + AGENT_NAME.pattern + ")")
EXAMPLE = IMPL.parent / "examples" / "agents" / "ai-coach-guide"  # make onboard·채팅이 올리는 예제 Agent
INVOKE_TIMEOUT_MS = {"fake": 5000, "claude": 60000}  # 실제 모델은 수 초~수십 초 걸린다
TRACE_WAIT_S = 5  # 호출 뒤 span을 기다리는 최대 시간(초)
run_journey = skeleton.run_journey  # 10단계 확인(새 스택). 이름으로 두어 테스트가 바꿔 끼울 수 있다


# 정문 API로 Agent를 한 번 부른다(user-demo, version이 있으면 Agent-Version 헤더). (상태, 응답 본문, trace id)
def invoke(urls, content, version=None, agent=AGENT, timeout_ms=INVOKE_TIMEOUT_MS["fake"]):
    trace = "00-" + uuid.uuid4().hex + "-" + uuid.uuid4().hex[:16] + "-01"
    headers = {"Authorization": "Bearer " + client.user_token(urls["idp"], "user-demo"),
               "Idempotency-Key": "devtools-" + uuid.uuid4().hex, "traceparent": trace}
    if version:
        headers[VERSION_HEADER] = version
    body = {**load_ref().load("invocation"), "input": {"type": "message", "content": content}}
    body["execution"] = {**body["execution"], "timeoutMs": timeout_ms}
    status, _, out = call_json("POST", f"{urls['platform-api']}/v1/agents/{agent}/invocations", body, headers,
                               timeout=timeout_ms / 1000 + 10)
    return status, out, trace.split("-")[1]


# 예제 Agent를 개발자처럼 올린다: agentctl push(별도 프로세스), 개발자 토큰(agents.publish). {"status", "body"}
def push_example(urls):
    token = client.user_token(urls["idp"], "user-developer")
    cmd = [sys.executable, str(IMPL / "factory" / "agentctl.py"), "push", str(EXAMPLE), "--platform", urls["platform-api"],
           "--token", token]
    done = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", timeout=30)
    return json.loads(done.stdout)


# 이번 호출의 모델 사용량: 모델 경로 span(chat {모델})마다 GenAI token 수를 더한다. 비용은 이 token 수에 모델 단가를 곱한 값이다.
def usage(spans):
    chats = [s for s in spans if s["attributes"].get("gen_ai.operation.name") == "chat"]
    return {"model": chats[0]["attributes"].get("gen_ai.request.model") if chats else None, "calls": len(chats),
            "inputTokens": sum(s["attributes"].get("gen_ai.usage.input_tokens", 0) for s in chats),
            "outputTokens": sum(s["attributes"].get("gen_ai.usage.output_tokens", 0) for s in chats)}


# 수집기에서 trace의 span을 읽는다. 정문 span(맨 마지막에 끝난다)이 올 때까지 기다리고, 늦게 오는 span을 위해 한 번 더 읽는다.
def read_trace(urls, trace_id):
    deadline = time.monotonic() + TRACE_WAIT_S
    while True:
        status, _, body = call_json("GET", f"{urls['otel-collector']}/v1/traces/{trace_id}")
        spans = body["spans"] if status == 200 else []
        if any(s["name"].startswith("POST ") for s in spans) or time.monotonic() > deadline:
            break
        time.sleep(0.1)
    time.sleep(evaluate.SETTLE_S)
    status, _, body = call_json("GET", f"{urls['otel-collector']}/v1/traces/{trace_id}")
    return body["spans"] if status == 200 else spans


# Registry에 있는 그 Agent의 모든 버전과 버전마다 저장된 평가 결과.
def agent_versions(urls, name):
    registry = f"{urls['agent-registry']}/v1/agents/{name}"
    status, _, cards = call_json("GET", registry + "/versions")
    if status != 200:
        return None
    return [{"card": card, "evaluations": call_json("GET", f"{registry}/versions/{card['version']}/evaluations")[2]}
            for card in cards]


# 화면 서버를 만든다. 이미 떠 있는 stack을 받아 그 스택에 보낸다. invoice-summary v1 카드를 등록해 둔다(이미 있으면 409라 괜찮다).
def make_server(stack, port=8710):
    lock = threading.Lock()
    call_json("POST", stack.urls["agent-registry"] + "/v1/agents", json.loads(CARD.read_text(encoding="utf-8")))

    class Handler(JsonHandler):
        # GET: 화면, 10단계 정의, Agent 버전, 기동 확인
        def do_GET(self):
            if self.path in ("/", "/index.html"):
                raw = PAGE.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(raw)
            elif self.path == "/api/journey":
                self.send_json(200, {"steps": skeleton.load_journey(), "services": stack.urls})
            elif match := AGENT_PATH.fullmatch(self.path):
                versions = agent_versions(stack.urls, match[1])
                if versions is None:
                    self.send_json(404, {"detail": "Agent not registered"})
                else:
                    self.send_json(200, {"versions": versions})
            elif self.path == "/health/ready":
                self.send_json(200, {"status": "ready"})
            else:
                self.send_json(404, {"detail": "not found"})

        # POST: 실행 API. 한 번에 하나씩.
        def do_POST(self):
            try:
                body = self.read_json() if int(self.headers.get("Content-Length", "0")) else {}
            except ValueError:
                self.send_json(400, {"detail": "body must be JSON"})
                return
            routes = {"/api/journey": self.journey, "/api/invoke": self.invoke, "/api/push": self.push,
                      "/api/evaluate": self.evaluate, "/api/tune": self.tune}
            if self.path not in routes:
                self.send_json(404, {"detail": "not found"})
                return
            if not isinstance(body, dict):
                self.send_json(400, {"detail": "body must be a JSON object"})
                return
            with lock:
                try:
                    routes[self.path](body)
                except (ConnectionError, TimeoutError) as exc:
                    self.send_json(503, {"detail": f"local stack unreachable: {exc}"})

        def journey(self, body):
            self.send_json(200, {"results": run_journey()})

        # 호출 하나와 그 trace·모델 사용량. content는 비지 않은 문자열, version은 있으면 문자열, agent는 있으면 Agent 이름.
        def invoke(self, body):
            content, version, agent = body.get("content"), body.get("version"), body.get("agent", AGENT)
            if not isinstance(content, str) or not content.strip() or not (version is None or isinstance(version, str)) \
                    or not (isinstance(agent, str) and AGENT_NAME.fullmatch(agent)):
                self.send_json(400, {"detail": "content must be a non-empty string, version a string, agent an Agent name"})
                return
            status, out, trace_id = invoke(stack.urls, content, version or None, agent,
                                           INVOKE_TIMEOUT_MS[getattr(stack, "model", "fake")])
            spans = read_trace(stack.urls, trace_id)
            self.send_json(200, {"status": status, "body": out, "traceId": trace_id, "spans": spans, "usage": usage(spans)})

        def push(self, body):
            self.send_json(200, push_example(stack.urls))

        def evaluate(self, body):
            report = evaluate.evaluate(stack.urls, trials=1)
            evaluate.store(stack.urls, report["evaluation"])
            self.send_json(200, report)

        def tune(self, body):
            baseline = evaluate.evaluate(stack.urls, trials=1)
            evaluate.store(stack.urls, baseline["evaluation"])
            outcome = tune.tune(stack.urls, stack.internal_key, baseline, trials=1)
            self.send_json(200, {"baseline": baseline, "outcome": outcome})

    return serve(Handler, port)


# make devtools 의 진입점: 스택을 띄우고, 화면 서버를 열고, 브라우저를 띄운다. Ctrl-C 로 둘 다 끈다.
def parse_args(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8710)
    parser.add_argument("--no-open", action="store_true")
    parser.add_argument("--onboard", action="store_true", help="예제 Agent를 push한 뒤 채팅 화면으로 연다")
    parser.add_argument("--model", choices=sorted(INVOKE_TIMEOUT_MS), default="fake", help="claude면 실제 모델")
    return parser.parse_args(argv)


def main(argv=None):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    args = parse_args(argv)
    if args.model == "claude" and not (os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN")):
        print("ANTHROPIC_API_KEY가 없습니다. 실제 모델 없이 보려면 MODEL을 빼고 실행하세요.")
        return 2
    with Stack(model=args.model) as stack:
        server = make_server(stack, args.port)
        url = f"http://127.0.0.1:{server.server_address[1]}"
        if args.onboard:
            pushed = push_example(stack.urls)
            print(f"예제 Agent push  {pushed['status']}  {json.dumps(pushed['body'], ensure_ascii=False)}", flush=True)
            url += "/#chat"
        print(f"DevTools 화면  {url}  (모델: {args.model})\nCtrl-C로 종료", flush=True)
        if not args.no_open:
            webbrowser.open(url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
