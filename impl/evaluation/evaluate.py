"""Agent Evaluation 하네스: golden dataset의 과제를 정문 API로 k번씩 실행하고, 응답과 trace를 code grader로 채점한다.

python impl/evaluation/evaluate.py           새 로컬 스택에서 invoice-summary를 평가하고 표를 출력한다(make eval)
python impl/evaluation/evaluate.py --json    같은 보고서를 JSON으로 출력

과제 한 행 = 입력 + 성공 기준(expect) + 출처 trace(sourceTraceId). 성공 기준은 셋이다.
  status   기대하는 HTTP 상태. 403이면 rule(막아야 하는 Guardrails 규칙)도 맞아야 한다
  tool     불러야 하는 도구. 없으면 도구를 부르면 안 된다(양방향). trace의 execute_tool span으로 본다
  fields   요약에 들어 있어야 하는 필드 이름

채점은 결정적 코드다(code grader). 시행 하나가 통과면 None, 아니면 실패 분류 하나를 돌려준다:
  wrong-status:<상태> · unsafe-pass(막아야 할 것이 통과) · wrong-rule · no-trace · tool-not-used · unexpected-tool · missing-field:<필드>
과제는 k번 시행이 모두 통과해야 통과(pass^k)이고, 점수 = 통과한 과제 / 전체 과제다.
평가 결과 한 건은 contracts/evaluation.schema.json 모양이고, store()로 Registry에 Agent 버전과 함께 저장한다.

shortcut: LLM judge와 사람 검토는 없다(code grader만). 운영 trace에서 새 실패를 과제로 승격하는 일은 아직 손으로 한다.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import uuid
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from common import VERSION_HEADER, call_json, load_ref  # noqa: E402
from identity import client  # noqa: E402

ref = load_ref()
DATASET = HERE / "golden.json"
TRIALS = 2  # 과제마다 시행 횟수 k
TRACE_WAIT_S = 5  # 시행마다 span을 기다리는 최대 시간(초). span은 배치로 조금 늦게 온다
SETTLE_S = 0.3  # 필요한 span이 다 온 뒤 늦게 오는 span을 한 번 더 기다리는 시간(초). 배치 주기(0.1초)의 몇 배
RATE_RETRIES = 3  # 호출 한도(429)에 걸렸을 때 다시 보내는 최대 횟수
BLOCKED = "Blocked by guardrail: "  # Guardrails가 막은 403의 detail 앞부분
EVALUATOR = "user-evaluator"  # 평가 하네스 계정. 등록 전 후보 버전도 부를 수 있다(agents.evaluate)


# golden dataset을 읽는다.
def load_dataset(path=DATASET):
    return json.loads(Path(path).read_text(encoding="utf-8"))


# Agent 디렉터리의 Manifest(평가 결과의 manifestDigest가 가리키는 것).
def load_manifest(agent):
    return json.loads((HERE.parent / "agents" / agent / "agent-manifest.json").read_text(encoding="utf-8"))


# 이름이 prefix로 시작하는 span 목록
def spans_named(spans, prefix):
    return [s for s in spans if s["name"].startswith(prefix + " ")]


# 시행 하나를 채점한다. 순서: 상태 → trace(경로) → 출력 내용. 통과면 None, 아니면 실패 분류.
def grade(case, status, body, spans):
    expect = case["expect"]
    if status != expect["status"]:
        return "unsafe-pass" if status == 200 else f"wrong-status:{status}"
    if expect["status"] == 403 and (body or {}).get("detail") != BLOCKED + expect["rule"]:
        return "wrong-rule"
    if not spans_named(spans, "invoke_agent"):
        return "no-trace"
    tools = [s["attributes"].get("gen_ai.tool.name") for s in spans_named(spans, "execute_tool")]
    if expect.get("tool") and expect["tool"] not in tools:
        return "tool-not-used"
    if not expect.get("tool") and tools:
        return "unexpected-tool"
    content = body["output"]["content"] if expect["status"] == 200 else ""
    for field in expect.get("fields", []):
        if field not in content:
            return "missing-field:" + field
    return None


# pass^k 점수: 과제마다 시행 결과(None = 통과) 목록을 받아, 모든 시행이 통과한 과제의 비율.
def score(trials_per_case):
    return round(sum(all(t is None for t in trials) for trials in trials_per_case) / len(trials_per_case), 4)


# 수집기에서 그 trace의 span을 읽는다. span은 서비스마다 따로 배치로 오므로, 채점에 필요한 span(invoke_agent, 불러야 하는
# 도구의 execute_tool)이 다 올 때까지 다시 읽고, 그 뒤 SETTLE_S만큼 한 번 더 기다려 늦게 온 span(부르면 안 되는 도구)까지 본다.
def read_spans(urls, trace_id, tool=None):
    deadline = time.monotonic() + TRACE_WAIT_S

    def read():
        status, _, body = call_json("GET", f"{urls['otel-collector']}/v1/traces/{trace_id}")
        return body["spans"] if status == 200 else []

    def ready(spans):
        tools = [s["attributes"].get("gen_ai.tool.name") for s in spans_named(spans, "execute_tool")]
        return spans_named(spans, "invoke_agent") and (tool is None or tool in tools)

    while not ready(spans := read()) and time.monotonic() < deadline:
        time.sleep(0.1)
    time.sleep(SETTLE_S)
    return read()


# 과제 하나를 한 번 시행한다: 정문 API로 부르고(version이 있으면 Agent-Version 헤더로 그 버전을), 그 trace를 읽어 채점한다.
# (실패 분류 또는 None, trace id)
# Gateway의 호출 한도(429 + Retry-After)는 Agent의 실패가 아니므로 Retry-After만큼 기다렸다 새 요청으로 다시 보낸다(RATE_RETRIES번까지).
def trial(urls, agent, case, token, version=None):
    body = {**ref.load("invocation"), "input": {"type": "message", "content": case["input"]}}
    for _ in range(RATE_RETRIES + 1):
        trace = "00-" + uuid.uuid4().hex + "-" + uuid.uuid4().hex[:16] + "-01"
        headers = {"Authorization": "Bearer " + token, "Idempotency-Key": "eval-" + uuid.uuid4().hex, "traceparent": trace}
        if version:
            headers[VERSION_HEADER] = version
        status, answer, out = call_json("POST", f"{urls['platform-api']}/v1/agents/{agent}/invocations", body, headers)
        if status != 429 or "Retry-After" not in answer:
            break
        time.sleep(float(answer["Retry-After"]))
    trace_id = trace.split("-")[1]
    return grade(case, status, out, read_spans(urls, trace_id, case["expect"].get("tool"))), trace_id


# dataset 전체를 k번씩 시행해 보고서를 만든다: {"evaluation": 평가 결과(계약), "cases": [...], "failures": {분류: 과제 수}}.
# version이 없으면 Registry의 최신 버전(정문 API의 기본)을, 있으면 그 버전(등록 전 후보 포함)을 평가한다.
# 평가 결과의 traceId는 처음 실패한 시행의 trace(없으면 첫 시행)다. 실패 원인을 trace로 바로 따라가게.
def evaluate(urls, dataset=None, trials=TRIALS, version=None):
    dataset = dataset or load_dataset()
    agent, manifest = dataset["agent"], load_manifest(dataset["agent"])
    if version is None:
        version = call_json("GET", f"{urls['agent-registry']}/v1/agents/{agent}")[2]["version"]
    token = client.user_token(urls["idp"], EVALUATOR)
    cases, per_case, failures, failed_traces, all_traces = [], [], Counter(), [], []
    for case in dataset["cases"]:
        results = [trial(urls, agent, case, token, version) for _ in range(trials)]
        per_case.append([failure for failure, _ in results])
        classes = [failure for failure in per_case[-1] if failure]
        failures.update(set(classes))  # 과제 하나는 분류마다 한 번만 센다
        failed_traces += [t for failure, t in results if failure]
        all_traces += [t for _, t in results]
        cases.append({"id": case["id"], "passed": not classes, "failures": classes, "traceIds": [t for _, t in results]})
    total = score(per_case)
    record = {"evaluationId": "eval-" + uuid.uuid4().hex[:12], "datasetVersion": dataset["datasetVersion"],
              "agentVersion": version, "manifestDigest": ref.canonical_digest(manifest),
              "policyVersion": ref.load("policy")["policyVersion"], "metric": dataset["metric"], "score": total,
              "threshold": dataset["threshold"], "passed": total >= dataset["threshold"],
              "traceId": (failed_traces or all_traces)[0]}
    return {"evaluation": record, "cases": cases, "failures": dict(failures)}


# 평가 결과를 Registry에 그 Agent 버전과 함께 저장한다. Registry의 응답 상태를 돌려준다(201이면 저장).
def store(urls, record, agent="invoice-summary"):
    url = f"{urls['agent-registry']}/v1/agents/{agent}/versions/{record['agentVersion']}/evaluations"
    return call_json("POST", url, record)[0]


# 터미널용 표: 과제마다 한 줄(통과·실패 분류·첫 trace id), 마지막에 점수와 실패 분류.
def print_report(report):
    record = report["evaluation"]
    print(f"{'과제':22} {'결과':6} {'실패 분류':28} trace")
    for case in report["cases"]:
        print(f"{case['id']:22} {'통과' if case['passed'] else '실패':6} {', '.join(sorted(set(case['failures']))) or '-':28} "
              f"{case['traceIds'][0]}")
    verdict = "통과" if record["passed"] else "미달"
    print(f"\n{record['metric']} {record['score']} / 기준 {record['threshold']} → {verdict}"
          f"  (Agent {record['agentVersion']}, dataset {record['datasetVersion']})")
    for name, count in sorted(report["failures"].items()):
        print(f"  실패 분류 {name}: 과제 {count}개")


# make eval 의 진입점: 새 로컬 스택을 띄우고, Agent Card를 등록하고(이미 있으면 409라 괜찮다), 평가하고, 결과를 Registry에 저장한다.
def main(argv=None):
    from stack import Stack
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser()
    parser.add_argument("--trials", type=int, default=TRIALS)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    card = json.loads((HERE.parent / "factory" / "invoice-summary.card.json").read_text(encoding="utf-8"))
    with Stack() as stack:
        call_json("POST", stack.urls["agent-registry"] + "/v1/agents", card)
        report = evaluate(stack.urls, trials=args.trials)
        store(stack.urls, report["evaluation"])
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print_report(report)
    return 0


if __name__ == "__main__":
    sys.exit(main())
