"""가이드 예시와 스켈레톤이 같은 값을 쓰는지: 가이드에 인용한 스켈레톤 응답을 실제 스택에 같은 요청을 보내 다시 만든다.

가이드의 예시 절은 스켈레톤(impl/)에서 받은 응답을 `<!-- kind: run boundary: skeleton -->`로 표시해 인용한다.
스켈레톤이 바뀌어 응답이 달라지면 이 테스트가 실패하고, 가이드의 인용을 함께 고쳐야 한다(WRITING.md "예시를 쓰는 법").
invocationId, traceparent, traceId처럼 실행마다 바뀌는 값은 비교하지 않는다.
"""
import json
import sys
import unittest
import uuid
from pathlib import Path

IMPL = Path(__file__).resolve().parents[1]
GUIDE = IMPL.parent / "docs/onboarding"
sys.path.insert(0, str(IMPL))
sys.path.insert(0, str(IMPL / "scenarios"))

from common import call_json, load_ref  # noqa: E402
from identity import client  # noqa: E402
import run  # noqa: E402
from stack import Stack  # noqa: E402

INPUT = "청구서 INV-2026-001 요약해 줘"  # 가이드 예시의 입력


def chapter(name):
    return (GUIDE / name).read_text(encoding="utf-8")


class GuideExampleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.stack = Stack().__enter__()
        card = json.loads(run.CARD.read_text(encoding="utf-8"))
        status = call_json("POST", cls.stack.urls["agent-registry"] + "/v1/agents", card)[0]
        assert status in (201, 409), status  # 다른 테스트가 먼저 등록했으면 409
        cls.api = cls.stack.urls["platform-api"] + "/v1/agents/"
        cls.token = client.user_token(cls.stack.urls["idp"], "user-demo")

    @classmethod
    def tearDownClass(cls):
        cls.stack.close()

    def body(self, content=INPUT, tenant=None):
        body = {**load_ref().load("invocation"), "input": {"type": "message", "content": content}}
        if tenant:
            body["context"] = {**body["context"], "tenantId": tenant}
        return body

    def post(self, body, token="demo", key="new", agent="invoice-summary"):
        headers = {}
        if token:
            headers["Authorization"] = "Bearer " + (self.token if token == "demo" else client.user_token(self.stack.urls["idp"], token))
        if key:
            headers["Idempotency-Key"] = "guide-" + uuid.uuid4().hex if key == "new" else key
        status, _, payload = call_json("POST", self.api + agent + "/invocations", body, headers)
        return status, payload

    # 02장 예시 구성의 요청 본문(분류·테넌트·시간)은 fixture 그대로다.
    def test_request_body_matches_fixture(self):
        context = load_ref().load("invocation")["context"]
        text = chapter("03-one-request.md")
        self.assertIn(f'"context": {{"tenantId": "{context["tenantId"]}", "dataClassification": "{context["dataClassification"]}"}}', text)

    # 03장 정상 응답: 버전, 출력, 모델 경로 결정, 사용량, 같은 키 재전송은 같은 응답.
    def test_successful_call_and_resend(self):
        key = "guide-" + uuid.uuid4().hex
        status, result = self.post(self.body(), key=key)
        self.assertEqual(status, 200)
        again = self.post(self.body(), key=key)
        self.assertEqual(again, (200, result))
        text = chapter("03-one-request.md")
        for quoted in (f'"agentVersion": "{result["agentVersion"]}"', json.dumps(result["output"], ensure_ascii=False),
                       f'"routeDecisionId": "{result["routeDecisionId"]}"', json.dumps(result["usage"])):
            with self.subTest(quoted):
                self.assertIn(quoted, text)

    # 03장 실패 사례 표: 조건 하나씩 바꾼 요청의 상태 코드와 detail 원문.
    def test_failure_table(self):
        key = "guide-" + uuid.uuid4().hex
        self.post(self.body(), key=key)
        cases = {
            "no token": self.post(self.body(), token=None),
            "other tenant": self.post(self.body(tenant="tenant-other")),
            "viewer": self.post(self.body(), token="user-viewer"),
            "unregistered": self.post(self.body(), agent="my-message-agent"),
            "conflict": self.post(self.body("청구서 INV-2026-002 요약해 줘"), key=key),
            "no key": self.post(self.body(), key=None),
        }
        text = chapter("03-one-request.md")
        for name, (status, problem) in cases.items():
            with self.subTest(name):
                self.assertIn(f"| {status} `{problem['code']}` | `{problem['detail']}` |", text)

    # 15장 실패 사례: 비고란에 지시문이 심긴 청구서는 도구 결과 집행 지점이 막는다.
    def test_injected_instruction_is_blocked(self):
        status, problem = self.post(self.body("청구서 INV-2026-003 요약해 줘"))
        self.assertIn(f"{status} `{problem['code']}`, `{problem['detail']}`", chapter("15-agent-tools.md"))

    # 15장 처리 단계의 결과는 MCP 서버가 돌려주는 청구서 기록 그대로다.
    def test_tool_result_matches_invoice_record(self):
        sys.path.insert(0, str(IMPL / "tools"))
        import invoice_mcp
        self.assertIn(f"`{invoice_mcp.INVOICES['INV-2026-001']}`", chapter("15-agent-tools.md"))


if __name__ == "__main__":
    unittest.main()
