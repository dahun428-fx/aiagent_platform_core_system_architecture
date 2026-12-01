"""K4 Agent Runtime: Agent 코드는 정문 API와 다른 프로세스(Runtime)에서 실행되고, 실행마다 A2A 1.0 Task 상태가 PostgreSQL에 기록된다.

Runtime은 정문 API만 부를 수 있다(내부 서명). 테스트는 정문 대신 서명한 요청을 Runtime에 직접 보낸다.
"""
import json
import sys
import threading
import unittest
import uuid
from pathlib import Path

IMPL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(IMPL))
sys.path.insert(0, str(IMPL / "scenarios"))

from common import SIGNATURE_HEADER, call_json, load_ref, sign  # noqa: E402
import run  # noqa: E402
from stack import Stack  # noqa: E402

STATES = ["TASK_STATE_SUBMITTED", "TASK_STATE_WORKING"]  # 실행이 끝나기 전까지 거치는 A2A 1.0 TaskState


# A2A 1.0 Task로 맞는지 공식 SDK(a2a-sdk)의 Task 타입으로 확인한다. 사양에 없는 필드가 있으면 ParseError.
def parse_task(task):
    from a2a.types import Task
    from google.protobuf.json_format import ParseDict
    return ParseDict(task, Task())


class AgentRuntimeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.stack = Stack().__enter__()

    @classmethod
    def tearDownClass(cls):
        cls.stack.close()

    # 정문 API가 Runtime에 넘기는 실행 요청(runtime envelope)과 같은 모양. agent-demo를 예제 신원·정책으로 부른다.
    def envelope(self, agent="agent-demo"):
        ref = load_ref()
        manifest = json.loads((ref.BUILTIN_AGENTS / "agent-demo" / "agent-manifest.json").read_text(encoding="utf-8"))
        identity = {**ref.load("identity"), "agentId": agent}
        return {"invocationId": "inv-" + uuid.uuid4().hex, "agentId": agent, "agentVersion": manifest["metadata"]["version"],
                "request": ref.load("invocation"), "identity": identity, "policy": ref.load("policy"),
                "traceparent": run.new_traceparent()}

    # 정문 API처럼 서명해서 실행을 요청한다. signature로 서명을 바꿔 보낼 수 있다(None이면 서명 없음).
    def execute(self, envelope, url=None, signature="sign"):
        body = {"envelope": envelope, "requestKey": "test-" + uuid.uuid4().hex}
        headers = {"traceparent": envelope["traceparent"]}
        if signature == "sign":
            headers[SIGNATURE_HEADER] = sign(self.stack.internal_key, body)
        elif signature:
            headers[SIGNATURE_HEADER] = signature
        return call_json("POST", (url or self.stack.urls["agent-runtime"]) + "/v1/executions", body, headers)

    # 기록된 Task를 읽는다. 읽기도 내부 서명이 있어야 한다.
    def task(self, task_id, url=None, signed=True):
        headers = {SIGNATURE_HEADER: sign(self.stack.internal_key, {"taskId": task_id})} if signed else {}
        return call_json("GET", (url or self.stack.urls["agent-runtime"]) + "/v1/tasks/" + task_id, None, headers)

    # 테스트 안에서 Runtime을 하나 더 띄운다. Gateway 주소를 바꿔 고장을 심을 때 쓴다.
    def own_runtime(self, gateway_url):
        from runtime import runtime
        server = runtime.make_server(gateway_url, self.stack.urls["tool-route"], self.stack.internal_key,
                                     self.stack.database_url)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_address[1]}"

    # 성공한 실행: 결과를 돌려주고, Task는 A2A 1.0 모양으로 SUBMITTED → WORKING → COMPLETED를 거쳐 기록되며,
    # Agent의 출력이 artifact로 남는다.
    def test_completed_task_is_recorded_in_a2a_form(self):
        envelope = self.envelope()
        status, _, result = self.execute(envelope)
        self.assertEqual((status, result["status"], result["invocationId"]), (200, "succeeded", envelope["invocationId"]))
        status, _, task = self.task(envelope["invocationId"])
        self.assertEqual(status, 200)
        parse_task(task)
        self.assertEqual((task["id"], task["status"]["state"]), (envelope["invocationId"], "TASK_STATE_COMPLETED"))
        self.assertEqual(task["metadata"]["stateHistory"], STATES + ["TASK_STATE_COMPLETED"])
        self.assertEqual(task["artifacts"][0]["parts"][0]["data"], result["output"])
        self.assertEqual((task["metadata"]["agentId"], task["metadata"]["traceparent"]), ("agent-demo", envelope["traceparent"]))

    # 실패한 실행: Gateway에 닿지 않으면 503을 그대로 돌려주고, Task는 FAILED로 끝나며 오류 코드가 남는다.
    def test_failed_execution_records_failed_task(self):
        url = self.own_runtime("http://127.0.0.1:9")
        envelope = self.envelope()
        status, _, problem = self.execute(envelope, url)
        self.assertEqual((status, problem["code"]), (503, "UPSTREAM_UNAVAILABLE"))
        task = self.task(envelope["invocationId"], url)[2]
        parse_task(task)
        self.assertEqual(task["status"]["state"], "TASK_STATE_FAILED")
        self.assertEqual(task["metadata"]["stateHistory"], STATES + ["TASK_STATE_FAILED"])
        self.assertEqual(task["metadata"]["error"], {"status": 503, "code": "UPSTREAM_UNAVAILABLE"})

    # 서명이 없거나 틀린 실행 요청은 정문 API가 보낸 것이 아니므로 403이고, Agent를 실행하지도 Task를 남기지도 않는다.
    def test_unsigned_execution_is_rejected(self):
        for label, signature in (("missing", None), ("wrong", "0" * 64)):
            with self.subTest(label):
                envelope = self.envelope()
                status, _, problem = self.execute(envelope, signature=signature)
                self.assertEqual((status, problem["code"], problem["detail"]),
                                 (403, "FORBIDDEN", "Internal signature missing or invalid"))
                self.assertEqual(self.task(envelope["invocationId"])[0], 404)

    # 앱의 Idempotency-Key(requestKey)가 없으면 도구 호출 키를 만들 수 없으므로 422이고 Task를 남기지 않는다.
    def test_missing_request_key_is_rejected(self):
        envelope = self.envelope()
        body = {"envelope": envelope}
        status, _, problem = call_json("POST", self.stack.urls["agent-runtime"] + "/v1/executions", body,
                                       {SIGNATURE_HEADER: sign(self.stack.internal_key, body)})
        self.assertEqual((status, problem["code"]), (422, "VALIDATION_ERROR"))
        self.assertEqual(self.task(envelope["invocationId"])[0], 404)

    # Task 읽기도 서명이 없으면 403(실행 기록에는 사용자 입력과 출력이 있다).
    def test_task_lookup_requires_signature(self):
        envelope = self.envelope()
        self.execute(envelope)
        self.assertEqual(self.task(envelope["invocationId"], signed=False)[0], 403)

    # Runtime에 배포되지 않은 Agent는 404이고 Task를 남기지 않는다.
    def test_unknown_agent_is_404(self):
        envelope = self.envelope("no-such-agent")
        status, _, problem = self.execute(envelope)
        self.assertEqual((status, problem["code"]), (404, "NOT_FOUND"))
        self.assertEqual(self.task(envelope["invocationId"])[0], 404)

    # Task 상태는 Runtime 메모리가 아니라 DB에 있으므로, Runtime을 다시 띄워도 그대로 읽힌다.
    def test_task_survives_runtime_restart(self):
        envelope = self.envelope()
        self.execute(envelope)
        self.stack.restart("agent-runtime")
        status, _, task = self.task(envelope["invocationId"])
        self.assertEqual((status, task["status"]["state"]), (200, "TASK_STATE_COMPLETED"))


if __name__ == "__main__":
    unittest.main()
