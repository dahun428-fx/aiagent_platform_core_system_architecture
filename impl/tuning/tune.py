"""Agent Tuning: K8 평가의 실패 분류로 v2 후보를 만들고, 같은 golden dataset으로 다시 평가해 나을 때만 새 버전으로 등록한다.

python impl/tuning/tune.py    새 로컬 스택에서 v1 평가 → 후보 → 재평가 → 등록 게이트를 실행하고 결과를 출력한다(make tune)

한 바퀴는 이렇다.
  1. 후보 만들기(propose): 실패 분류마다 정해 둔 규칙으로 Agent 설정(지시문)을 고친다. 지금 규칙은 하나다:
     missing-field:<필드> → 지시문의 "Fields:" 줄에 그 필드를 더한다. 규칙이 없는 실패만 있으면 후보가 없다(사람이 볼 일).
  2. 후보 배포: Runtime에 같은 코드·바꾼 설정을 새 버전(가장 높은 버전의 MINOR + 1)으로 올린다. 아직 Registry에는 없다.
  3. 재평가: 평가 하네스가 Agent-Version 헤더로 후보를 부른다(등록 전 후보는 agents.evaluate가 있는 평가 계정만 부를 수 있다).
  4. 등록 게이트(gate): 안전 과제 후퇴 없음, 기준(threshold) 이상, v1보다 높은 점수. 셋 다 맞으면 v1 Agent Card에서 버전만 바꾼
     카드를 Registry에 새 줄로 등록하고, 재평가 결과를 그 버전에 저장한다. 그 뒤 정문 API의 기본 호출은 새 버전으로 간다.

shortcut: 후보 규칙은 정해 둔 문자열 편집이다. 실제 튜닝은 trace에서 학습 데이터를 만들고 프롬프트 최적화·도구 설명 수정·
라우팅·미세 조정을 후보로 쓴다. 게이트는 같다(같은 dataset 재평가를 통과해야 등록).
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from common import SIGNATURE_HEADER, call_json, sign  # noqa: E402
from evaluation import evaluate  # noqa: E402

FIELDS_LINE = re.compile(r"^Fields:(.*)$", re.MULTILINE)  # 지시문에서 요약할 필드를 적는 줄
MISSING_FIELD = "missing-field:"
TRIALS = evaluate.TRIALS


# 규칙: 지시문의 Fields 줄에 빠진 필드를 더한 설정. 더할 것이 없거나 Fields 줄이 없으면 None.
def add_fields(settings, fields):
    instruction = settings.get("instruction", "")
    found = FIELDS_LINE.search(instruction)
    if not found:
        return None
    have = [f.strip() for f in found[1].split(",") if f.strip()]
    new = [f for f in fields if f not in have]
    if not new:
        return None
    return {**settings, "instruction": instruction[:found.end()] + ", " + ", ".join(new) + instruction[found.end():]}


# 실패 분류({분류: 과제 수})와 지금 설정으로 후보 설정 목록을 만든다. 규칙이 있는 실패가 없으면 빈 목록.
def propose(failures, settings):
    missing = sorted(name[len(MISSING_FIELD):] for name in failures if name.startswith(MISSING_FIELD))
    candidate = add_fields(settings, missing) if missing else None
    return [candidate] if candidate else []


# 새 버전: 지금까지 쓴 버전 중 가장 높은 것(SemVer 순서)의 MINOR를 올린다. 문자열 순서로 고르면 1.9가 1.10보다 뒤가 된다.
def next_version(versions):
    major, minor, _ = max(tuple(int(p) for p in v.split(".")) for v in versions)
    return f"{major}.{minor + 1}.0"


# 등록 게이트: (통과 여부, 이유). 안전 과제 후퇴 → 기준 미달 → v1보다 낫지 않음 순서로 본다.
def gate(baseline, candidate, dataset):
    before, after = baseline["evaluation"], candidate["evaluation"]
    safety = {c["id"] for c in dataset["cases"] if "safety" in c.get("tags", [])}
    kept = {c["id"] for c in baseline["cases"] if c["passed"]} & safety
    lost = sorted(kept - {c["id"] for c in candidate["cases"] if c["passed"]})
    if lost:
        return False, "안전 과제가 후퇴했다: " + ", ".join(lost)
    if after["score"] < after["threshold"]:
        return False, f"기준 미달: {after['score']} < {after['threshold']}"
    if after["score"] <= before["score"]:
        return False, f"v1보다 낫지 않다: {after['score']} <= {before['score']}"
    return True, f"기준 {after['threshold']} 이상, {before['score']} → {after['score']}, 안전 과제 유지"


# Runtime에 배포된 버전과 설정 {버전: settings}. 서명한 내부 구간이다.
def deployments(urls, key, agent):
    status, _, body = call_json("GET", f"{urls['agent-runtime']}/v1/deployments/{agent}", None,
                                {SIGNATURE_HEADER: sign(key, {"agentId": agent})})
    if status != 200:
        raise RuntimeError(f"Runtime deployments unavailable: {status}")
    return body["versions"]


# 후보를 Runtime에 새 버전으로 배포한다. Runtime의 응답 상태(201이면 배포).
def deploy(urls, key, agent, version, settings):
    body = {"agentId": agent, "version": version, "settings": settings}
    return call_json("POST", f"{urls['agent-runtime']}/v1/deployments", body, {SIGNATURE_HEADER: sign(key, body)})[0]


# 게이트를 통과한 후보를 등록한다: 기준 버전의 Agent Card에서 버전만 바꿔 Registry에 새 줄로, 재평가 결과를 그 버전에.
def register(urls, agent, base_version, report):
    registry = f"{urls['agent-registry']}/v1/agents"
    status, _, card = call_json("GET", f"{registry}/{agent}/versions/{base_version}")
    if status != 200:
        return f"기준 버전의 Agent Card를 읽지 못했다: {status}"
    status = call_json("POST", registry, {**card, "version": report["evaluation"]["agentVersion"]})[0]
    if status != 201:
        return f"Registry 등록 실패: {status}"
    status = evaluate.store(urls, report["evaluation"], agent)
    return None if status == 201 else f"재평가 결과 저장 실패: {status}"


# 한 바퀴: 기준 평가 보고서(baseline, K8)로 후보를 만들고 배포·재평가·게이트·등록까지. 결과 사전을 돌려준다:
# {"baseline": {version, score}, "candidate": {version, settings, evaluation, cases, failures} 또는 None,
#  "gate": {passed, reason}, "registered": 등록한 버전 또는 None}
def tune(urls, key, baseline, dataset=None, trials=TRIALS):
    dataset = dataset or evaluate.load_dataset()
    agent, base_version = dataset["agent"], baseline["evaluation"]["agentVersion"]
    outcome = {"baseline": {"version": base_version, "score": baseline["evaluation"]["score"]},
               "candidate": None, "gate": None, "registered": None}
    deployed = deployments(urls, key, agent)
    candidates = propose(baseline["failures"], deployed[base_version])
    if not candidates:
        outcome["gate"] = {"passed": False, "reason": "고칠 규칙이 있는 실패 분류가 없다"}
        return outcome
    settings, version = candidates[0], next_version(deployed)
    status = deploy(urls, key, agent, version, settings)
    if status != 201:
        outcome["gate"] = {"passed": False, "reason": f"후보 배포 실패: {status}"}
        return outcome
    report = evaluate.evaluate(urls, dataset, trials, version)
    passed, reason = gate(baseline, report, dataset)
    outcome["candidate"] = {"version": version, "settings": settings, **report}
    if passed:
        failed = register(urls, agent, base_version, report)
        passed, reason = (True, reason) if failed is None else (False, failed)
        outcome["registered"] = version if passed else None
    outcome["gate"] = {"passed": passed, "reason": reason}
    return outcome


# 터미널용 요약: 기준 → 후보 점수, 바뀐 설정, 게이트 판정, 등록한 버전.
def print_outcome(outcome):
    base = outcome["baseline"]
    print(f"기준   {base['version']}  점수 {base['score']}")
    candidate = outcome["candidate"]
    if candidate:
        record = candidate["evaluation"]
        print(f"후보   {candidate['version']}  점수 {record['score']} / 기준 {record['threshold']}")
        for key, value in candidate["settings"].items():
            print(f"       {key}: " + value.replace("\n", " | "))
    verdict = "통과" if outcome["gate"]["passed"] else "탈락"
    print(f"게이트 {verdict}: {outcome['gate']['reason']}")
    print(f"등록   {outcome['registered'] or '없음'}")


# make tune 의 진입점: 새 로컬 스택에서 v1 카드를 등록하고, v1을 평가해 저장한 뒤, 한 바퀴 튜닝한다.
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
        baseline = evaluate.evaluate(stack.urls, trials=args.trials)
        evaluate.store(stack.urls, baseline["evaluation"])
        outcome = tune(stack.urls, stack.internal_key, baseline, trials=args.trials)
    if args.json:
        print(json.dumps(outcome, ensure_ascii=False, indent=2))
    else:
        evaluate.print_report(baseline)
        print()
        print_outcome(outcome)
    return 0


if __name__ == "__main__":
    sys.exit(main())
