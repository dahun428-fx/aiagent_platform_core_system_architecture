"""스켈레톤 지도(K0~): 관통 시나리오 10단계와 make skeleton, 표준 버전 고정표, 시나리오의 OWASP 위험 번호."""
import json
import re
import sys
import unittest
from unittest import mock
from pathlib import Path

IMPL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(IMPL))
sys.path.insert(0, str(IMPL / "scenarios"))
sys.path.insert(0, str(IMPL / "skeleton"))

import run  # noqa: E402

# 관통 시나리오의 단계 순서. 섹션 K1~K9가 하나씩 채운다(Gateway 단계는 S0~S6b로 이미 있다).
STEPS = ["register", "token", "invoke", "run", "gateway", "tool", "guard", "trace", "evaluate", "tune"]
# 지금까지 만든 단계. 섹션이 끝날 때마다 하나씩 늘어난다.
BUILT = set(STEPS)  # K9로 10단계를 모두 만들었다
# OWASP Top 10 for Agentic Applications 2026의 위험 번호
OWASP_IDS = {f"ASI{n:02d}" for n in range(1, 11)}


class JourneyDefinitionTests(unittest.TestCase):
    # 관통 시나리오는 10단계이고, 단계마다 층·섹션·따르는 표준이 적혀 있다.
    def test_journey_has_ten_steps_with_layer_section_and_standard(self):
        import skeleton
        steps = skeleton.load_journey()
        self.assertEqual([s["id"] for s in steps], STEPS)
        for step in steps:
            with self.subTest(step["id"]):
                for field in ("title", "layer", "section", "standard"):
                    self.assertTrue(step.get(field), field)

    # 따르는 표준과 버전이 STANDARDS.md 한 장에 고정돼 있다.
    def test_standards_are_pinned(self):
        text = (IMPL / "STANDARDS.md").read_text(encoding="utf-8")
        for pinned in ("MCP", "2026-07-28", "A2A", "1.0", "OpenTelemetry", "RFC 9457", "RFC 9068", "RFC 8693",
                       "RFC 8707", "SPIFFE", "OWASP"):
            with self.subTest(pinned):
                self.assertIn(pinned, text)
        # 관통 시나리오의 각 단계가 적은 표준이 STANDARDS.md에도 있어야 한다(한쪽만 바뀌지 않게).
        import skeleton
        for step in skeleton.load_journey():
            for name in re.split(r",\s*", step["standard"]):
                with self.subTest(step=step["id"], standard=name):
                    self.assertIn(name, text)

    # 거부·장애 시나리오에는 막는 OWASP Agentic 위험 번호가 붙어 있고, 번호는 ASI01~ASI10 중 하나다.
    def test_rejecting_scenarios_carry_owasp_ids(self):
        for scenario in run.load_scenarios():
            steps = run.scenario_steps(scenario)
            rejects = any(st["expect"].get("status", 200) >= 400 for st in steps if "expect" in st)
            with self.subTest(scenario["id"]):
                if rejects:
                    self.assertTrue(scenario.get("owasp"), "거부 시나리오인데 OWASP 번호가 없다")
                self.assertLessEqual(set(scenario.get("owasp", [])), OWASP_IDS)


class SkeletonRunTests(unittest.TestCase):
    # make skeleton: 만든 단계(등록 K1, Gateway S0~S6b)는 초록이고, 나머지는 "아직 없음"이다. 만든 단계가 실패하지 않았으므로 종료 코드는 0.
    def test_built_steps_are_green(self):
        import skeleton
        results = skeleton.run_journey()
        states = {r["id"]: r["state"] for r in results}
        self.assertEqual(states, {step: ("green" if step in BUILT else "missing") for step in STEPS})
        self.assertEqual(skeleton.exit_code(results), 0)

    # register 단계는 고장 난 Registry를 통과시키지 않는다. 고장 하나씩만 심은 가짜 Registry를 띄워 확인 함수만 본다:
    # 등록에 201이 아닌 답, 조회한 카드가 등록한 카드와 다름, 같은 버전을 다시 등록해도 받아 줌(덮어쓰기).
    def test_register_check_catches_each_broken_registry(self):
        import threading
        from common import JsonHandler, serve
        import skeleton
        broken = {"created 200": {"create": 200}, "wrong card": {"card": {"name": "invoice-summary"}},
                  "overwrite": {"repeat": 201}}
        for label, fault in broken.items():
            stored = []

            class FakeRegistry(JsonHandler):
                # 처음 등록은 저장하고 fault["create"](기본 201), 같은 카드를 다시 등록하면 fault["repeat"](기본 409)
                def do_POST(self):
                    card = self.read_json()
                    status = fault.get("repeat", 409) if stored else fault.get("create", 201)
                    stored.append(card)
                    self.send_json(status, card)

                # 저장한 카드를 돌려준다. fault["card"]가 있으면 그것을 돌려준다
                def do_GET(self):
                    self.send_json(200, fault.get("card", stored[0]))

            server = serve(FakeRegistry, 0)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                stack = type("FakeStack", (), {"urls": {"agent-registry": f"http://127.0.0.1:{server.server_address[1]}"}})
                passed, _ = skeleton.check_register(stack, {"id": "register"})
            finally:
                server.shutdown()
                server.server_close()
            with self.subTest(label):
                self.assertFalse(passed)

    # invoke 단계는 고장 난 정문 API를 통과시키지 않는다. 고장 하나씩만 심은 가짜 정문 API를 띄워 확인 함수만 본다:
    # 호출 실패, 다시 읽은 결과가 호출 응답과 다름, 등록되지 않은 Agent도 200으로 호출됨.
    def test_invoke_check_catches_each_broken_platform(self):
        import threading
        from common import JsonHandler, serve
        import skeleton
        result = {"invocationId": "inv-1", "agentVersion": "1.0.0", "status": "succeeded",
                  "output": {"type": "message", "content": "ok"}}
        broken = {"invoke fails": {"invoke": 500}, "different result": {"stored": {**result, "status": "failed"}},
                  "unregistered allowed": {"unregistered": 200}}
        from identity import idp  # 확인 함수가 사용자 토큰을 받아 쓰므로 실제 IdP stub을 띄운다
        issuer = idp.make_server(0)
        threading.Thread(target=issuer.serve_forever, daemon=True).start()
        self.addCleanup(issuer.server_close)
        self.addCleanup(issuer.shutdown)
        for label, fault in broken.items():

            class FakePlatform(JsonHandler):
                # invoice-summary 호출은 fault["invoke"](기본 200), 그 밖의 Agent는 fault["unregistered"](기본 404)
                def do_POST(self):
                    self.read_json()
                    if "/invoice-summary/" in self.path:
                        self.send_json(fault.get("invoke", 200), result)
                    else:
                        self.send_json(fault.get("unregistered", 404), {"code": "NOT_FOUND"})

                # 결과 다시 읽기는 fault["stored"](기본 호출 응답과 같은 결과)
                def do_GET(self):
                    self.send_json(200, fault.get("stored", result))

            server = serve(FakePlatform, 0)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                stack = type("FakeStack", (), {"urls": {"platform-api": f"http://127.0.0.1:{server.server_address[1]}",
                                                        "idp": f"http://127.0.0.1:{issuer.server_address[1]}"}})
                passed, _ = skeleton.check_invoke(stack, {"id": "invoke"})
            finally:
                server.shutdown()
                server.server_close()
            with self.subTest(label):
                self.assertFalse(passed)

    # run 단계는 고장 난 Runtime을 통과시키지 않는다. 가짜 정문 API와 가짜 Runtime에 고장을 하나씩 심어 확인 함수만 본다:
    # Task가 기록되지 않음, 끝나지 않음, WORKING을 건너뜀, artifact가 결과와 다름, A2A 1.0 Task 모양이 아님,
    # Agent를 정문 API 프로세스에서 실행함(정문 API의 감사 기록에 runtime이 남음).
    def test_run_check_catches_each_broken_runtime(self):
        import threading
        from common import JsonHandler, serve
        import skeleton
        output = {"type": "message", "content": "ok"}
        result = {"invocationId": "inv-1", "agentVersion": "1.0.0", "status": "succeeded", "output": output}
        history = ["TASK_STATE_SUBMITTED", "TASK_STATE_WORKING", "TASK_STATE_COMPLETED"]
        task = {"id": "inv-1", "contextId": "inv-1", "status": {"state": "TASK_STATE_COMPLETED"},
                "artifacts": [{"artifactId": "output", "parts": [{"data": output}]}],
                "metadata": {"agentId": "invoice-summary", "stateHistory": history}}
        broken = {"not recorded": {"task_status": 404}, "not completed": {"task": {**task, "status": {"state": "TASK_STATE_WORKING"}}},
                  "skipped working": {"task": {**task, "metadata": {**task["metadata"], "stateHistory": [history[0], history[2]]}}},
                  "artifact differs": {"task": {**task, "artifacts": [{"artifactId": "output", "parts": [{"data": {"x": 1}}]}]}},
                  "not a2a": {"task": {**task, "owner": "team-a"}}, "ran in front door": {"front_door_runtime": True}}
        from identity import idp  # 확인 함수가 사용자 토큰을 받아 쓰므로 실제 IdP stub을 띄운다
        issuer = idp.make_server(0)
        threading.Thread(target=issuer.serve_forever, daemon=True).start()
        self.addCleanup(issuer.server_close)
        self.addCleanup(issuer.shutdown)
        for label, fault in broken.items():
            traces, reads = [], []

            class FakePlatform(JsonHandler):
                # 호출은 언제나 성공한다. 받은 traceparent를 기억해 감사 기록에 쓴다.
                def do_POST(self):
                    self.read_json()
                    traces.append(self.headers.get("traceparent"))
                    self.send_json(200, result)

                # 감사 기록: fault["front_door_runtime"]이면 Agent를 여기서 실행한 것처럼 runtime 기록을 남긴다.
                def do_GET(self):
                    records = [{"component": "agent-gateway", "traceparent": t} for t in traces]
                    if fault.get("front_door_runtime"):
                        records += [{"component": "runtime", "traceparent": t} for t in traces]
                    self.send_json(200, records)

            class FakeRuntime(JsonHandler):
                # Task 읽기는 fault["task_status"](기본 200)와 fault["task"](기본 올바른 Task), 감사 기록은 runtime 기록
                def do_GET(self):
                    if self.path == "/_audit":
                        self.send_json(200, [{"component": "runtime", "traceparent": t} for t in traces])
                    else:
                        self.send_json(fault.get("task_status", 200), fault.get("task", task))

            servers = [serve(FakePlatform, 0), serve(FakeRuntime, 0)]
            for server in servers:
                threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                urls = {"platform-api": f"http://127.0.0.1:{servers[0].server_address[1]}",
                        "agent-runtime": f"http://127.0.0.1:{servers[1].server_address[1]}",
                        "idp": f"http://127.0.0.1:{issuer.server_address[1]}"}
                stack = type("FakeStack", (), {"urls": urls, "internal_key": "k"})
                passed, _ = skeleton.check_run(stack, {"id": "run"})
            finally:
                for server in servers:
                    server.shutdown()
                    server.server_close()
            with self.subTest(label):
                self.assertFalse(passed)

    # tool 단계는 고장 난 도구 경로를 통과시키지 않는다. 가짜 정문 API와 가짜 MCP 서버에 고장을 하나씩 심어 확인 함수만 본다:
    # 결과에 도구가 준 내용이 없음, MCP 서버가 도구 호출을 받지 않음, 받은 토큰이 위임 토큰이 아님(actor 없음),
    # 토큰 없는 요청을 MCP 서버가 받아 줌(401이 아님).
    def test_tool_check_catches_each_broken_tool_path(self):
        import threading
        from common import JsonHandler, serve
        import skeleton
        good = {"method": "tools/call", "name": "invoice-lookup", "subject": "user-demo",
                "actor": "spiffe://agent-platform.local/agent/invoice-summary"}
        broken = {"no tool data": {"content": "mock:요약"}, "tool not called": {"records": []},
                  "no actor": {"records": [{**good, "actor": None}]}, "open server": {"unauthenticated": 200}}
        from identity import idp  # 확인 함수가 사용자 토큰을 받아 쓰므로 실제 IdP stub을 띄운다
        issuer = idp.make_server(0)
        threading.Thread(target=issuer.serve_forever, daemon=True).start()
        self.addCleanup(issuer.server_close)
        self.addCleanup(issuer.shutdown)
        for label, fault in broken.items():
            traces, reads = [], []

            class FakePlatform(JsonHandler):
                # 호출은 성공하고, 결과 내용은 fault["content"](기본: 도구가 준 지급 상태가 들어 있음)
                def do_POST(self):
                    self.read_json()
                    traces.append(self.headers.get("traceparent"))
                    content = fault.get("content", "mock:Summarize invoice: INV-2026-001 / 지급 상태 미지급")
                    self.send_json(200, {"invocationId": "inv-1", "agentVersion": "1.0.0", "status": "succeeded",
                                         "output": {"type": "message", "content": content}})

            class FakeMcp(JsonHandler):
                # 감사 기록은 fault["records"](기본: 올바른 기록 하나)에 이번 trace를 붙여서
                def do_GET(self):
                    records = fault.get("records", [good])
                    self.send_json(200, [{**r, "traceparent": t} for t in traces for r in records])

                # 토큰 없는 MCP 요청에는 fault["unauthenticated"](기본 401)
                def do_POST(self):
                    self.read_json()
                    self.send_json(fault.get("unauthenticated", 401), {"error": "invalid_token"})

            servers = [serve(FakePlatform, 0), serve(FakeMcp, 0)]
            for server in servers:
                threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                urls = {"platform-api": f"http://127.0.0.1:{servers[0].server_address[1]}",
                        "invoice-mcp": f"http://127.0.0.1:{servers[1].server_address[1]}",
                        "idp": f"http://127.0.0.1:{issuer.server_address[1]}"}
                stack = type("FakeStack", (), {"urls": urls, "internal_key": "k"})
                passed, _ = skeleton.check_tool(stack, {"id": "tool"})
            finally:
                for server in servers:
                    server.shutdown()
                    server.server_close()
            with self.subTest(label):
                self.assertFalse(passed)

    # guard 단계는 고장 난 집행 지점·검사 서비스를 통과시키지 않는다. 가짜 정문 API와 가짜 검사 서비스에 고장을 하나씩 심어 확인 함수만 본다:
    # 일반 청구서도 막힘, 기밀 출력이 통과함, 막았는데 검사 서비스에 거부 결정이 없음(집행 지점이 검사 서비스를 부르지 않음),
    # 검사 서비스가 RAG 지점의 분류 초과 문서를 통과시킴.
    def test_guard_check_catches_each_broken_guard(self):
        import threading
        from common import JsonHandler, serve
        import skeleton
        broken = {"normal blocked": {"normal": 403}, "confidential passes": {"confidential": 200},
                  "no deny decision": {"records": "allow-only"}, "rag open": {"rag_allow": True}}
        from identity import idp  # 확인 함수가 사용자 토큰을 받아 쓰므로 실제 IdP stub을 띄운다
        issuer = idp.make_server(0)
        threading.Thread(target=issuer.serve_forever, daemon=True).start()
        self.addCleanup(issuer.server_close)
        self.addCleanup(issuer.shutdown)
        for label, fault in broken.items():
            calls = []

            class FakePlatform(JsonHandler):
                # 기밀 표시가 있으면 fault["confidential"](기본 403), 없으면 fault["normal"](기본 200)
                def do_POST(self):
                    content = self.read_json()["input"]["content"]
                    blocked = "[기밀]" in content
                    calls.append((self.headers.get("traceparent"), blocked))
                    status = fault.get("confidential", 403) if blocked else fault.get("normal", 200)
                    if status == 200:
                        self.send_json(200, {"invocationId": "inv-1", "agentVersion": "1.0.0", "status": "succeeded",
                                             "output": {"type": "message", "content": "mock:요약 지급 상태 미지급"}})
                    else:
                        self.send_json(403, {"code": "FORBIDDEN", "detail": "Blocked by guardrail: confidential-marker"})

            class FakeGuard(JsonHandler):
                # 결정 기록: 기밀 호출이면 runtime 거부, 아니면 runtime 통과. fault["records"]=="allow-only"면 모두 통과로 남긴다
                def do_GET(self):
                    deny_ok = fault.get("records") != "allow-only"
                    self.send_json(200, [{"point": "runtime", "allow": not (blocked and deny_ok),
                                          "rules": ["confidential-marker"] if blocked and deny_ok else [], "traceparent": t}
                                         for t, blocked in calls])

                # RAG 지점 결정: fault["rag_allow"](기본 거부)
                def do_POST(self):
                    self.read_json()
                    allow = fault.get("rag_allow", False)
                    self.send_json(200, {"result": {"allow": allow, "reasons": [] if allow else
                                                    [{"rule": "classification-above-policy", "owasp": "ASI03"}]}})

            servers = [serve(FakePlatform, 0), serve(FakeGuard, 0)]
            for server in servers:
                threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                urls = {"platform-api": f"http://127.0.0.1:{servers[0].server_address[1]}",
                        "guardrails": f"http://127.0.0.1:{servers[1].server_address[1]}",
                        "idp": f"http://127.0.0.1:{issuer.server_address[1]}"}
                stack = type("FakeStack", (), {"urls": urls, "internal_key": "k"})
                passed, _ = skeleton.check_guard(stack, {"id": "guard"})
            finally:
                for server in servers:
                    server.shutdown()
                    server.server_close()
            with self.subTest(label):
                self.assertFalse(passed)

    # trace 단계는 끊기거나 규약에 안 맞는 trace를 통과시키지 않는다. 가짜 정문 API와 가짜 수집기에 고장을 하나씩 심어 확인 함수만 본다:
    # span이 오지 않음, invoke_agent가 정문 span 아래에 없음(trace가 끊김), execute_tool·chat이 없음, gen_ai.operation.name이 없음.
    def test_trace_check_catches_each_broken_trace(self):
        import threading
        from common import JsonHandler, serve
        import skeleton
        broken = {"no spans": {"drop": "all"}, "cut under front door": {"orphan": "invoke_agent"},
                  "no tool span": {"drop": "execute_tool"}, "no chat span": {"drop": "chat"},
                  "no gen_ai attributes": {"plain": True},
                  # 정문 span은 맨 마지막에 끝나 늦게 온다. 다른 span이 먼저 와도 정문 span까지 기다려 green이어야 한다.
                  "front span arrives late (green)": {"late": "POST"}}
        from identity import idp  # 확인 함수가 사용자 토큰을 받아 쓰므로 실제 IdP stub을 띄운다
        issuer = idp.make_server(0)
        threading.Thread(target=issuer.serve_forever, daemon=True).start()
        self.addCleanup(issuer.server_close)
        self.addCleanup(issuer.shutdown)
        for label, fault in broken.items():
            traces, reads = [], []

            class FakePlatform(JsonHandler):
                # 호출은 성공하고 받은 traceparent를 기억한다
                def do_POST(self):
                    self.read_json()
                    traces.append(self.headers.get("traceparent"))
                    self.send_json(200, {"invocationId": "inv-1", "agentVersion": "1.0.0", "status": "succeeded",
                                         "output": {"type": "message", "content": "ok"}})

            class FakeCollector(JsonHandler):
                # 올바른 트리(정문 → invoke_agent → execute_tool·chat)에서 fault대로 span을 빼거나 부모를 끊거나 속성을 지운다
                def do_GET(self):
                    reads.append(1)
                    app_span = traces[-1].split("-")[2]
                    tree = [("POST /v1/agents/{agentId}/invocations", "f1", app_span, "platform-api", {}),
                            ("invoke_agent invoice-summary", "a1", "f1", "agent-runtime", {"gen_ai.operation.name": "invoke_agent"}),
                            ("execute_tool invoice-lookup", "t1", "a1", "tool-route", {"gen_ai.operation.name": "execute_tool"}),
                            ("chat stub", "c1", "a1", "model-route", {"gen_ai.operation.name": "chat"})]
                    spans = [{"name": n, "spanId": i, "parentSpanId": "zz" if fault.get("orphan") and n.startswith(fault["orphan"]) else p,
                              "service": svc, "attributes": {} if fault.get("plain") else a}
                             for n, i, p, svc, a in tree
                             if fault.get("drop") != "all" and not (fault.get("drop") and n.startswith(fault["drop"]))
                             and not (fault.get("late") and len(reads) == 1 and n.startswith(fault["late"]))]
                    self.send_json(200 if spans else 404, {"traceId": "x", "spans": spans})

            servers = [serve(FakePlatform, 0), serve(FakeCollector, 0)]
            for server in servers:
                threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                urls = {"platform-api": f"http://127.0.0.1:{servers[0].server_address[1]}",
                        "otel-collector": f"http://127.0.0.1:{servers[1].server_address[1]}",
                        "idp": f"http://127.0.0.1:{issuer.server_address[1]}"}
                stack = type("FakeStack", (), {"urls": urls, "internal_key": "k"})
                with mock.patch.object(skeleton, "TRACE_WAIT_S", 0.3):
                    passed, _ = skeleton.check_trace(stack, {"id": "trace"})
            finally:
                for server in servers:
                    server.shutdown()
                    server.server_close()
            with self.subTest(label):
                self.assertEqual(passed, "late" in fault)

    # evaluate 단계는 계약 모양이 아닌 평가 결과, 분류 없는 실패, 맞지 않는 점수, 저장되지 않은 결과를 통과시키지 않는다.
    # 평가 실행(evaluate.evaluate)을 고장 낸 보고서로 바꾸고, Registry 자리에는 저장을 흉내 내는 가짜 서버를 둔다.
    def test_evaluate_check_catches_each_broken_evaluation(self):
        import threading
        from common import JsonHandler, serve
        from evaluation import evaluate
        import skeleton
        record = {"evaluationId": "eval-1", "datasetVersion": "0.1.0", "agentVersion": "1.0.0",
                  "manifestDigest": "sha256:" + "a" * 64, "policyVersion": "0.1.0", "metric": "task-success",
                  "score": 0.4, "threshold": 0.8, "passed": False, "traceId": "b" * 32}
        cases = [{"id": f"c{i}", "passed": i < 2, "failures": [] if i < 2 else ["missing-field:x"], "traceIds": ["b" * 32]}
                 for i in range(5)]
        good = {"evaluation": record, "cases": cases, "failures": {"missing-field:x": 3}}
        broken = {"record off contract": ({**good, "evaluation": {k: v for k, v in record.items() if k != "traceId"}}, True),
                  "failure without class": ({**good, "cases": [{**c, "failures": []} for c in cases]}, True),
                  "score does not add up": ({**good, "evaluation": {**record, "score": 1.0}}, True),
                  # 점수는 채점한 4개 기준으로 맞춰 둔다(점수 확인이 아니라 과제 수 확인이 잡아야 한다)
                  "case not graded": ({**good, "evaluation": {**record, "score": 0.5}, "cases": cases[:4]}, True),
                  "not stored": (good, False)}
        for label, (report, keeps) in broken.items():
            stored = []

            class FakeRegistry(JsonHandler):
                # 저장은 201로 답하되, keeps가 거짓이면 실제로는 남기지 않는다
                def do_POST(self):
                    body = self.read_json()
                    if keeps:
                        stored.append(body)
                    self.send_json(201, body)

                def do_GET(self):
                    self.send_json(200, stored)

            server = serve(FakeRegistry, 0)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                stack = type("FakeStack", (), {"urls": {"agent-registry": f"http://127.0.0.1:{server.server_address[1]}"}})
                with mock.patch.object(evaluate, "evaluate", return_value=report):
                    passed, _ = skeleton.check_evaluate(stack, {"id": "evaluate"})
            finally:
                server.shutdown()
                server.server_close()
            with self.subTest(label):
                self.assertFalse(passed)

    # tune 단계는 등록하지 않은 튜닝, Registry 최신 버전이 바뀌지 않은 등록, v1보다 낫지 않은 평가, 여전히 옛 버전으로 가는 호출을
    # 통과시키지 않는다. 평가·튜닝 실행은 정해 둔 결과로 바꾸고, Registry와 정문 API 자리에는 가짜 서버를 둔다.
    def test_tune_check_catches_each_broken_tuning(self):
        import threading
        from common import JsonHandler, serve
        from evaluation import evaluate
        from tuning import tune
        import skeleton
        from identity import idp
        issuer = idp.make_server(0)
        threading.Thread(target=issuer.serve_forever, daemon=True).start()
        self.addCleanup(issuer.server_close)
        self.addCleanup(issuer.shutdown)
        baseline = {"evaluation": {"agentVersion": "1.0.0", "score": 0.4}, "cases": [], "failures": {}}
        good = {"registered": "1.1.0", "candidate": {"version": "1.1.0"}, "gate": {"passed": True, "reason": "ok"}}
        better = [{"agentVersion": "1.1.0", "score": 1.0, "passed": True}]
        broken = {"nothing registered": ({**good, "registered": None, "gate": {"passed": False, "reason": "x"}}, "1.1.0", better, "1.1.0"),
                  "registry not updated": (good, "1.0.0", better, "1.1.0"),
                  "not better than v1": (good, "1.1.0", [{"agentVersion": "1.1.0", "score": 0.4, "passed": False}], "1.1.0"),
                  # 기준은 넘었다고 저장됐지만 점수가 v1과 같다: 나아진 것이 아니다
                  "passed but same score as v1": (good, "1.1.0", [{"agentVersion": "1.1.0", "score": 0.4, "passed": True}], "1.1.0"),
                  "calls still run v1": (good, "1.1.0", better, "1.0.0")}
        for label, (outcome, latest, saved, ran) in broken.items():

            class FakeRegistry(JsonHandler):
                # 최신 카드는 latest 버전, 평가 결과 목록은 saved
                def do_GET(self):
                    self.send_json(200, saved if self.path.endswith("/evaluations") else {"name": "invoice-summary", "version": latest})

            class FakePlatform(JsonHandler):
                # 기본 호출은 ran 버전으로 실행된 것처럼 답한다
                def do_POST(self):
                    self.read_json()
                    self.send_json(200, {"invocationId": "inv-1", "agentVersion": ran, "status": "succeeded",
                                         "output": {"type": "message", "content": "ok"}})

            servers = [serve(FakeRegistry, 0), serve(FakePlatform, 0)]
            for server in servers:
                threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                urls = {"agent-registry": f"http://127.0.0.1:{servers[0].server_address[1]}",
                        "platform-api": f"http://127.0.0.1:{servers[1].server_address[1]}",
                        "idp": f"http://127.0.0.1:{issuer.server_address[1]}"}
                stack = type("FakeStack", (), {"urls": urls, "internal_key": "k"})
                with mock.patch.object(evaluate, "evaluate", return_value=baseline), \
                        mock.patch.object(tune, "tune", return_value=outcome):
                    passed, _ = skeleton.check_tune(stack, {"id": "tune"})
            finally:
                for server in servers:
                    server.shutdown()
                    server.server_close()
            with self.subTest(label):
                self.assertFalse(passed)

    # token 단계는 사용자 scope보다 넓은 위임을 내주는 IdP를 통과시키지 않는다.
    # 실제 IdP stub을 띄우고, 교환 요청의 scope를 몰래 좁혀 언제나 성공하게 바꾼 클라이언트로 확인 함수만 본다.
    def test_token_check_fails_when_wider_scope_is_granted(self):
        import threading
        from unittest import mock
        from identity import client, idp
        import skeleton
        server = idp.make_server(0)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        real_exchange = client.exchange
        try:
            stack = type("FakeStack", (), {"urls": {"idp": f"http://127.0.0.1:{server.server_address[1]}"}})
            with mock.patch.object(skeleton.client, "exchange",
                                   lambda url, subject, actor, resource, scope: real_exchange(url, subject, actor, resource,
                                                                                              "tools.read")):
                passed, _ = skeleton.check_token(stack, {"id": "token"})
        finally:
            server.shutdown()
            server.server_close()
        self.assertFalse(passed)

    # token 단계는 다른 Agent를 act로 적은 위임 토큰을 통과시키지 않는다(교환 때 actor를 몰래 다른 Agent로 바꾼 클라이언트).
    def test_token_check_fails_when_delegation_names_another_agent(self):
        import threading
        from unittest import mock
        from identity import client, idp
        import skeleton
        server = idp.make_server(0)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{server.server_address[1]}"
        real_exchange = client.exchange
        try:
            stack = type("FakeStack", (), {"urls": {"idp": url}})
            with mock.patch.object(skeleton.client, "exchange",
                                   lambda u, subject, actor, resource, scope: real_exchange(
                                       u, subject, client.workload_token(url, "other-agent"), resource, scope)):
                passed, _ = skeleton.check_token(stack, {"id": "token"})
        finally:
            server.shutdown()
            server.server_close()
        self.assertFalse(passed)

    # 확인 함수가 실패를 돌려준 단계는 빨강이다(스택은 띄우지 않고 가짜로 바꿔 빠르게 본다).
    def test_failing_check_turns_red(self):
        import contextlib
        from unittest import mock
        import skeleton
        with mock.patch.object(skeleton, "Stack", contextlib.nullcontext), \
                mock.patch.dict(skeleton.CHECKS, {"register": lambda stack, step: (True, "정상"),
                                                  "token": lambda stack, step: (True, "정상"),
                                                  "invoke": lambda stack, step: (True, "정상"),
                                                  "run": lambda stack, step: (True, "정상"),
                                                  "tool": lambda stack, step: (True, "정상"),
                                                  "guard": lambda stack, step: (True, "정상"),
                                                  "trace": lambda stack, step: (True, "정상"),
                                                  "evaluate": lambda stack, step: (True, "정상"),
                                                  "tune": lambda stack, step: (True, "정상"),
                                                  "gateway": lambda stack, step: (False, "고장")}):
            results = skeleton.run_journey()
        gateway = next(r for r in results if r["id"] == "gateway")
        self.assertEqual((gateway["state"], gateway["detail"]), ("red", "고장"))
        self.assertEqual(skeleton.exit_code(results), 1)

    # gateway 단계에 정의되지 않은 시나리오 이름이 있으면 오류로 멈추지 않고 실패로 본다.
    def test_gateway_check_fails_on_unknown_scenario(self):
        import skeleton
        passed, detail = skeleton.check_gateway(None, {"scenarios": ["no-such"]})
        self.assertEqual((passed, detail), (False, "실패한 시나리오: no-such"))

    # 만든 단계가 하나라도 실패하면 종료 코드는 1이다. "아직 없음"만 있으면 0이다.
    def test_exit_code_fails_only_on_built_red_steps(self):
        import skeleton
        self.assertEqual(skeleton.exit_code([{"state": "green"}, {"state": "missing"}]), 0)
        self.assertEqual(skeleton.exit_code([{"state": "green"}, {"state": "red"}]), 1)

    # --json 출력은 단계마다 id·state를 담은 목록이다(화면과 자동 검사용).
    def test_json_output(self):
        import io
        from contextlib import redirect_stdout
        import skeleton
        out = io.StringIO()
        with redirect_stdout(out):
            code = skeleton.main(["--json"])
        self.assertEqual(code, 0)
        self.assertEqual([r["id"] for r in json.loads(out.getvalue())], STEPS)


if __name__ == "__main__":
    unittest.main()
