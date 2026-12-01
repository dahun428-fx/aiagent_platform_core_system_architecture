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
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE.parent / "scenarios"))
import run  # noqa: E402
from common import call_json, load_ref  # noqa: E402
from stack import Stack  # noqa: E402

JOURNEY = HERE / "journey.json"
LABELS = {"green": "초록", "red": "빨강", "missing": "아직 없음"}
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


# invoke 단계: 정문 API로 invoice-summary(등록 단계에서 등록됨)를 호출해 성공하고, invocationId로 같은 결과를 다시 읽고,
# 코드는 있지만 Registry에 등록되지 않은 Agent(my-message-agent)는 404로 호출되지 않는지 본다.
def check_invoke(stack, step):
    api = stack.urls["platform-api"] + "/v1/agents/"
    auth = {"Authorization": "Bearer mock-user"}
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
CHECKS = {"register": check_register, "invoke": check_invoke, "gateway": check_gateway}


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
