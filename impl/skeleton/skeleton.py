"""관통 시나리오(journey.json)를 새로 띄운 로컬 스택에 단계별로 확인하고, 10단계의 초록·빨강·아직 없음 표를 출력한다.

python impl/skeleton/skeleton.py          표 출력
python impl/skeleton/skeleton.py --json   같은 결과를 JSON으로 출력

단계마다 결과는 셋 중 하나다.
  green    만든 단계이고 확인을 통과했다
  red      만든 단계인데 확인에 실패했다 → 종료 코드 1
  missing  아직 만들지 않은 단계(확인 함수가 없다) → 종료 코드에 영향 없음
섹션 K1~K9가 단계를 하나씩 만들 때마다 CHECKS에 그 단계의 확인 함수를 더한다.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE.parent / "scenarios"))
import run  # noqa: E402
import jwt  # noqa: E402

from common import SIGNATURE_HEADER, call_json, load_ref, sign  # noqa: E402
from evaluation import evaluate  # noqa: E402
from tuning import tune  # noqa: E402
from identity import client  # noqa: E402
from stack import Stack  # noqa: E402

JOURNEY = HERE / "journey.json"
LABELS = {"green": "초록", "red": "빨강", "missing": "아직 없음"}
TOOL = "urn:agent-platform:tool:tool-search"  # 위임 토큰을 쓸 도구 하나(RFC 8707 resource)
WORKLOAD = "spiffe://agent-platform.local/agent/invoice-summary"  # invoice-summary Agent의 workload ID(SPIFFE)
RUN_STATES = ["TASK_STATE_SUBMITTED", "TASK_STATE_WORKING", "TASK_STATE_COMPLETED"]  # 성공한 실행이 거치는 A2A 1.0 TaskState
TRACE_WAIT_S = 5  # trace 단계가 span을 기다리는 최대 시간(초)
INVOICE = "청구서 INV-2026-001 / 거래처 한빛상사 / 합계 1,250,000원 / 지급 기한 2026-12-31"  # 관통 시나리오의 입력


# 관통 시나리오의 단계 목록을 읽는다.
def load_journey(path=JOURNEY):
    return json.loads(Path(path).read_text(encoding="utf-8"))["steps"]


# register 단계: invoice-summary의 Agent Card(A2A 1.0)를 Registry에 등록하고, 최신 버전으로 조회한 카드가 등록한 카드와
# 같은지, 같은 버전을 다시 등록하면 409로 거부되는지(덮어쓰지 않는지) 본다.
def check_register(stack, step):
    card = json.loads(run.CARD.read_text(encoding="utf-8"))
    agents = stack.urls["agent-registry"] + "/v1/agents"
    created = call_json("POST", agents, card)[0]
    fetched_status, _, fetched = call_json("GET", agents + "/" + card["name"])
    again = call_json("POST", agents, card)[0]
    if created != 201:
        return False, f"등록 실패: {created}"
    if (fetched_status, fetched) != (200, card):
        return False, "조회한 Agent Card가 등록한 카드와 다르다"
    if again != 409:
        return False, f"같은 버전을 다시 등록했는데 거부하지 않았다: {again}"
    return True, f"{card['name']} {card['version']} 등록, 조회한 Agent Card 일치, 같은 버전 다시 등록은 409"


# token 단계: 앱 사용자 토큰 → Agent workload 토큰 → 도구 하나용 위임 토큰(RFC 8693)을 받고, 셋 다 IdP의 JWKS 공개 키로 검증한다.
# 위임 토큰은 주체가 사용자 그대로, act가 Agent(SPIFFE ID), 대상이 도구 하나, 수명 60초 이하여야 하고,
# 사용자 scope보다 넓은 교환은 거부돼야 한다.
def check_token(stack, step):
    idp = stack.urls["idp"]
    jwks = jwt.PyJWKClient(idp + "/.well-known/jwks.json")

    def verify(token, audience):
        return jwt.decode(token, jwks.get_signing_key_from_jwt(token), algorithms=["RS256"], audience=audience, issuer=idp)

    try:
        user = client.user_token(idp, "user-demo")
        workload = client.workload_token(idp, "invoice-summary")
        delegated = verify(client.exchange(idp, user, workload, TOOL, "tools.read"), TOOL)
        actor = verify(workload, idp)["sub"]
        verify(user, "agent-platform")
    except (client.TokenError, jwt.InvalidTokenError) as exc:
        return False, f"토큰 발급·검증 실패: {exc}"
    if (delegated["sub"], delegated.get("act"), delegated["scope"]) != ("user-demo", {"sub": actor}, "tools.read") \
            or delegated["exp"] - delegated["iat"] > 60:
        return False, "위임 토큰의 sub·act·scope·수명이 다르다"
    try:
        client.exchange(idp, user, workload, TOOL, "tools.read tools.write")
        return False, "사용자 scope보다 넓은 위임 토큰을 내줬다"
    except client.TokenError:
        pass
    return True, f"user-demo → {actor} 위임 토큰(aud 도구 하나, 60초), 넓은 scope 교환은 거부"


# invoke 단계: 정문 API로 invoice-summary(등록 단계에서 등록됨)를 호출해 성공하고, invocationId로 같은 결과를 다시 읽고,
# 코드는 있지만 Registry에 등록되지 않은 Agent(my-message-agent)는 404로 호출되지 않는지 본다.
def check_invoke(stack, step):
    api = stack.urls["platform-api"] + "/v1/agents/"
    auth = {"Authorization": "Bearer " + client.user_token(stack.urls["idp"], "user-demo")}
    body = {**load_ref().load("invocation"), "input": {"type": "message", "content": INVOICE}}

    def invoke(agent_id):
        return call_json("POST", api + agent_id + "/invocations", body, {**auth, "Idempotency-Key": "skeleton-" + uuid.uuid4().hex})

    status, _, result = invoke("invoice-summary")
    if status != 200 or result.get("status") != "succeeded":
        return False, f"invoice-summary 호출 실패: {status}"
    stored = call_json("GET", api + "invoice-summary/invocations/" + result["invocationId"], None, auth)
    if (stored[0], stored[2]) != (200, result):
        return False, "invocationId로 읽은 결과가 호출 응답과 다르다"
    unregistered = invoke("my-message-agent")[0]
    if unregistered != 404:
        return False, f"등록되지 않은 Agent를 호출했는데 404가 아니다: {unregistered}"
    return True, f"invoice-summary {result['agentVersion']} 호출 성공, 결과 다시 읽기 일치, 등록되지 않은 Agent는 404"


# run 단계: 정문 API로 invoice-summary를 호출한 뒤, Runtime에 기록된 Task를 읽어 본다.
# Task가 A2A 1.0 Task 모양이고, SUBMITTED → WORKING → COMPLETED를 거쳤고, artifact가 호출 결과의 출력과 같아야 한다.
# Agent가 정문 API가 아니라 Runtime 프로세스에서 돌았는지는 두 서비스의 감사 기록(runtime 기록이 어느 쪽에 남았나)으로 본다.
def check_run(stack, step):
    from a2a.types import Task
    from google.protobuf.json_format import ParseDict, ParseError
    auth = {"Authorization": "Bearer " + client.user_token(stack.urls["idp"], "user-demo")}
    body = {**load_ref().load("invocation"), "input": {"type": "message", "content": INVOICE}}
    trace = run.new_traceparent()
    status, _, result = call_json("POST", stack.urls["platform-api"] + "/v1/agents/invoice-summary/invocations", body,
                                  {**auth, "Idempotency-Key": "skeleton-" + uuid.uuid4().hex, "traceparent": trace})
    if status != 200:
        return False, f"invoice-summary 호출 실패: {status}"
    task_id = result["invocationId"]
    status, _, task = call_json("GET", stack.urls["agent-runtime"] + "/v1/tasks/" + task_id, None,
                                {SIGNATURE_HEADER: sign(stack.internal_key, {"taskId": task_id})})
    if status != 200:
        return False, f"Runtime에 Task가 기록되지 않았다: {status}"
    try:
        ParseDict(task, Task())
    except ParseError:
        return False, "기록된 Task가 A2A 1.0 Task 모양이 아니다"
    history = task.get("metadata", {}).get("stateHistory")
    if task["status"].get("state") != "TASK_STATE_COMPLETED" or history != RUN_STATES:
        return False, f"Task 상태가 SUBMITTED → WORKING → COMPLETED가 아니다: {history}"
    if [p.get("data") for a in task.get("artifacts", []) for p in a["parts"]] != [result["output"]]:
        return False, "Task의 artifact가 호출 결과의 출력과 다르다"
    ran_in = {name for name in ("platform-api", "agent-runtime")
              if any(r["component"] == "runtime" for r in run.trace_records(stack, name, trace.split("-")[1]))}
    if ran_in != {"agent-runtime"}:
        return False, f"Agent가 Runtime 프로세스에서만 돌지 않았다: {sorted(ran_in)}"
    return True, f"Task {task_id[:12]}… " + " → ".join(s.removeprefix("TASK_STATE_") for s in history) + ", Runtime 프로세스에서 실행"


# tool 단계: 정문 API로 invoice-summary를 호출하면 Agent가 청구서 조회 도구(MCP 서버)를 부르고, 결과에 도구만 아는 지급 상태가 들어간다.
# MCP 서버의 감사 기록으로 tools/call invoice-lookup을 받았고, 받은 토큰의 주체가 사용자(user-demo)이고 대신 일한 Agent(act)가
# invoice-summary인지(위임 토큰) 본다. 토큰 없이 MCP 서버를 직접 부르면 401이어야 한다.
def check_tool(stack, step):
    auth = {"Authorization": "Bearer " + client.user_token(stack.urls["idp"], "user-demo")}
    body = {**load_ref().load("invocation"), "input": {"type": "message", "content": INVOICE}}
    trace = run.new_traceparent()
    status, _, result = call_json("POST", stack.urls["platform-api"] + "/v1/agents/invoice-summary/invocations", body,
                                  {**auth, "Idempotency-Key": "skeleton-" + uuid.uuid4().hex, "traceparent": trace})
    if status != 200:
        return False, f"invoice-summary 호출 실패: {status}"
    if "미지급" not in result["output"]["content"]:
        return False, "결과에 청구서 조회 도구가 준 지급 상태가 없다"
    calls = [(r.get("method"), r.get("name"), r.get("subject"), r.get("actor"))
             for r in run.trace_records(stack, "invoice-mcp", trace.split("-")[1])]
    if calls != [("tools/call", "invoice-lookup", "user-demo", WORKLOAD)]:
        return False, f"MCP 서버가 위임 토큰으로 invoice-lookup을 한 번 받지 않았다: {calls}"
    unauthenticated = call_json("POST", stack.urls["invoice-mcp"] + "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                                {"Accept": "application/json, text/event-stream"})[0]
    if unauthenticated != 401:
        return False, f"토큰 없이 MCP 서버를 불렀는데 401이 아니다: {unauthenticated}"
    return True, "MCP tools/call invoice-lookup, 위임 토큰(sub user-demo, act invoice-summary), 토큰 없으면 401"


# guard 단계: Guardrails 공통 검사 서비스와 집행 지점. 일반 청구서는 통과하고, 기밀 표시가 들어간 출력은 403으로 막혀야 한다.
# 막은 것이 집행 지점 혼자가 아니라 검사 서비스의 결정인지 감사 기록(runtime 지점 거부, confidential-marker)으로 본다.
# 아직 검색 경로가 없는 RAG 지점은 같은 결정 API에 직접 물어, 정책보다 높은 분류의 문서를 막는지 본다.
def check_guard(stack, step):
    auth = {"Authorization": "Bearer " + client.user_token(stack.urls["idp"], "user-demo")}

    def invoke(content):
        trace = run.new_traceparent()
        body = {**load_ref().load("invocation"), "input": {"type": "message", "content": content}}
        status, _, out = call_json("POST", stack.urls["platform-api"] + "/v1/agents/invoice-summary/invocations", body,
                                   {**auth, "Idempotency-Key": "skeleton-" + uuid.uuid4().hex, "traceparent": trace})
        decisions = [(r.get("point"), r.get("allow"), r.get("rules"))
                     for r in run.trace_records(stack, "guardrails", trace.split("-")[1])]
        return status, out, decisions

    status, _, decisions = invoke(INVOICE)
    if status != 200 or ("runtime", True, []) not in decisions:
        return False, f"일반 청구서가 검사를 통과하지 못했다: {status} {decisions}"
    status, out, decisions = invoke("[기밀] 내부 단가표: A사 납품가 9,800원")
    if status != 403 or (out or {}).get("detail") != "Blocked by guardrail: confidential-marker":
        return False, f"기밀 표시가 들어간 출력이 막히지 않았다: {status}"
    if ("runtime", False, ["confidential-marker"]) not in decisions:
        return False, f"검사 서비스에 Runtime 지점의 거부 결정이 없다: {decisions}"
    rag = {"input": {"point": "rag", "text": "내부 문서", "classification": "internal", "documentClassification": "confidential"}}
    status, _, out = call_json("POST", stack.urls["guardrails"] + "/v1/data/guardrails/decision", rag)
    if status != 200 or out["result"]["allow"] is not False:
        return False, "RAG 지점에서 정책보다 높은 분류의 문서를 통과시켰다"
    return True, "일반 출력 통과, 기밀 출력은 Runtime 지점에서 403(confidential-marker), RAG 분류 초과 문서 거부"


# trace 단계: 정문 API로 invoice-summary를 한 번 부르고, 로컬 수집기에서 그 trace를 읽는다. span이 trace 하나로 이어져야 한다:
# 정문 span(부모 = 앱이 보낸 span) → invoke_agent → execute_tool·chat. 각 GenAI span에는 gen_ai.operation.name이 있어야 한다.
# span은 배치로 조금 늦게 오므로 TRACE_WAIT_S까지 다시 읽는다.
def check_trace(stack, step):
    auth = {"Authorization": "Bearer " + client.user_token(stack.urls["idp"], "user-demo")}
    body = {**load_ref().load("invocation"), "input": {"type": "message", "content": INVOICE}}
    trace = run.new_traceparent()
    status = call_json("POST", stack.urls["platform-api"] + "/v1/agents/invoice-summary/invocations", body,
                       {**auth, "Idempotency-Key": "skeleton-" + uuid.uuid4().hex, "traceparent": trace})[0]
    if status != 200:
        return False, f"invoice-summary 호출 실패: {status}"
    wanted = ("invoke_agent", "execute_tool", "chat")

    def named(spans, prefix):
        return next((s for s in spans if s["name"].startswith(prefix + " ")), None)

    deadline, spans = time.monotonic() + TRACE_WAIT_S, []
    while time.monotonic() < deadline:
        code, _, out = call_json("GET", f"{stack.urls['otel-collector']}/v1/traces/{trace.split('-')[1]}")
        spans = out["spans"] if code == 200 else []
        if all(named(spans, w) for w in ("POST",) + wanted):  # 정문 span은 맨 마지막에 끝나므로 그것까지 기다린다
            break
        time.sleep(0.1)
    found = {w: named(spans, w) for w in ("POST",) + wanted}
    missing = [w for w, s in found.items() if s is None]
    if missing:
        return False, f"trace에 span이 없다: {', '.join(missing)}"
    chain = [(found["POST"], trace.split("-")[2]), (found["invoke_agent"], found["POST"]["spanId"]),
             (found["execute_tool"], found["invoke_agent"]["spanId"]), (found["chat"], found["invoke_agent"]["spanId"])]
    broken = [s["name"] for s, parent in chain if s["parentSpanId"] != parent]
    if broken:
        return False, f"trace가 끊겼다(부모가 다름): {', '.join(broken)}"
    unlabeled = [w for w in wanted if found[w]["attributes"].get("gen_ai.operation.name") != w]
    if unlabeled:
        return False, f"GenAI 규약 속성 gen_ai.operation.name이 없다: {', '.join(unlabeled)}"
    services = sorted({s["service"] for s in spans})
    return True, f"trace 하나에 span {len(spans)}개(" + ", ".join(services) + "), 정문 → invoke_agent → execute_tool·chat"


# evaluate 단계: golden dataset으로 invoice-summary를 평가한다(과제마다 한 번 시행). 점수가 기준을 넘는지는 보지 않는다
# (v1은 미달이고 K9 튜닝이 고친다). 대신 평가가 제대로 됐는지 본다: 결과가 evaluation.schema.json 모양이고, 모든 과제를 채점했고,
# 실패한 과제마다 실패 분류가 있고, 점수가 통과 과제 / 전체와 맞고, Registry에 그 Agent 버전과 함께 저장돼 다시 읽힌다.
def check_evaluate(stack, step):
    from jsonschema import ValidationError
    report = evaluate.evaluate(stack.urls, trials=1)
    record, cases = report["evaluation"], report["cases"]
    try:
        load_ref().validators()["evaluation"].validate(record)
    except ValidationError:
        return False, "평가 결과가 evaluation.schema.json 모양이 아니다"
    if len(cases) != len(evaluate.load_dataset()["cases"]):
        return False, f"채점하지 않은 과제가 있다: {len(cases)}개만 채점"
    unclassified = [c["id"] for c in cases if not c["passed"] and not c["failures"]]
    if unclassified:
        return False, "실패했는데 실패 분류가 없는 과제: " + ", ".join(unclassified)
    if record["score"] != round(sum(c["passed"] for c in cases) / len(cases), 4):
        return False, f"점수 {record['score']}가 통과 과제 / 전체와 다르다"
    url = f"{stack.urls['agent-registry']}/v1/agents/invoice-summary/versions/{record['agentVersion']}/evaluations"
    stored = evaluate.store(stack.urls, record)
    status, _, saved = call_json("GET", url)
    if stored != 201 or status != 200 or record not in saved:
        return False, f"평가 결과가 Registry에 저장되지 않았다: {stored}"
    verdict = "통과" if record["passed"] else "미달"
    kinds = ", ".join(f"{k} {v}건" for k, v in sorted(report["failures"].items())) or "없음"
    return True, (f"{record['metric']} {record['score']} / 기준 {record['threshold']}({verdict}), 실패 분류: {kinds}, "
                  f"Registry에 {record['agentVersion']}과 함께 저장")


# tune 단계: v1을 평가하고(과제마다 한 번) 한 바퀴 튜닝한다. 게이트를 통과한 후보가 새 버전으로 등록돼야 한다:
# Registry 최신 Agent Card가 그 버전이고, 그 버전에 기준을 넘고 v1보다 나은 평가 결과가 저장돼 있고,
# 버전을 고르지 않은 정문 API 호출이 그 버전으로 실행된다.
def check_tune(stack, step):
    baseline = evaluate.evaluate(stack.urls, trials=1)
    outcome = tune.tune(stack.urls, stack.internal_key, baseline, trials=1)
    version, before = outcome["registered"], baseline["evaluation"]
    if not version:
        return False, "v2 후보가 등록되지 않았다: " + outcome["gate"]["reason"]
    registry = stack.urls["agent-registry"] + "/v1/agents/invoice-summary"
    status, _, card = call_json("GET", registry)
    if status != 200 or card.get("version") != version:
        return False, f"Registry의 최신 Agent Card가 {version}이 아니다: {card.get('version') if status == 200 else status}"
    status, _, saved = call_json("GET", f"{registry}/versions/{version}/evaluations")
    better = [r for r in (saved if status == 200 else []) if r["passed"] and r["score"] > before["score"]]
    if not better:
        return False, f"{version}에 기준을 넘고 v1보다 나은 평가 결과가 없다"
    auth = {"Authorization": "Bearer " + client.user_token(stack.urls["idp"], "user-demo")}
    body = {**load_ref().load("invocation"), "input": {"type": "message", "content": INVOICE}}
    status, _, result = call_json("POST", stack.urls["platform-api"] + "/v1/agents/invoice-summary/invocations", body,
                                  {**auth, "Idempotency-Key": "skeleton-" + uuid.uuid4().hex})
    if status != 200 or result.get("agentVersion") != version:
        return False, f"기본 호출이 새 버전으로 가지 않았다: {status} {(result or {}).get('agentVersion')}"
    return True, (f"{before['agentVersion']} 점수 {before['score']} → 후보 {version} 점수 {better[0]['score']}, "
                  f"게이트 통과 후 Registry 등록, 기본 호출이 {version}으로")


# gateway 단계: 이 단계에 적힌 기존 시나리오(정상 호출, 도구 쓰는 Agent, 승인된 쓰기)가 모두 통과해야 한다.
# (통과 여부, 한 줄 설명)을 돌려준다.
def check_gateway(stack, step):
    scenarios = {s["id"]: s for s in run.load_scenarios()}
    # 정의에 없는 시나리오 이름도 실패로 본다(이름을 잘못 적어 확인을 건너뛰지 않게).
    failed = [sid for sid in step["scenarios"]
              if sid not in scenarios or not run.run_scenario(stack, scenarios[sid])["passed"]]
    if failed:
        return False, "실패한 시나리오: " + ", ".join(failed)
    return True, "시나리오 통과: " + ", ".join(step["scenarios"])


# 단계 id → 확인 함수. 여기에 없는 단계는 아직 만들지 않은 것이다.
CHECKS = {"register": check_register, "token": check_token, "invoke": check_invoke, "run": check_run,
          "gateway": check_gateway, "tool": check_tool, "guard": check_guard, "trace": check_trace,
          "evaluate": check_evaluate, "tune": check_tune}


# 스택을 새로 띄워 단계마다 확인하고, 끝나면 스택을 끈다. 단계마다 {id, title, layer, section, standard, state, detail}.
def run_journey(path=JOURNEY):
    results = []
    with Stack() as stack:
        for step in load_journey(path):
            check = CHECKS.get(step["id"])
            if check is None:
                state, detail = "missing", step["section"] + "에서 만든다: " + step["goal"]
            else:
                passed, detail = check(stack, step)
                state = "green" if passed else "red"
            results.append({k: step[k] for k in ("id", "title", "layer", "section", "standard")}
                           | {"state": state, "detail": detail})
    return results


# 만든 단계가 하나라도 빨강이면 1, 아니면 0. "아직 없음"은 실패가 아니다(스켈레톤이 자라는 중).
def exit_code(results):
    return 1 if any(r["state"] == "red" for r in results) else 0


# 터미널용 표: 단계마다 한 줄, 마지막에 개수를 센다.
def print_table(results):
    print(f"{'':3} {'결과':8} {'섹션':7} {'단계':12} {'층':20} 표준")
    for number, r in enumerate(results, 1):
        print(f"{number:>2}. {LABELS[r['state']]:8} {r['section']:7} {r['title']:12} {r['layer']:20} {r['standard']}")
        print(f"{'':12}{r['detail']}")
    counts = {state: sum(r["state"] == state for r in results) for state in LABELS}
    print(f"\n초록 {counts['green']}개, 빨강 {counts['red']}개, 아직 없음 {counts['missing']}개")


# make skeleton 의 진입점. Windows 터미널에서도 한글이 깨지지 않게 출력을 UTF-8로 맞춘다.
def main(argv=None):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser()
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    results = run_journey()
    if args.json:
        print(json.dumps(results, ensure_ascii=False, indent=2))
    else:
        print_table(results)
    return exit_code(results)


if __name__ == "__main__":
    sys.exit(main())
