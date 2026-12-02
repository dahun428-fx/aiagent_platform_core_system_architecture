"""U5 실제 모델 어댑터: Agent Gateway 모델 경로 뒤의 upstream을 가짜 모델 대신 Claude(Anthropic Messages API)로 바꿀 수 있다.

네트워크는 쓰지 않는다. 단위 테스트는 가짜 SDK client를, 스택 테스트는 같은 프로세스에 띄운 가짜 Messages API 서버
(ANTHROPIC_BASE_URL)를 쓴다. 확인하는 것:
  - SDK 응답 → upstream 응답 {"content", "usage"} 변환, 거절(refusal)·오류 처리
  - 기본 스택은 여전히 가짜 모델(CI는 stub)
  - Stack(model="claude")이면 Agent 호출 답이 Claude upstream에서 온다
  - API 키는 Claude upstream 프로세스 환경에만 있다(Runtime·Agent·다른 서비스에는 없다)
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
import unittest
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

IMPL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(IMPL))
sys.path.insert(0, str(IMPL / "gateway"))
import claude_upstream  # noqa: E402
import model_route  # noqa: E402
from common import call_json, load_ref  # noqa: E402
from identity import client as idp_client  # noqa: E402
from stack import Stack  # noqa: E402

EXAMPLE = IMPL.parent / "examples" / "agents" / "ai-coach-guide"
FAKE_KEY = "test-key-" + "z" * 24  # 진짜 키 모양이 아니다(비밀값 검사에 걸리지 않게)
ANSWER = "AI코치는 사내 코칭 도우미입니다. (출처: kb://ai-coach-guide/knowledge/overview.md#1)"


class FakeMessages:
    def __init__(self, response=None, error=None):
        self.response, self.error, self.calls = response, error, []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        if self.error:
            raise self.error
        return self.response


def message(blocks, stop_reason="end_turn", usage=(12, 5)):
    return SimpleNamespace(content=[SimpleNamespace(type=t, text=x) for t, x in blocks], stop_reason=stop_reason,
                           usage=SimpleNamespace(input_tokens=usage[0], output_tokens=usage[1]))


class ReplyTests(unittest.TestCase):
    def test_maps_text_and_usage(self):
        messages = FakeMessages(message([("thinking", "내부 생각"), ("text", "첫 줄"), ("text", "둘째 줄")]))
        out = claude_upstream.reply(SimpleNamespace(messages=messages), [{"role": "user", "content": "질문"}])
        self.assertEqual(out, (200, {"content": "첫 줄\n둘째 줄", "usage": {"inputTokens": 12, "outputTokens": 5}}))
        call = messages.calls[0]
        self.assertEqual(call["model"], "claude-opus-5-5")
        self.assertEqual(call["messages"], [{"role": "user", "content": "질문"}])
        self.assertEqual(call["output_config"], {"effort": claude_upstream.EFFORT})
        self.assertNotIn("thinking", call)  # Opus 5.5는 thinking이 늘 켜져 있다. disabled나 budget은 400

    def test_refusal_is_an_answer_not_an_error(self):
        out = claude_upstream.reply(SimpleNamespace(messages=FakeMessages(message([("text", "부분 답")], "refusal"))),
                                    [{"role": "user", "content": "x"}])
        self.assertEqual(out[0], 200)
        self.assertEqual(out[1]["content"], claude_upstream.REFUSED)

    def test_status_errors_keep_retry_meaning(self):
        import anthropic
        import httpx2  # anthropic SDK의 HTTP 라이브러리
        request = httpx2.Request("POST", "https://api.invalid/v1/messages")
        for status, expect in ((529, 503), (500, 503), (429, 503), (401, 400), (400, 400)):
            response = httpx2.Response(status, request=request, json={"error": {"message": FAKE_KEY}})
            error = anthropic.APIStatusError("boom " + FAKE_KEY, response=response, body=None)
            out = claude_upstream.reply(SimpleNamespace(messages=FakeMessages(error=error)), [{"role": "user", "content": "x"}])
            self.assertEqual(out[0], expect, status)
            self.assertNotIn(FAKE_KEY, json.dumps(out[1]))  # 원문 오류(키가 섞일 수 있다)를 넘기지 않는다

    def test_connection_error_is_503(self):
        import anthropic
        import httpx2  # anthropic SDK의 HTTP 라이브러리
        request = httpx2.Request("POST", "https://api.invalid/v1/messages")
        out = claude_upstream.reply(SimpleNamespace(messages=FakeMessages(error=anthropic.APIConnectionError(request=request))),
                                    [{"role": "user", "content": "x"}])
        self.assertEqual(out[0], 503)


# 가짜 Anthropic Messages API: POST /v1/messages 에 delay초 뒤 고정 답을 준다. 받은 키·모델을 기록한다.
def fake_anthropic(delay=0.0):
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            time.sleep(delay)
            key = self.headers.get("x-api-key") or self.headers.get("authorization", "").removeprefix("Bearer ")
            seen.append({"path": self.path, "key": key, "model": body.get("model"),
                         "prompt": body["messages"][-1]["content"]})
            out = json.dumps({"id": "msg_test", "type": "message", "role": "assistant", "model": body.get("model"),
                              "content": [{"type": "text", "text": ANSWER}], "stop_reason": "end_turn",
                              "stop_sequence": None, "usage": {"input_tokens": 40, "output_tokens": 9}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, seen


def environ(pid):
    raw = Path(f"/proc/{pid}/environ").read_bytes()
    return dict(item.split("=", 1) for item in raw.decode("utf-8", "replace").split("\0") if "=" in item)


class LiveStackTests(unittest.TestCase):
    def test_default_stack_uses_fake_model(self):
        self.assertEqual(Stack().model, "fake")

    def test_claude_stack_answers_from_claude_and_key_stays_in_gateway(self):
        # 가짜 모델용 상한(5초)보다 오래 걸리는 답: 실제 모델용 상한이 모델 경로까지 이어졌는지 본다
        server, seen = fake_anthropic(delay=model_route.UPSTREAM_TIMEOUT_S + 1)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        env = {"ANTHROPIC_API_KEY": FAKE_KEY, "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{server.server_address[1]}"}
        with mock.patch.dict(os.environ, env), Stack(model="claude") as stack:
            self.assertIn("claude-model", stack.urls)
            self.assertNotIn("fake-model", stack.urls)
            sys.path.insert(0, str(IMPL / "demo"))
            from push_demo import push
            token = idp_client.user_token(stack.urls["idp"], "user-developer")
            self.assertEqual(push(stack, EXAMPLE, token)["status"], 201)
            body = {**load_ref().load("invocation"), "input": {"type": "message", "content": "AI코치가 뭐야?"}}
            body["execution"] = {**body["execution"], "timeoutMs": 20000}
            status, _, out = call_json("POST", stack.urls["platform-api"] + "/v1/agents/ai-coach-guide/invocations", body,
                                       {"Authorization": "Bearer " + idp_client.user_token(stack.urls["idp"], "user-demo"),
                                        "Idempotency-Key": uuid.uuid4().hex}, timeout=25)
            self.assertEqual(status, 200, out)
            self.assertEqual(out["output"]["content"], ANSWER)
            self.assertEqual(seen[-1]["path"], "/v1/messages")
            self.assertEqual(seen[-1]["key"], FAKE_KEY)
            self.assertEqual(seen[-1]["model"], "claude-opus-5-5")
            self.assertIn("질문: AI코치가 뭐야?", seen[-1]["prompt"])  # Agent가 만든 프롬프트가 그대로 갔다
            if not Path("/proc/self/environ").exists():
                self.skipTest("process environment check needs /proc")
            holders = sorted(name for name, proc in stack.procs.items() if FAKE_KEY in environ(proc.pid).values())
            self.assertEqual(holders, ["claude-model"])
            for name, proc in stack.procs.items():  # 주소처럼 키가 아닌 ANTHROPIC_* 값도 Claude upstream 밖으로 나가지 않는다
                if name != "claude-model":
                    self.assertFalse([k for k in environ(proc.pid) if k.startswith("ANTHROPIC_")], name)


if __name__ == "__main__":
    unittest.main()
