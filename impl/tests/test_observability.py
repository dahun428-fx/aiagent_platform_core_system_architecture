"""K7 Agent Observability: 서비스마다 OTel SDK로 만든 span이 OTLP/HTTP로 로컬 수집기에 모이고, 호출 하나가 trace 하나로 보인다.

span 이름과 속성은 OpenTelemetry GenAI 시맨틱 규약(invoke_agent, execute_tool, chat, gen_ai.*)을 따른다.
앞 클래스는 수집기만 띄워 OTLP를 받고 trace를 돌려주는지 보고, 뒤 클래스는 스택 전체에서 trace 트리를 본다.
"""
import json
import sys
import threading
import time
import unittest
import uuid
from pathlib import Path

IMPL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(IMPL))
sys.path.insert(0, str(IMPL / "scenarios"))

from common import call_json, load_ref  # noqa: E402
from identity import client  # noqa: E402
import run  # noqa: E402

INVOICE = "청구서 INV-2026-001 / 거래처 한빛상사 / 합계 1,250,000원 / 지급 기한 2026-12-31"


# 수집기에서 trace 하나를 읽는다. span이 BatchSpanProcessor로 조금 늦게 오므로, ready(spans)가 참이 될 때까지 최대 5초 다시 읽는다.
def wait_trace(collector, trace_id, ready):
    deadline = time.monotonic() + 5
    while True:
        status, _, body = call_json("GET", f"{collector}/v1/traces/{trace_id}")
        spans = body["spans"] if status == 200 else []
        if ready(spans) or time.monotonic() > deadline:
            return spans
        time.sleep(0.1)


# 이름이 name인(또는 name으로 시작하는) span 하나
def find(spans, name):
    matches = [s for s in spans if s["name"] == name or s["name"].startswith(name + " ")]
    return matches[0] if matches else None


class CollectorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from observability import collector
        cls.server = collector.make_server(0)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.url = f"http://127.0.0.1:{cls.server.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    # 공식 OTel SDK의 OTLP/HTTP exporter로 보낸 span 두 개(부모·자식)를 trace id로 읽으면 부모 관계와 service.name이 그대로다.
    def test_otlp_spans_are_stored_by_trace(self):
        import requests
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import SimpleSpanProcessor
        session = requests.Session()
        session.trust_env = False
        provider = TracerProvider(resource=Resource.create({"service.name": "unit-test"}))
        provider.add_span_processor(SimpleSpanProcessor(OTLPSpanExporter(endpoint=self.url + "/v1/traces", session=session)))
        tracer = provider.get_tracer("test")
        with tracer.start_as_current_span("invoke_agent demo", attributes={"gen_ai.operation.name": "invoke_agent"}) as parent:
            with tracer.start_as_current_span("chat stub"):
                pass
        trace_id = format(parent.get_span_context().trace_id, "032x")
        status, _, body = call_json("GET", f"{self.url}/v1/traces/{trace_id}")
        self.assertEqual(status, 200)
        spans = {s["name"]: s for s in body["spans"]}
        self.assertEqual(set(spans), {"invoke_agent demo", "chat stub"})
        self.assertEqual(spans["chat stub"]["parentSpanId"], spans["invoke_agent demo"]["spanId"])
        self.assertEqual(spans["invoke_agent demo"]["service"], "unit-test")
        self.assertEqual(spans["invoke_agent demo"]["attributes"]["gen_ai.operation.name"], "invoke_agent")
        provider.shutdown()

    # 없는 trace는 404, OTLP가 아닌 본문은 400.
    def test_unknown_trace_and_bad_body(self):
        self.assertEqual(call_json("GET", f"{self.url}/v1/traces/{'0' * 31}1")[0], 404)
        status = call_json("POST", self.url + "/v1/traces", None, {"Content-Type": "application/x-protobuf"})[0]
        self.assertEqual(status, 400)


class TraceTreeTests(unittest.TestCase):
    """스택 전체: 정문 → Runtime → 모델·도구 경로 → MCP 서버 · Guardrails. 모든 서비스의 span이 같은 trace 하나에 모인다."""

    @classmethod
    def setUpClass(cls):
        from stack import Stack
        cls.stack = Stack().__enter__()
        card = json.loads((IMPL / "factory" / "invoice-summary.card.json").read_text(encoding="utf-8"))
        call_json("POST", cls.stack.urls["agent-registry"] + "/v1/agents", card)  # 이미 있으면 409라 괜찮다

    @classmethod
    def tearDownClass(cls):
        cls.stack.close()

    # 정문 API로 invoice-summary를 부르고 그 trace의 span들을 읽는다. (상태, span 목록, 앱이 보낸 traceparent)
    def invoke(self, content, ready):
        trace = run.new_traceparent()
        auth = {"Authorization": "Bearer " + client.user_token(self.stack.urls["idp"], "user-demo")}
        body = {**load_ref().load("invocation"), "input": {"type": "message", "content": content}}
        status = call_json("POST", self.stack.urls["platform-api"] + "/v1/agents/invoice-summary/invocations", body,
                           {**auth, "Idempotency-Key": "test-" + uuid.uuid4().hex, "traceparent": trace})[0]
        return status, wait_trace(self.stack.urls["otel-collector"], trace.split("-")[1], ready), trace

    # 호출 하나가 trace 하나: 정문 span의 부모는 앱이 보낸 span이고, 그 아래로 invoke_agent → (execute_tool → MCP tools/call, chat)이 이어진다.
    def test_one_invocation_is_one_trace_tree(self):
        status, spans, trace = self.invoke(INVOICE, lambda s: find(s, "tools/call") and find(s, "chat") and find(s, "invoke_agent")
                                              and find(s, "POST"))  # 정문 span은 맨 마지막에 끝나 늦게 온다
        self.assertEqual(status, 200)
        by_id = {s["spanId"]: s for s in spans}
        front, agent = find(spans, "POST"), find(spans, "invoke_agent")
        tool, chat, mcp = find(spans, "execute_tool"), find(spans, "chat"), find(spans, "tools/call")
        self.assertEqual(front["parentSpanId"], trace.split("-")[2])  # 앱이 보낸 traceparent의 span
        self.assertEqual(agent["parentSpanId"], front["spanId"])
        self.assertEqual(tool["parentSpanId"], agent["spanId"])
        self.assertEqual(chat["parentSpanId"], agent["spanId"])
        # MCP 서버 span은 도구 경로 span 아래(SDK의 클라이언트 span을 거쳐)에 붙는다
        ancestors, node = [], mcp
        while node["parentSpanId"] in by_id:
            node = by_id[node["parentSpanId"]]
            ancestors.append(node["spanId"])
        self.assertIn(tool["spanId"], ancestors)
        self.assertEqual({s["service"] for s in spans} >= {"platform-api", "agent-runtime", "model-route", "tool-route",
                                                             "invoice-mcp", "guardrails"}, True, {s["service"] for s in spans})

    # GenAI 시맨틱 규약 속성: Agent 실행·도구 실행·모델 호출마다 operation과 이름, 모델 호출에는 provider와 token 수.
    def test_spans_carry_gen_ai_attributes(self):
        _, spans, _ = self.invoke(INVOICE, lambda s: find(s, "chat") and find(s, "execute_tool") and find(s, "invoke_agent"))
        agent, tool, chat = find(spans, "invoke_agent"), find(spans, "execute_tool"), find(spans, "chat")
        self.assertEqual((agent["name"], agent["attributes"]["gen_ai.operation.name"], agent["attributes"]["gen_ai.agent.name"]),
                         ("invoke_agent invoice-summary", "invoke_agent", "invoice-summary"))
        self.assertEqual((tool["name"], tool["attributes"]["gen_ai.operation.name"], tool["attributes"]["gen_ai.tool.name"]),
                         ("execute_tool invoice-lookup", "execute_tool", "invoice-lookup"))
        self.assertEqual(chat["attributes"]["gen_ai.operation.name"], "chat")
        self.assertIn(chat["attributes"]["gen_ai.provider.name"], ("self-hosted", "external"))
        self.assertGreater(chat["attributes"]["gen_ai.usage.output_tokens"], 0)

    # 막힌 호출도 trace에 남는다: Runtime 집행 지점의 guardrail span이 거부, invoke_agent span은 ERROR와 error.type FORBIDDEN.
    # 사용자 입력·출력 내용은 span에 들어가지 않는다.
    def test_blocked_invocation_is_traced_without_content(self):
        status, spans, _ = self.invoke("[기밀] 내부 단가표: A사 납품가 9,800원",
                                       lambda s: find(s, "invoke_agent") and find(s, "guardrail runtime") and find(s, "POST"))
        self.assertEqual(status, 403)
        agent, guard = find(spans, "invoke_agent"), find(spans, "guardrail runtime")
        self.assertEqual((agent["status"], agent["attributes"]["error.type"]), ("ERROR", "FORBIDDEN"))
        front = find(spans, "POST")  # 정문 span도 오류로 표시된다(앱이 받은 403)
        self.assertEqual((front["status"], front["attributes"]["error.type"], front["attributes"]["http.response.status_code"]),
                         ("ERROR", "FORBIDDEN", 403))
        self.assertEqual((guard["attributes"]["guardrail.allow"], guard["attributes"]["guardrail.rules"]),
                         (False, ["confidential-marker"]))
        self.assertNotIn("단가표", json.dumps(spans, ensure_ascii=False))


if __name__ == "__main__":
    unittest.main()
