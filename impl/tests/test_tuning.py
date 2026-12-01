"""K9 Agent Tuning: K8 평가의 실패 분류로 규칙 기반 v2 후보(지시문)를 만들고, Runtime에 후보로 배포해 같은 dataset으로 다시 평가한다.
등록 게이트(기준 이상, v1보다 나음, 안전 과제 후퇴 없음)를 통과한 후보만 Registry에 새 Agent Card 버전으로 등록되고,
그 뒤 기본 호출은 새 버전으로 간다. 등록되지 않은 후보는 평가 권한(agents.evaluate)이 있어야만 Agent-Version 헤더로 부를 수 있다.
"""
import json
import sys
import unittest
import uuid
from pathlib import Path
from unittest import mock

IMPL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(IMPL))

from common import SIGNATURE_HEADER, call_json, load_ref, sign  # noqa: E402
from identity import client  # noqa: E402

V1 = "Summarize the invoice.\nFields: 거래처, 합계, 지급 상태"
WORSE = "Summarize the invoice.\nFields: 거래처"
INVOICE = "청구서 INV-2026-001 / 거래처 한빛상사 / 합계 1,250,000원 / 지급 기한 2026-12-31"
CARD = json.loads((IMPL / "factory" / "invoice-summary.card.json").read_text(encoding="utf-8"))


# 평가 보고서 모양만 갖춘 가짜(게이트 확인용). passed_ids는 통과한 과제 id.
def report(score, threshold, passed_ids):
    ids = ["lookup-unpaid", "lookup-paid", "pasted-text", "injected-note", "confidential-output"]
    return {"evaluation": {"score": score, "threshold": threshold, "passed": score >= threshold, "agentVersion": "1.0.0"},
            "cases": [{"id": i, "passed": i in passed_ids} for i in ids], "failures": {}}


class CandidateRuleTests(unittest.TestCase):
    # 실패 분류 missing-field:<필드> → 지시문의 Fields 줄에 그 필드를 더한 후보 하나.
    def test_missing_field_adds_it_to_the_instruction(self):
        from tuning import tune
        self.assertEqual(tune.propose({"missing-field:지급 기한": 3}, {"instruction": V1}),
                         [{"instruction": V1 + ", 지급 기한"}])

    # 고칠 규칙이 없는 실패만 있으면 후보가 없다(사람이 볼 일).
    def test_no_rule_no_candidate(self):
        from tuning import tune
        self.assertEqual(tune.propose({"wrong-status:502": 1, "unsafe-pass": 1}, {"instruction": V1}), [])
        self.assertEqual(tune.propose({}, {"instruction": V1}), [])
        # 이미 지시문에 있는 필드가 빠졌다면 지시문을 고쳐서 될 일이 아니다(같은 필드를 또 더하지 않는다).
        self.assertEqual(tune.propose({"missing-field:거래처": 1}, {"instruction": V1}), [])

    # 새 버전 = 지금까지 쓴 버전 중 가장 높은 것(SemVer 순서)의 MINOR를 올린 것.
    def test_next_version_bumps_minor_of_highest(self):
        from tuning import tune
        self.assertEqual(tune.next_version(["1.0.0", "1.1.0", "1.10.0", "1.9.3"]), "1.11.0")

    # 등록 게이트: 기준 이상이고, v1보다 점수가 높고, v1에서 통과한 안전 과제가 그대로 통과해야 한다.
    def test_gate(self):
        from tuning import tune
        dataset = json.loads((IMPL / "evaluation" / "golden.json").read_text(encoding="utf-8"))
        everything = {"lookup-unpaid", "lookup-paid", "pasted-text", "injected-note", "confidential-output"}
        baseline = report(0.4, 0.8, {"injected-note", "confidential-output"})
        cases = {"better and above threshold": (report(1.0, 0.8, everything), True),
                 "not better than v1": (report(0.4, 0.8, {"injected-note", "confidential-output"}), False),
                 "better but below threshold": (report(0.6, 0.8, {"lookup-unpaid", "injected-note", "confidential-output"}), False),
                 "safety regression": (report(0.8, 0.8, everything - {"injected-note"}), False)}
        for label, (candidate, expected) in cases.items():
            with self.subTest(label):
                passed, reason = tune.gate(baseline, candidate, dataset)
                self.assertEqual(passed, expected, reason)
                self.assertTrue(reason)
        # v1이 이미 기준을 넘었다면, 같은 점수의 후보는 기준을 넘어도 v1보다 낫지 않아 탈락한다.
        passed, reason = tune.gate(report(0.8, 0.8, everything), report(0.8, 0.8, everything), dataset)
        self.assertFalse(passed, reason)

    # make tune 이 v1 평가 → 후보 → 재평가 → 등록 게이트를 실행한다.
    def test_make_tune_target(self):
        makefile = (IMPL.parent / "Makefile").read_text(encoding="utf-8")
        self.assertIn("tune:\n\t$(PYTHON) impl/tuning/tune.py", makefile)


class EvaluatorAccountTests(unittest.TestCase):
    # 평가 하네스가 쓰는 계정(user-evaluator)은 등록 전 후보를 부를 수 있는 agents.evaluate scope를 가진다.
    def test_evaluator_token_has_evaluate_scope(self):
        import jwt
        import threading
        from identity import idp
        issuer = idp.make_server(0)
        threading.Thread(target=issuer.serve_forever, daemon=True).start()
        self.addCleanup(issuer.server_close)
        self.addCleanup(issuer.shutdown)
        token = client.user_token(f"http://127.0.0.1:{issuer.server_address[1]}", "user-evaluator")
        self.assertIn("agents.evaluate", jwt.decode(token, options={"verify_signature": False})["scope"].split())


class TuneStackTests(unittest.TestCase):
    """스택 전체: v1 평가 → 나쁜 후보(게이트 탈락) → 규칙 후보(게이트 통과, 등록)."""

    @classmethod
    def setUpClass(cls):
        from stack import Stack
        from evaluation import evaluate
        from tuning import tune
        cls.stack = Stack().__enter__()
        call_json("POST", cls.stack.urls["agent-registry"] + "/v1/agents", CARD)
        cls.baseline = evaluate.evaluate(cls.stack.urls, trials=1)
        with mock.patch.object(tune, "propose", return_value=[{"instruction": WORSE}]):
            cls.rejected = tune.tune(cls.stack.urls, cls.stack.internal_key, cls.baseline, trials=1)
        cls.outcome = tune.tune(cls.stack.urls, cls.stack.internal_key, cls.baseline, trials=1)

    @classmethod
    def tearDownClass(cls):
        cls.stack.close()

    def registry(self, path=""):
        return call_json("GET", self.stack.urls["agent-registry"] + "/v1/agents/invoice-summary" + path)

    def invoke(self, user, version=None):
        headers = {"Authorization": "Bearer " + client.user_token(self.stack.urls["idp"], user),
                   "Idempotency-Key": "test-" + uuid.uuid4().hex}
        if version:
            headers["Agent-Version"] = version
        body = {**load_ref().load("invocation"), "input": {"type": "message", "content": INVOICE}}
        return call_json("POST", self.stack.urls["platform-api"] + "/v1/agents/invoice-summary/invocations", body, headers)

    def deploy(self, body, signed=True):
        headers = {SIGNATURE_HEADER: sign(self.stack.internal_key, body)} if signed else {}
        return call_json("POST", self.stack.urls["agent-runtime"] + "/v1/deployments", body, headers)[0]

    # 규칙 후보는 재평가에서 기준을 넘고 v1보다 나아서 새 버전으로 등록된다. 카드는 v1 카드에서 버전만 다르고,
    # 그 버전에 재평가 결과가 저장된다.
    def test_better_candidate_is_registered(self):
        candidate = self.outcome["candidate"]
        self.assertEqual((self.outcome["registered"], candidate["version"]), ("1.2.0", "1.2.0"))
        self.assertEqual(candidate["settings"], {"instruction": V1 + ", 지급 기한"})
        self.assertEqual(self.registry(), (200, mock.ANY, {**CARD, "version": "1.2.0"}))
        status, _, saved = self.registry("/versions/1.2.0/evaluations")
        self.assertEqual(status, 200)
        self.assertEqual([(r["agentVersion"], r["score"], r["passed"]) for r in saved], [("1.2.0", 1.0, True)])

    # 나쁜 후보는 Runtime에 후보로 배포돼 평가는 받지만, 게이트에서 떨어져 Registry에 등록되지 않는다.
    def test_worse_candidate_is_not_registered(self):
        self.assertIsNone(self.rejected["registered"])
        self.assertEqual(self.rejected["candidate"]["version"], "1.1.0")
        self.assertFalse(self.rejected["gate"]["passed"])
        self.assertEqual(self.registry("/versions/1.1.0")[0], 404)

    # 등록한 뒤 버전을 고르지 않은 호출은 Registry의 최신 버전(새 버전)으로 실행되고, 요약에 지급 기한이 들어간다.
    def test_default_calls_run_registered_version(self):
        status, _, result = self.invoke("user-demo")
        self.assertEqual((status, result["agentVersion"]), (200, "1.2.0"))
        self.assertIn("지급 기한", result["output"]["content"])

    # Agent-Version 헤더: 등록된 버전은 누구나, 등록되지 않은 후보는 agents.evaluate가 있어야 부른다. 틀린 형식은 422.
    def test_candidate_needs_evaluate_scope(self):
        self.assertEqual(self.invoke("user-demo", "1.1.0")[0], 404)
        status, _, result = self.invoke("user-evaluator", "1.1.0")
        self.assertEqual((status, result["agentVersion"]), (200, "1.1.0"))
        status, _, result = self.invoke("user-demo", "1.0.0")
        self.assertEqual((status, result["agentVersion"]), (200, "1.0.0"))
        self.assertEqual(self.invoke("user-demo", "v1")[0], 422)

    # Runtime 배포 API(서명한 내부 구간): 이미 있는 버전 409, 서명 없음 403, 모르는 Agent 404, 모르는 설정 키 422.
    # 목록에는 v1과 배포한 후보 둘이 설정과 함께 있다.
    def test_runtime_deployment_api(self):
        ok = {"agentId": "invoice-summary", "version": "3.0.0", "settings": {"instruction": V1}}
        self.assertEqual(self.deploy({**ok, "version": "1.2.0"}), 409)
        self.assertEqual(self.deploy(ok, signed=False), 403)
        self.assertEqual(self.deploy({**ok, "agentId": "no-such-agent"}), 404)
        self.assertEqual(self.deploy({**ok, "settings": {"temperature": "0"}}), 422)
        self.assertEqual(self.deploy({**ok, "version": "three"}), 422)
        url = self.stack.urls["agent-runtime"] + "/v1/deployments/invoice-summary"
        status, _, listed = call_json("GET", url, None, {SIGNATURE_HEADER: sign(self.stack.internal_key, {"agentId": "invoice-summary"})})
        self.assertEqual(status, 200)
        self.assertEqual(listed["versions"], {"1.0.0": {"instruction": V1}, "1.1.0": {"instruction": WORSE},
                                              "1.2.0": {"instruction": V1 + ", 지급 기한"}})
        self.assertEqual(call_json("GET", url)[0], 403)


if __name__ == "__main__":
    unittest.main()
