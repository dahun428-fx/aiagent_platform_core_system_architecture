"""K10 DevTools 화면: 로컬 스택 위에서 관통 시나리오 10단계, Agent 버전(Agent Card·평가 결과), 호출 하나의 trace,
평가·튜닝 한 바퀴를 한 화면에서 본다. 화면 서버의 API를 실제 스택에 대고 확인한다.
"""
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock
from urllib.request import urlopen

IMPL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(IMPL))

from common import call_json  # noqa: E402

INVOICE = "청구서 INV-2026-001 / 거래처 한빛상사 / 합계 1,250,000원 / 지급 기한 2026-12-31"


class DevToolsServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from stack import Stack
        from devtools import server
        cls.stack = Stack().__enter__()
        cls.server = server.make_server(cls.stack, port=0)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.url = f"http://127.0.0.1:{cls.server.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.stack.close()

    def versions(self):
        status, _, body = call_json("GET", self.url + "/api/agents/invoice-summary")
        self.assertEqual(status, 200)
        return {v["card"]["version"]: v["evaluations"] for v in body["versions"]}

    # / 는 DevTools 화면(HTML)이고, 화면이 쓰는 API를 부른다.
    def test_page_is_served(self):
        with urlopen(self.url + "/", timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            self.assertIn("text/html", resp.headers["Content-Type"])
            page = resp.read().decode("utf-8")
        for api in ("/api/journey", "/api/agents/", "/api/invoke", "/api/evaluate", "/api/tune", "/api/push", 'id="chat"'):
            with self.subTest(api):
                self.assertIn(api, page)

    # 호출 하나: 정문 API 응답과 그 trace의 span(수집기)을 함께 돌려준다. span은 정문 → invoke_agent로 이어진다.
    def test_invoke_returns_result_and_trace(self):
        status, _, out = call_json("POST", self.url + "/api/invoke", {"content": INVOICE}, timeout=15)
        self.assertEqual((status, out["status"]), (200, 200))
        self.assertRegex(out["traceId"], r"^[0-9a-f]{32}$")
        self.assertIn("미지급", out["body"]["output"]["content"])
        by_name = {s["name"].split(" ")[0]: s for s in out["spans"]}
        self.assertEqual(by_name["invoke_agent"]["parentSpanId"], by_name["POST"]["spanId"])
        self.assertTrue({"execute_tool", "chat"} <= set(by_name))

    # 본문이 틀리면 400. 정문 API가 거부한 호출(등록되지 않은 버전)은 그 상태를 그대로 보여 준다.
    def test_invoke_rejections(self):
        self.assertEqual(call_json("POST", self.url + "/api/invoke", {"content": ""})[0], 400)
        self.assertEqual(call_json("POST", self.url + "/api/invoke", {"content": "x", "version": 1})[0], 400)
        status, _, out = call_json("POST", self.url + "/api/invoke", {"content": INVOICE, "version": "9.9.9"}, timeout=15)
        self.assertEqual((status, out["status"]), (200, 404))

    # 화면의 한 바퀴: v1만 있음 → 평가(0.4, 저장) → 튜닝(1.1.0 등록, 재평가 결과 저장) → 기본 호출이 1.1.0.
    def test_evaluate_then_tune_registers_new_version(self):
        self.assertEqual(list(self.versions()), ["1.0.0"])
        status, _, report = call_json("POST", self.url + "/api/evaluate", {}, timeout=60)
        self.assertEqual((status, report["evaluation"]["score"]), (200, 0.4))
        self.assertIn(report["evaluation"], self.versions()["1.0.0"])
        status, _, tuned = call_json("POST", self.url + "/api/tune", {}, timeout=90)
        self.assertEqual((status, tuned["outcome"]["registered"]), (200, "1.1.0"))
        self.assertEqual(tuned["baseline"]["evaluation"]["agentVersion"], "1.0.0")
        versions = self.versions()
        self.assertEqual(list(versions), ["1.0.0", "1.1.0"])
        self.assertEqual([(r["score"], r["passed"]) for r in versions["1.1.0"]], [(1.0, True)])
        status, _, out = call_json("POST", self.url + "/api/invoke", {"content": INVOICE}, timeout=15)
        self.assertEqual(out["body"]["agentVersion"], "1.1.0")
        self.assertIn("지급 기한", out["body"]["output"]["content"])

    # 관통 시나리오: 단계 정의를 먼저 보여 주고, 실행은 새 스택에서 make skeleton과 같은 확인을 돌린다(여기서는 결과만 바꿔 본다).
    def test_journey_steps_and_run(self):
        status, _, body = call_json("GET", self.url + "/api/journey")
        self.assertEqual(status, 200)
        self.assertEqual(len(body["steps"]), 10)
        from devtools import server
        fake = [{"id": "register", "state": "green", "detail": "ok"}]
        with mock.patch.object(server, "run_journey", return_value=fake):
            status, _, body = call_json("POST", self.url + "/api/journey", {})
        self.assertEqual((status, body["results"]), (200, fake))

    # Registry의 버전 목록: 그 Agent의 Agent Card를 SemVer 순서로. 등록되지 않은 Agent는 404.
    def test_registry_lists_versions(self):
        registry = self.stack.urls["agent-registry"] + "/v1/agents/"
        status, _, cards = call_json("GET", registry + "invoice-summary/versions")
        self.assertEqual(status, 200)
        self.assertEqual(cards[0]["version"], "1.0.0")
        self.assertEqual([c["name"] for c in cards], ["invoice-summary"] * len(cards))
        self.assertEqual(call_json("GET", registry + "no-such-agent/versions")[0], 404)

    # U6 채팅: 화면에서 예제 Agent(ai-coach-guide)를 push하고, 대화 한 턴마다 답·출처·trace·token 수를 본다.
    def test_chat_with_pushed_agent(self):
        status, _, out = call_json("POST", self.url + "/api/push", {}, timeout=40)
        self.assertEqual((status, out["status"]), (200, 201), out)
        self.assertEqual(out["body"]["agentId"], "ai-coach-guide")
        status, _, out = call_json("POST", self.url + "/api/push", {}, timeout=40)
        self.assertEqual((status, out["status"]), (200, 409))  # 같은 버전은 다시 올리지 않는다
        status, _, out = call_json("POST", self.url + "/api/invoke", {"agent": "ai-coach-guide", "content": "AI코치가 뭐야?"},
                                   timeout=20)
        self.assertEqual((status, out["status"]), (200, 200), out)
        self.assertIn("kb://ai-coach-guide/", out["body"]["output"]["content"])  # 가짜 모델은 프롬프트(찾은 자료·출처)를 되돌린다
        self.assertIn("execute_tool kb-search", [s["name"] for s in out["spans"]])
        usage = out["usage"]  # 모델 경로 span(chat {모델})의 GenAI token 수를 모은 것
        self.assertEqual((usage["model"], usage["calls"]), ("stub", 1))
        self.assertGreater(usage["inputTokens"], 0)
        self.assertGreater(usage["outputTokens"], 0)

    # 부를 Agent 이름은 Registry 이름 규칙대로. 없는 Agent는 정문 API의 404를 그대로 보여 준다.
    def test_invoke_agent_name_is_checked(self):
        self.assertEqual(call_json("POST", self.url + "/api/invoke", {"agent": "../x", "content": "x"})[0], 400)
        self.assertEqual(call_json("POST", self.url + "/api/invoke", {"agent": 3, "content": "x"})[0], 400)
        status, _, out = call_json("POST", self.url + "/api/invoke", {"agent": "no-such-agent", "content": "x"}, timeout=15)
        self.assertEqual((status, out["status"]), (200, 404))


class DevToolsMakeTargetTests(unittest.TestCase):
    # make devtools 가 화면을 띄운다.
    def test_make_devtools_target(self):
        makefile = (IMPL.parent / "Makefile").read_text(encoding="utf-8")
        self.assertIn("devtools:\n\t$(PYTHON) impl/devtools/server.py", makefile)

    # make onboard 는 예제 Agent를 올린 채로 화면을 띄운다. MODEL=claude면 실제 모델(make live와 같은 키 규칙).
    def test_make_onboard_target(self):
        makefile = (IMPL.parent / "Makefile").read_text(encoding="utf-8")
        self.assertIn("onboard:\n\t$(PYTHON) impl/devtools/server.py --onboard --model $(MODEL)", makefile)
        from devtools import server
        args = server.parse_args(["--onboard", "--model", "claude", "--no-open"])
        self.assertEqual((args.onboard, args.model, args.no_open), (True, "claude", True))
        self.assertEqual(server.parse_args([]).model, "fake")


if __name__ == "__main__":
    unittest.main()
