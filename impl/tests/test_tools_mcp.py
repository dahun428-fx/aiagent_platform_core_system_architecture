"""K5 Agent Tools: 청구서 조회 도구는 공식 MCP Python SDK로 만든 MCP 서버(2026-07-28, Streamable HTTP, 무상태)이고,
사용자 대신 그 Agent가 받은 위임 토큰(RFC 8693, 대상이 이 서버)으로만 부를 수 있다.

앞 클래스는 MCP 서버만 띄워 표준 동작(RFC 9728 메타데이터, 401·403, 라우팅 헤더)을 보고,
뒤 클래스는 스택 전체에서 Agent → Runtime(토큰 교환) → 도구 경로 → MCP 서버를 본다.
"""
import asyncio
import json
import sys
import threading
import unittest
import uuid
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.error import HTTPError

IMPL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(IMPL))
sys.path.insert(0, str(IMPL / "scenarios"))

from common import SIGNATURE_HEADER, call_json, load_ref, sign  # noqa: E402
from identity import client  # noqa: E402
import run  # noqa: E402

AGENT = "spiffe://agent-platform.local/agent/invoice-summary"
INVOICE = "청구서 INV-2026-001 / 거래처 한빛상사 / 합계 1,250,000원 / 지급 기한 2026-12-31"


# MCP 서버에 JSON-RPC 요청 하나를 직접 보낸다(SDK를 거치지 않고 헤더를 마음대로 넣어 보기 위해). (상태, 헤더, 본문)
def post_mcp(url, body, headers=None):
    req = Request(url, data=json.dumps(body).encode(), method="POST",
                  headers={"Content-Type": "application/json", "Accept": "application/json, text/event-stream", **(headers or {})})
    try:
        with urlopen(req, timeout=5) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, json.loads(resp.read() or b"null")
    except HTTPError as exc:
        raw = exc.read()
        return exc.code, {k.lower(): v for k, v in exc.headers.items()}, json.loads(raw) if raw else None


# 공식 MCP SDK 클라이언트로 토큰을 붙여 도구 목록과 도구 호출 결과를 받는다.
def sdk_call(url, token, name, arguments):
    import httpx2
    from mcp import Client
    from mcp.client.streamable_http import streamable_http_client

    async def go():
        async with httpx2.AsyncClient(headers={"Authorization": "Bearer " + token}) as http:
            async with Client(streamable_http_client(url, http_client=http)) as mcp:
                tools = await mcp.list_tools()
                return [t.name for t in tools.tools], await mcp.call_tool(name, arguments)
    return asyncio.run(go())


class InvoiceMcpServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from identity import idp
        from tools import invoice_mcp
        cls.idp = idp.make_server(0)
        threading.Thread(target=cls.idp.serve_forever, daemon=True).start()
        cls.idp_url = f"http://127.0.0.1:{cls.idp.server_address[1]}"
        cls.mcp = invoice_mcp.start(cls.idp_url)
        cls.url = cls.mcp.url  # MCP 엔드포인트이자 위임 토큰의 대상(resource)

    @classmethod
    def tearDownClass(cls):
        cls.mcp.close()
        cls.idp.shutdown()
        cls.idp.server_close()

    # 사용자 user-demo 대신 invoice-summary Agent가 resource에만 쓰는 위임 토큰
    def delegated(self, resource=None, scope="tools.read"):
        user = client.user_token(self.idp_url, "user-demo")
        return client.exchange(self.idp_url, user, client.workload_token(self.idp_url, "invoice-summary"),
                               resource or self.url, scope)

    # RFC 9728 Protected Resource Metadata: 이 서버(resource)와 토큰을 발급하는 IdP, 필요한 scope를 알려 준다.
    def test_protected_resource_metadata(self):
        base, path = self.url.rsplit("/", 1)
        status, _, meta = call_json("GET", f"{base}/.well-known/oauth-protected-resource/{path}")
        self.assertEqual(status, 200)
        self.assertEqual((meta["resource"], meta["authorization_servers"]), (self.url, [self.idp_url]))
        self.assertIn("tools.read", meta["scopes_supported"])

    # 토큰이 없으면 401이고, WWW-Authenticate의 resource_metadata로 어디서 토큰을 받는지 알려 준다(MCP 인증, RFC 9728).
    def test_missing_token_is_401_with_resource_metadata(self):
        status, headers, _ = post_mcp(self.url, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        self.assertEqual(status, 401)
        self.assertIn('resource_metadata="', headers["www-authenticate"])
        self.assertIn("/.well-known/oauth-protected-resource", headers["www-authenticate"])

    # 이 서버를 대상으로 하지 않은 토큰은 받지 않는다: 정문 API용 사용자 토큰(token passthrough), 다른 도구용 위임 토큰,
    # 대신 일하는 Agent(act)가 없는 토큰, 같은 키로 서명했어도 access token(typ at+jwt)이 아닌 JWT(예: ID 토큰).
    def test_tokens_not_issued_for_this_server_are_rejected(self):
        import jwt
        issuer = self.idp.RequestHandlerClass.issuer
        no_actor = issuer.sign("user-demo", self.url, "x", 60, scope="tools.read", tenant_id="tenant-demo")
        claims = jwt.decode(self.delegated(), options={"verify_signature": False})
        not_access = jwt.encode(claims, issuer.key, algorithm="RS256", headers={"typ": "JWT", "kid": issuer.kid})
        tokens = {"platform user token": client.user_token(self.idp_url, "user-demo"),
                  "other tool": self.delegated("urn:agent-platform:tool:tool-search"), "no actor": no_actor,
                  "not an access token": not_access}
        for label, token in tokens.items():
            with self.subTest(label):
                status, _, _ = post_mcp(self.url, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                                        {"Authorization": "Bearer " + token})
                self.assertEqual(status, 401)

    # 위임 토큰이라도 tools.read scope가 없으면 403(insufficient_scope).
    def test_token_without_tools_read_is_403(self):
        status, headers, _ = post_mcp(self.url, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                                      {"Authorization": "Bearer " + self.delegated(scope="models.invoke")})
        self.assertEqual(status, 403)
        self.assertIn("insufficient_scope", headers["www-authenticate"])

    # 2026-07-28 무상태 요청: Mcp-Method 헤더가 본문의 method와 다르면 본문을 믿지 않고 400으로 거부한다.
    def test_routing_header_must_match_body(self):
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "invoice-lookup", "arguments": {"query": "INV-2026-001"},
                           "_meta": {"io.modelcontextprotocol/protocolVersion": "2026-07-28"}}}
        status, _, _ = post_mcp(self.url, body, {"Authorization": "Bearer " + self.delegated(),
                                                 "MCP-Protocol-Version": "2026-07-28", "Mcp-Method": "tools/list",
                                                 "Mcp-Name": "invoice-lookup"})
        self.assertEqual(status, 400)

    # 공식 SDK 클라이언트로: 도구 목록에 invoice-lookup이 있고, 부르면 청구서 기록(지급 상태 포함)을 돌려준다.
    # 감사 기록에는 누가(사용자) 누구를 통해(Agent) 어떤 도구를 불렀는지와 라우팅 헤더가 남는다.
    def test_sdk_client_calls_invoice_lookup(self):
        names, result = sdk_call(self.url, self.delegated(), "invoice-lookup", {"query": "INV-2026-001"})
        self.assertIn("invoice-lookup", names)
        self.assertFalse(result.is_error)
        self.assertIn("미지급", result.content[0].text)
        record = self.mcp.audit[-1]
        self.assertEqual({k: record.get(k) for k in ("method", "name", "subject", "actor", "tenantId")},
                         {"method": "tools/call", "name": "invoice-lookup", "subject": "user-demo", "actor": AGENT,
                          "tenantId": "tenant-demo"})


class McpToolPathTests(unittest.TestCase):
    """스택 전체: 정문 → Runtime(위임 토큰 교환) → 도구 경로 → MCP 서버."""

    @classmethod
    def setUpClass(cls):
        from stack import Stack
        cls.stack = Stack().__enter__()
        card = json.loads((IMPL / "factory" / "invoice-summary.card.json").read_text(encoding="utf-8"))
        call_json("POST", cls.stack.urls["agent-registry"] + "/v1/agents", card)  # 이미 있으면 409라 괜찮다

    @classmethod
    def tearDownClass(cls):
        cls.stack.close()

    # 이번 trace로 MCP 서버에 남은 감사 기록
    def mcp_records(self, trace):
        return run.trace_records(self.stack, "invoice-mcp", trace.split("-")[1])

    # invoice-summary는 청구서 번호로 MCP 도구를 불러 그 결과를 요약한다. MCP 서버가 받은 토큰은 사용자 대신 그 Agent가 받은 위임 토큰이다.
    def test_agent_calls_mcp_tool_with_delegated_token(self):
        trace = run.new_traceparent()
        auth = {"Authorization": "Bearer " + client.user_token(self.stack.urls["idp"], "user-demo")}
        body = {**load_ref().load("invocation"), "input": {"type": "message", "content": INVOICE}}
        status, _, result = call_json("POST", self.stack.urls["platform-api"] + "/v1/agents/invoice-summary/invocations", body,
                                      {**auth, "Idempotency-Key": "test-" + uuid.uuid4().hex, "traceparent": trace})
        self.assertEqual(status, 200)
        self.assertIn("미지급", result["output"]["content"])
        records = self.mcp_records(trace)
        self.assertEqual([(r["method"], r["name"], r["subject"], r["actor"], r["scope"]) for r in records],
                         [("tools/call", "invoice-lookup", "user-demo", AGENT, "tools.read")])  # 도구에 필요한 scope만

    # 도구 경로에 위임 토큰 없이, 또는 정문용 사용자 토큰을 그대로 실어 MCP 도구를 부르면 403이고 MCP 서버는 도구를 실행하지 않는다.
    def test_tool_route_needs_delegated_token(self):
        ref = load_ref()
        user = client.user_token(self.stack.urls["idp"], "user-demo")
        cases = (("missing", {}, "Delegated token is required for this tool"),
                 ("platform token", {"Authorization": "Bearer " + user}, "Tool rejected the delegated token"))
        for label, headers, detail in cases:
            with self.subTest(label):
                trace = run.new_traceparent()
                body = {"invocationId": "inv-" + uuid.uuid4().hex, "toolId": "invoice-lookup", "version": "1.0.0",
                        "arguments": {"query": "INV-2026-001"}, "identity": {**ref.load("identity"), "agentId": "invoice-summary"},
                        "policy": ref.load("policy"), "idempotencyKey": "test-" + uuid.uuid4().hex, "traceparent": trace}
                status, _, problem = call_json("POST", self.stack.urls["tool-route"] + "/v1/tool-invocations", body,
                                               {SIGNATURE_HEADER: sign(self.stack.internal_key, body), "traceparent": trace,
                                                **headers})
                self.assertEqual((status, problem["code"], problem["detail"]), (403, "FORBIDDEN", detail))
                self.assertEqual(self.mcp_records(trace), [])


if __name__ == "__main__":
    unittest.main()
