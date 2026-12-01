"""K2 Agent Platform APIs: 정문 API는 Registry에 등록된 Agent만 호출하고, Agent 조회와 호출 결과 조회를 제공한다.

등록되지 않은 Agent 호출(404)은 scenarios.json의 platform-unregistered-agent 시나리오가 본다.
"""
import sys
import threading
import unittest
import uuid
from pathlib import Path

IMPL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(IMPL))
sys.path.insert(0, str(IMPL / "scenarios"))

from common import call_json, load_ref  # noqa: E402
from identity import client  # noqa: E402
import run  # noqa: E402
from stack import Stack  # noqa: E402

AUTH = {}  # setUpClass에서 IdP stub이 발급한 user-demo 토큰으로 채운다


class PlatformApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.stack = Stack().__enter__()
        cls.api = cls.stack.urls["platform-api"]
        AUTH["Authorization"] = "Bearer " + client.user_token(cls.stack.urls["idp"], "user-demo")

    @classmethod
    def tearDownClass(cls):
        cls.stack.close()

    # 앱처럼 Agent를 호출한다. 멱등성 키는 호출마다 새로 만든다.
    def invoke(self, agent_id, headers=None):
        return call_json("POST", f"{self.api}/v1/agents/{agent_id}/invocations", load_ref().load("invocation"),
                         {**AUTH, "Idempotency-Key": "test-" + uuid.uuid4().hex, **(headers or {})})

    # Agent 조회: 등록된 Agent는 Registry의 Agent Card(A2A 1.0)를 그대로, 등록되지 않은 Agent는 404 Problem.
    def test_agent_lookup_returns_registered_card(self):
        status, _, card = call_json("GET", f"{self.api}/v1/agents/agent-demo", headers=AUTH)
        self.assertEqual((status, card["name"]), (200, "agent-demo"))
        trace = run.new_traceparent()
        status, _, problem = call_json("GET", f"{self.api}/v1/agents/my-message-agent", headers={**AUTH, "traceparent": trace})
        self.assertEqual((status, problem["code"], problem["traceId"]), (404, "NOT_FOUND", trace.split("-")[1]))

    # 호출 결과 조회: 호출 응답의 invocationId로 같은 결과를 다시 읽는다. 다른 Agent 아래나 없는 id는 404.
    def test_invocation_result_can_be_read_back(self):
        status, _, result = self.invoke("agent-demo")
        self.assertEqual(status, 200)
        path = f"/invocations/{result['invocationId']}"
        status, _, stored = call_json("GET", f"{self.api}/v1/agents/agent-demo{path}", headers=AUTH)
        self.assertEqual((status, stored), (200, result))
        for url in (f"{self.api}/v1/agents/my-tool-agent{path}", f"{self.api}/v1/agents/agent-demo/invocations/inv-none"):
            with self.subTest(url):
                self.assertEqual(call_json("GET", url, headers=AUTH)[0], 404)

    # 조회도 정문 API이므로 인증이 필요하다. 토큰이 없으면 401.
    def test_lookups_require_authentication(self):
        for path in ("/v1/agents/agent-demo", "/v1/agents/agent-demo/invocations/inv-none"):
            with self.subTest(path):
                status, headers, problem = call_json("GET", self.api + path)
                self.assertEqual((status, problem["code"]), (401, "UNAUTHENTICATED"))
                self.assertEqual({k.lower(): v for k, v in headers.items()}.get("www-authenticate"), "Bearer")
        # 토큰을 냈는데 틀리면 RFC 6750의 error="invalid_token"을 알려 준다.
        _, headers, _ = call_json("GET", self.api + "/v1/agents/agent-demo", headers={"Authorization": "Bearer not-a-jwt"})
        self.assertEqual({k.lower(): v for k, v in headers.items()}.get("www-authenticate"), 'Bearer error="invalid_token"')

    # 호출도 인증부터 본다. 토큰이 없으면 등록 여부와 상관없이 401이라, 어떤 Agent가 등록됐는지 드러나지 않는다.
    def test_invoke_checks_authentication_before_registry(self):
        for agent_id in ("agent-demo", "my-message-agent"):
            with self.subTest(agent_id):
                status, _, problem = call_json("POST", f"{self.api}/v1/agents/{agent_id}/invocations",
                                               load_ref().load("invocation"), {"Idempotency-Key": "test-" + uuid.uuid4().hex})
                self.assertEqual((status, problem["code"]), (401, "UNAUTHENTICATED"))

    # Request-Timeout-Ms가 1 이상의 정수가 아니면 422로 거부한다(계약 0.2.0, 모델 경로와 같은 규칙).
    def test_invalid_timeout_header_is_rejected(self):
        for value in ("0", "-5", "1.5", "soon"):
            with self.subTest(value):
                status, _, problem = self.invoke("agent-demo", {"Request-Timeout-Ms": value})
                self.assertEqual((status, problem["code"]), (422, "VALIDATION_ERROR"))

    # traceparent 없이 오면 새로 만들고, 응답 헤더와 결과에 같은 값을 담는다(W3C Trace Context).
    def test_missing_traceparent_is_generated(self):
        status, headers, result = self.invoke("agent-demo")
        echoed = {k.lower(): v for k, v in headers.items()}.get("traceparent")
        self.assertEqual(status, 200)
        self.assertRegex(echoed, r"^00-[0-9a-f]{32}-[0-9a-f]{16}-01$")
        self.assertEqual(result["traceparent"], echoed)

    # deadline은 요청이 들어온 순간부터다. Registry 확인에 걸린 시간도 앱이 준 시간(Request-Timeout-Ms)에 들어가므로,
    # Registry가 느리면 앱의 시간 안에 504로 끝낸다(Registry 확인이 끝난 뒤에야 시계를 켜면 그만큼 늦어진다).
    def test_deadline_includes_registry_lookup(self):
        import time
        import platform_api
        from common import JsonHandler, serve

        # 400ms 뒤에야 답하는 Registry
        class SlowRegistry(JsonHandler):
            def do_GET(self):
                time.sleep(0.4)
                self.send_json(200, {"name": "agent-demo"})

        registry = serve(SlowRegistry, 0)
        threading.Thread(target=registry.serve_forever, daemon=True).start()
        self.addCleanup(registry.server_close)
        self.addCleanup(registry.shutdown)
        server = platform_api.make_server(self.stack.urls["agent-runtime"],
                                          f"http://127.0.0.1:{registry.server_address[1]}", self.stack.urls["idp"],
                                          self.stack.internal_key,
                                          self.stack.database_url)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        started = time.monotonic()
        status, _, problem = call_json("POST", f"http://127.0.0.1:{server.server_address[1]}/v1/agents/agent-demo/invocations",
                                       load_ref().load("invocation"),
                                       {**AUTH, "Idempotency-Key": "test-slow-registry", "Request-Timeout-Ms": "200"})
        self.assertEqual((status, problem["code"]), (504, "UPSTREAM_TIMEOUT"))
        self.assertLess(time.monotonic() - started, 0.39)

    # Registry가 앱의 시간이 남았는데도 답하지 않으면(Registry 대기 상한 2초) 시간 초과가 아니라 Registry 장애라 503이다.
    # Windows는 닫힌 포트에 연결할 때 거부당하기까지 약 2초를 다시 시도하므로 연결 실패가 이 경우로 나타난다.
    def test_silent_registry_is_503_when_time_is_left(self):
        import socket
        import platform_api
        silent = socket.create_server(("127.0.0.1", 0))  # 연결은 받지만 아무 답도 하지 않는 서버
        self.addCleanup(silent.close)
        server = platform_api.make_server(self.stack.urls["agent-runtime"],
                                          f"http://127.0.0.1:{silent.getsockname()[1]}", self.stack.urls["idp"],
                                          self.stack.internal_key,
                                          self.stack.database_url)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        status, _, problem = call_json("POST", f"http://127.0.0.1:{server.server_address[1]}/v1/agents/agent-demo/invocations",
                                       load_ref().load("invocation"), {**AUTH, "Idempotency-Key": "test-silent"}, timeout=10)
        self.assertEqual((status, problem["code"]), (503, "UPSTREAM_UNAVAILABLE"))

    # Registry에 연결이 안 되면 등록 여부를 모르므로 호출하지 않고 503.
    def test_unreachable_registry_is_503(self):
        import platform_api
        server = platform_api.make_server(self.stack.urls["agent-runtime"], "http://127.0.0.1:9",
                                          self.stack.urls["idp"], self.stack.internal_key, self.stack.database_url)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        status, _, problem = call_json("POST", f"http://127.0.0.1:{server.server_address[1]}/v1/agents/agent-demo/invocations",
                                       load_ref().load("invocation"), {**AUTH, "Idempotency-Key": "test-unreachable"})
        self.assertEqual((status, problem["code"]), (503, "UPSTREAM_UNAVAILABLE"))


    # Runtime에 연결이 안 되면 Agent를 실행할 곳이 없으므로 503. 정문 API가 대신 실행하지 않는다.
    def test_unreachable_runtime_is_503(self):
        import platform_api
        server = platform_api.make_server("http://127.0.0.1:9", self.stack.urls["agent-registry"], self.stack.urls["idp"],
                                          self.stack.internal_key, self.stack.database_url)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        status, _, problem = call_json("POST", f"http://127.0.0.1:{server.server_address[1]}/v1/agents/agent-demo/invocations",
                                       load_ref().load("invocation"), {**AUTH, "Idempotency-Key": "test-no-runtime"})
        self.assertEqual((status, problem["code"], problem["detail"]), (503, "UPSTREAM_UNAVAILABLE", "Agent Runtime unreachable"))


    # Runtime이 남은 시간을 다 기다린 뒤(모델 경로가 답하지 않을 때처럼) 스스로 504를 주면, 정문 API는 그 답을 받아 앱에 전한다.
    # 정문이 Runtime보다 먼저 포기하면 어디서 시간이 다 됐는지(detail)가 사라진다. 그래서 정문은 Runtime보다 한 단계 더 기다린다.
    def test_runtime_timeout_answer_reaches_app(self):
        import time
        import platform_api
        from common import ANSWER_MARGIN_S, JsonHandler, serve

        # 받은 Request-Timeout-Ms에 Runtime의 margin과 처리 시간(Task 기록 등, margin의 절반으로 잡음)을 더한 만큼 기다린 뒤 504를 주는 Runtime
        class SlowRuntime(JsonHandler):
            def do_POST(self):
                self.read_json()
                time.sleep(int(self.headers["Request-Timeout-Ms"]) / 1000 + 1.5 * ANSWER_MARGIN_S)
                self.send_json(504, {"code": "UPSTREAM_TIMEOUT", "detail": "Agent Gateway model route timed out"})

        runtime = serve(SlowRuntime, 0)
        threading.Thread(target=runtime.serve_forever, daemon=True).start()
        self.addCleanup(runtime.server_close)
        self.addCleanup(runtime.shutdown)
        server = platform_api.make_server(f"http://127.0.0.1:{runtime.server_address[1]}", self.stack.urls["agent-registry"],
                                          self.stack.urls["idp"], self.stack.internal_key, self.stack.database_url)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        status, _, problem = call_json("POST", f"http://127.0.0.1:{server.server_address[1]}/v1/agents/agent-demo/invocations",
                                       load_ref().load("invocation"),
                                       {**AUTH, "Idempotency-Key": "test-slow-runtime", "Request-Timeout-Ms": "300"})
        self.assertEqual((status, problem["detail"]), (504, "Agent Gateway model route timed out"))

class FrontDoorAgentCodeTests(unittest.TestCase):
    """정문 API는 Agent의 Manifest(신원·scope·분류)만 읽고 Agent 코드는 불러오지 않는다. 코드는 Runtime 프로세스에서만 돈다."""

    # 불러오는 순간 표시 파일을 만드는 Agent를 두고, 정문 API가 그 폴더를 읽은 뒤에도 표시 파일이 없는지 본다.
    def test_front_door_reads_manifest_without_loading_code(self):
        import shutil
        import tempfile
        import platform_api
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        agent = root / "invoice-summary"
        shutil.copytree(IMPL / "agents" / "invoice-summary", agent, ignore=shutil.ignore_patterns("__pycache__"))
        marker = root / "loaded"
        code = (agent / "agent.py").read_text(encoding="utf-8")
        (agent / "agent.py").write_text(f"open({str(marker)!r}, 'w').close()\n" + code, encoding="utf-8")
        from unittest import mock
        with mock.patch.object(platform_api, "agent_dirs", lambda: [agent]):
            platform = platform_api.front_door_platform("http://127.0.0.1:9", "test-key")
        self.assertEqual(list(platform.agents), ["invoice-summary"])
        self.assertEqual(platform.agents["invoice-summary"]["manifest"]["metadata"]["id"], "invoice-summary")
        self.assertNotIn("adapter", platform.agents["invoice-summary"])
        self.assertFalse(marker.exists())


if __name__ == "__main__":
    unittest.main()
