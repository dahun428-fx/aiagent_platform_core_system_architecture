"""Agent Gateway 도구 경로를 별도 HTTP 서비스로 띄운다 (contracts/tool-gateway.openapi.json 의 invokeTool).

POST /v1/tool-invocations    tool-invoke 를 받아 tool-result 를 돌려준다. 실패하면 Problem Details.
                             X-Internal-Signature 헤더(Platform이 공유 비밀값으로 만든 서명)가 맞아야 한다.
POST /_approvals             승인 기록(approval) 하나를 저장한다 (로컬 시나리오용. 승인 서비스가 생기면 그쪽으로 옮긴다)
GET  /_audit                 이 프로세스가 남긴 감사 기록 (로컬 시나리오 확인용)
GET  /health/ready           기동 확인

승인된 도구만 실행한다: 등록된 도구(이름·버전)이고, 정책이 그 자원을 허용해야 한다.
쓰기 도구는 이 호출에 묶인 승인(tenant·invocationId·요청 digest·정책 버전·만료)이 있어야 한다.
같은 멱등성 키는 PostgreSQL effect ledger(ledger.py)로 한 번만 실행한다. 이 프로세스를 재시작해도 기록이 남는다.
쓰기 도구의 응답을 잃으면 결과를 unknown_outcome으로 저장하고 다시 실행하지 않는다.
upstream 은 --upstream 으로 받은 가짜 도구 서버, DB 주소는 환경 변수 IMPL_DATABASE_URL, 서명 키는 IMPL_INTERNAL_KEY.

MCP 도구(protocol mcp, 지금은 청구서 조회 invoice-lookup)는 --mcp 로 받은 MCP 서버를 공식 MCP SDK 클라이언트로 부른다(tools/call).
이때 Runtime이 요청 헤더 Authorization에 실어 보낸 위임 토큰(RFC 8693, 대상이 그 MCP 서버)을 그대로 MCP 서버에 내고,
토큰 검증은 MCP 서버(resource server)가 한다. 토큰이 없으면 MCP 서버를 부르지 않고 403, MCP 서버가 거부해도 403이다.

Guardrails 도구 집행 지점(K6): 도구가 돌려준 결과를 Agent에 넘기기 전에 --guard 로 받은 공통 검사 서비스에 묻는다.
거부면(예: 결과에 심긴 지시) 결과를 저장하지 않고 403이다. 읽기 도구만 해당한다(쓰기 결과는 이미 외부에 효과를 남겼다).
"""
from __future__ import annotations

import argparse
import hmac
import os
import sys
import threading
import uuid
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import anyio  # noqa: E402
import httpx2  # noqa: E402
from mcp import Client  # noqa: E402
from mcp.client.streamable_http import streamable_http_client  # noqa: E402

from common import (DATABASE_ENV, KEY_ENV, SIGNATURE_HEADER, TIMEOUT_HEADER, JsonHandler, ResponseLost,  # noqa: E402
                    call_json, guard_check, load_ref, same_trace, serve, sign)
import telemetry  # noqa: E402
from telemetry import GEN_AI, SpanKind  # noqa: E402
from ledger import EffectLedger  # noqa: E402
import psycopg  # noqa: E402
from psycopg.types.json import Jsonb  # noqa: E402
from model_route import UPSTREAM_TIMEOUT_S, upstream_budget  # noqa: E402

ref = load_ref()
# 처음부터 있는 도구(builtin): 예제 fixture의 tool-search 0.1.0(읽기)과, 같은 모양의 쓰기 도구 tool-ticket 0.1.0.
# 그 밖의 도구는 도구 등록 API(POST /v1/tools)로 등록하고 PostgreSQL 표 tool_registry에 둔다(worker끼리 같은 목록).
SEARCH = ref.load("tool-descriptor")
TICKET = {**SEARCH, "toolId": "tool-ticket", "resource": "tool-ticket", "effect": "write", "allowedScopes": ["tools.write"]}
# 청구서 조회: MCP 서버(impl/tools/invoice_mcp.py)의 도구. 위임 토큰으로만 부른다.
INVOICE = {**SEARCH, "toolId": "invoice-lookup", "version": "1.0.0", "protocol": "mcp", "resource": "invoice-lookup"}
TOOLS = {(d["toolId"], d["version"]): d for d in [SEARCH, TICKET, INVOICE]}
REGISTRATION_FIELDS = {"endpoint", "kind"}  # 등록 기록에서 tool-descriptor 계약 밖의 필드: upstream 주소, 처리 방식
KINDS = {"retrieval"}  # retrieval: 계약 retrieval-request로 부르는 검색 서비스(knowledgeId는 호출한 Agent)
NO_RESULTS = "검색 결과 없음"
REGISTRY_SCHEMA = """
CREATE TABLE IF NOT EXISTS tool_registry (
    tool_id text NOT NULL,
    version text NOT NULL,
    record  jsonb NOT NULL,
    PRIMARY KEY (tool_id, version)
)"""


class ToolRegistry:
    """등록된 도구: builtin(TOOLS) + tool_registry 표. 기록 = tool-descriptor + endpoint + kind."""

    def __init__(self, url):
        self.url = url
        with self.connect() as conn:
            conn.execute(REGISTRY_SCHEMA)

    def connect(self):
        return psycopg.connect(self.url, autocommit=True, connect_timeout=5)

    # 등록 기록을 검사하고 넣는다. 같은 (도구, 버전)이 있으면(builtin 포함) False.
    def add(self, record):
        if not isinstance(record, dict) or not isinstance(record.get("endpoint"), str) or record.get("kind") not in KINDS:
            raise ref.Fault(422, "VALIDATION_ERROR", "endpoint and kind (retrieval) are required")
        ref.validate("tool-descriptor", {k: v for k, v in record.items() if k not in REGISTRATION_FIELDS})
        if (record["toolId"], record["version"]) in TOOLS:
            return False
        with self.connect() as conn:
            return conn.execute("INSERT INTO tool_registry (tool_id, version, record) VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
                                (record["toolId"], record["version"], Jsonb(record))).rowcount == 1

    def get(self, tool_id, version):
        if (tool_id, version) in TOOLS:
            return TOOLS[(tool_id, version)]
        with self.connect() as conn:
            row = conn.execute("SELECT record FROM tool_registry WHERE tool_id = %s AND version = %s", (tool_id, version)).fetchone()
        return row[0] if row else None

    # 목록에는 upstream 주소를 넣지 않는다.
    def all(self):
        with self.connect() as conn:
            rows = [r for (r,) in conn.execute("SELECT record FROM tool_registry ORDER BY tool_id, version").fetchall()]
        return [dict(d) for d in TOOLS.values()] + [{k: v for k, v in r.items() if k != "endpoint"} for r in rows]
# 도구 → 가짜 도구 서버의 경로
UPSTREAM_PATHS = {"tool-search": "/v1/search", "tool-ticket": "/v1/tickets"}
# unknown_outcome 결과에 넣는 설명(tool-result 계약상 output.content가 비어 있으면 안 된다)
UNKNOWN_CONTENT = "Tool upstream response was lost; the write may or may not have happened and was not retried"
# 이보다 오래된 pending은 실행하던 프로세스가 죽은 것으로 본다. 살아 있는 실행은 upstream을 UPSTREAM_TIMEOUT_S보다
# 오래 기다리지 않으므로, 그 위에 1초 여유를 둔다.
PENDING_STALE_S = UPSTREAM_TIMEOUT_S + 1


# tool-result 하나를 만든다(succeeded 또는 unknown_outcome).
def tool_result(body, trace, status, content):
    out = {"invocationId": body["invocationId"], "toolId": body["toolId"], "status": status,
           "output": {"content": content}, "traceparent": trace}
    ref.validate("tool-result", out)
    return out


# 승인이 가리키는 대상(subjectDigest): 어떤 도구(이름·버전)를 어떤 인자로 부르는가.
# 승인한 뒤 인자를 바꾸면 digest가 달라져 그 승인으로는 실행할 수 없다.
def subject_digest(body):
    return ref.canonical_digest({k: body[k] for k in ("toolId", "version", "arguments")})


# ExceptionGroup을 풀어 안쪽 예외들을 돌려준다.
def leaves(exc):
    if isinstance(exc, BaseExceptionGroup):
        return [leaf for inner in exc.exceptions for leaf in leaves(inner)]
    return [exc]


# MCP 서버의 도구 하나를 공식 MCP SDK 클라이언트로 부르고 결과 텍스트를 돌려준다. budget(초) 안에 끝나지 않으면 504.
# SDK는 HTTP 401·403을 일반 오류로 바꾸므로, 응답 상태는 httpx 응답 훅으로 직접 본다.
# 프록시·CA 같은 환경 변수는 쓰지 않는다(trust_env=False): MCP 서버는 내부 주소다.
def call_mcp(url, token, traceparent, name, arguments, budget):
    statuses = []

    async def note(response):
        statuses.append(response.status_code)

    async def go():
        with anyio.fail_after(budget):
            async with httpx2.AsyncClient(headers={"Authorization": "Bearer " + token, "traceparent": traceparent},
                                          event_hooks={"response": [note]}, trust_env=False) as http:
                async with Client(streamable_http_client(url, http_client=http)) as mcp:
                    return await mcp.call_tool(name, arguments)

    try:
        result = anyio.run(go)
    except TimeoutError:
        raise ref.Fault(504, "UPSTREAM_TIMEOUT", "Tool upstream timed out") from None
    except Exception as exc:  # SDK는 오류를 TaskGroup의 ExceptionGroup으로 감싸서 던진다
        if any(code in (401, 403) for code in statuses):
            raise ref.Fault(403, "FORBIDDEN", "Tool rejected the delegated token") from None
        if any(isinstance(e, httpx2.ConnectError) for e in leaves(exc)):
            raise ref.Fault(503, "UPSTREAM_UNAVAILABLE", "Tool upstream unreachable") from None
        raise ref.Fault(502, "UPSTREAM_ERROR", "Tool upstream returned an invalid response") from None
    if result.is_error or not result.content or not getattr(result.content[0], "text", ""):
        raise ref.Fault(502, "UPSTREAM_ERROR", "Tool upstream returned an error")
    return result.content[0].text


class CredentialBroker(ref.CredentialBroker):
    """참조 구현의 Credential Broker에서 발급(issue)만 바꾼 것. 참조 구현은 tool-search·tools.read만 발급하므로,
    이 경로에 등록된 도구(ToolRegistry)와 그 도구의 scope로 넓힌다. 소비(consume)와 lease 모양은 그대로다."""

    tools = None  # ToolRegistry. ToolRoute가 넣는다

    def issue(self, request, policy, traceparent=None):
        ref.validate("credential-request", request)
        identity = request["identity"]
        tool = self.tools.get(request["toolId"], request["toolVersion"])
        for scope in request["scopes"]:
            ref.authorize(identity, policy, scope, self.now())
        # 정책 결정이 같고, 정책이 허용한 자원이고, 등록된 도구의 자원·scope와 정확히 맞아야 발급한다.
        if (tool is None or request["policyDecisionId"] != policy["decisionId"]
                or request["resource"] not in policy["allowedResources"] or request["resource"] != tool["resource"]
                or set(request["scopes"]) != set(tool["allowedScopes"])):
            raise ref.Fault(403, "FORBIDDEN", "Credential audience or scope denied")
        # 가짜 lease만 만든다. 실제 자격증명은 없다.
        credential_ref = "lease-" + uuid.uuid4().hex
        deadline = min(self.now() + timedelta(seconds=60), ref.expiration(policy["expiresAt"]))
        lease = {"credentialRef": credential_ref, "audience": request["resource"], "scopes": request["scopes"],
                 "expiresAt": deadline.isoformat(), "nonExportable": True}
        with self.lock:
            self.leases[credential_ref] = {"lease": lease, "workload": identity["workloadId"],
                                           "invocation": request["invocationId"], "consumed": False}
        self.record("credential-broker", traceparent, {"decisionId": policy["decisionId"]})
        return dict(lease)


class ToolRoute:
    """도구 경로의 실제 처리 로직. HTTP 처리와 분리해 두어 테스트에서 바로 부를 수 있다."""

    def __init__(self, upstream, key, database_url, mcp_url=None, guard_url=None):
        self.upstream = upstream.rstrip("/")
        self.mcp_url = mcp_url  # MCP 도구를 둔 MCP 서버의 엔드포인트
        self.guard_url = guard_url  # Guardrails 공통 검사 서비스(도구 집행 지점)
        self.key = key  # Platform과 공유하는 서명 키
        self.ledger = EffectLedger(database_url)
        self.audit = []
        self.lock = threading.Lock()
        # 자격증명 발급·소비는 참조 구현의 Credential Broker를 이 프로세스 안에서 그대로 쓴다(네트워크 분리는 후속 조각).
        self.broker = CredentialBroker(self.record)
        self.tools = self.broker.tools = ToolRegistry(database_url)

    # 감사 기록 한 줄. 허용한 필드만 남겨서 도구 인자 같은 내용이 기록에 섞이지 않게 한다.
    def record(self, component, traceparent, fields):
        allowed = {"tenantId", "decisionId", "toolId", "outcome"}
        with self.lock:
            self.audit.append({"component": component, "traceparent": traceparent,
                               **{k: v for k, v in fields.items() if k in allowed}})

    # 도구 호출 한 번: 서명 → 입력 검사 → 도구 승인 → 권한 → 쓰기 승인 → 멱등성(ledger) → 자격증명 → upstream 실행 → 결과 저장.
    # 결과가 None이면 같은 키 요청이 아직 실행 중이라는 뜻이다(HTTP 202).
    # 도구 호출 한 번을 OTel span(GenAI 규약 execute_tool {도구})으로 감싼다. 부모는 헤더의 traceparent(Runtime의 invoke_agent span).
    # MCP 도구면 SDK 클라이언트가 이 span 아래에 자기 span을 만들고, trace context를 요청 _meta에 실어 MCP 서버 span까지 잇는다.
    def invoke(self, body, header_key, traceparent, signature, timeout_header=None, authorization=None):
        tool_id = body.get("toolId") if isinstance(body, dict) else None
        with telemetry.span(f"execute_tool {tool_id}", traceparent, SpanKind.INTERNAL,
                            {GEN_AI.GEN_AI_OPERATION_NAME: "execute_tool", GEN_AI.GEN_AI_TOOL_NAME: str(tool_id)}):
            return self.handle(body, header_key, traceparent, signature, timeout_header, authorization)

    def handle(self, body, header_key, traceparent, signature, timeout_header=None, authorization=None):
        # 0) 서명 확인. 없거나 틀리면 본문의 identity·policy를 믿을 수 없으므로 아무것도 하지 않고 403.
        if not signature or not hmac.compare_digest(signature, sign(self.key, body)):
            raise ref.Fault(403, "FORBIDDEN", "Internal signature missing or invalid")
        # 1) tool-invoke 계약 검사. 헤더의 Idempotency-Key와 본문의 idempotencyKey가 다르면 어느 쪽을 믿을지 모르므로 거부한다.
        ref.validate("tool-invoke", body)
        if header_key is not None and header_key != body["idempotencyKey"]:
            raise ref.Fault(422, "VALIDATION_ERROR", "Idempotency-Key header and body differ")
        if traceparent is not None and not same_trace(traceparent, body["traceparent"]):
            raise ref.Fault(422, "VALIDATION_ERROR", "traceparent header and body differ")
        budget = upstream_budget(timeout_header)
        identity, policy, trace = body["identity"], body["policy"], body["traceparent"]
        # 2) 호출마다 권한을 다시 검사한다(tenant, 정책 만료). 도구가 요구하는 scope(읽기 tools.read, 쓰기 tools.write)를 본다.
        tool = self.tools.get(body["toolId"], body["version"])
        for scope in tool["allowedScopes"] if tool else ["tools.read"]:
            ref.authorize(identity, policy, scope)
        # 3) 승인된 도구인가: 등록돼 있고, 정책이 그 자원을 허용해야 한다.
        if tool is None or tool["resource"] not in policy["allowedResources"]:
            raise ref.Fault(403, "FORBIDDEN", "Tool not approved")
        # MCP 도구는 사용자 대신 이 Agent가 받은 위임 토큰이 있어야 부른다. 토큰 검증은 MCP 서버가 한다.
        token = authorization[len("Bearer "):] if authorization and authorization.startswith("Bearer ") else None
        if tool["protocol"] == "mcp" and not token:
            raise ref.Fault(403, "FORBIDDEN", "Delegated token is required for this tool")
        # 쓰기 도구는 이 호출에 묶인 승인이 있어야 한다: 같은 tenant, 같은 invocationId, 같은 요청(digest), 같은 정책 버전, 만료 전.
        # shortcut: 승인 기록은 /_approvals로 바로 넣는다. 승인자 권한(reviewer role) 검사는 승인 API(submitApproval)를 만들 때 넣는다.
        if tool["effect"] == "write":
            approval = self.ledger.load_approval(body["approvalId"]) if "approvalId" in body else None
            if approval is None:
                raise ref.Fault(403, "FORBIDDEN", "Write tool requires approval")
            ref.verify_approval(approval, identity["tenantId"], body["invocationId"], subject_digest(body),
                                policy["policyVersion"])
        # 4) 멱등성. 키는 누가(tenant·principal·Agent) 어떤 도구(이름·버전)를 어떤 키로 불렀는지에 묶는다.
        #    같은 업무 효과인지는 인자와 대상 자원으로 판단한다(trace·정책 증거는 매번 위에서 다시 검사하므로 digest에 넣지 않는다).
        # shortcut: tool-invoke 계약에 Agent 버전이 없어 Agent id로 묶는다. 계약에 버전이 들어오면 키에 더한다.
        ledger_key = (identity["tenantId"], identity.get("principalId", identity["workloadId"]), identity["agentId"],
                      body["toolId"], body["version"], body["idempotencyKey"])
        digest = ref.canonical_digest({"arguments": body["arguments"], "resource": tool["resource"]})
        state, stored = self.ledger.claim(ledger_key, digest, PENDING_STALE_S)
        # 실행하던 프로세스가 죽어 pending이 오래 남았다. 쓰기는 실행됐는지 모르므로 unknown_outcome으로 확정하고,
        # 읽기는 줄을 지우고 다시 claim한다(다시 실행해도 외부에 남는 효과가 없다).
        if state == "stale" and tool["effect"] == "write":
            result = tool_result(body, trace, "unknown_outcome", UNKNOWN_CONTENT)
            self.ledger.finish(ledger_key, result)
            self.record("tool-gateway", trace, {"toolId": body["toolId"], "tenantId": identity["tenantId"],
                                                "outcome": "unknown_outcome"})
            return result
        if state == "stale":
            self.ledger.release_stale(ledger_key, stored)
            state, stored = self.ledger.claim(ledger_key, digest, PENDING_STALE_S)
        if state == "conflict":
            raise ref.Fault(409, "CONFLICT", "Idempotency key reused for different request")
        if state == "done":
            self.record("tool-gateway", trace, {"toolId": body["toolId"], "tenantId": identity["tenantId"], "outcome": "replayed"})
            return {**stored, "traceparent": trace}
        if state in ("pending", "stale"):  # 다시 claim해도 stale이면(거의 없는 경우) 처리 중으로 답한다
            return None
        # 5) 이 요청이 실행 권리를 얻었다. upstream이 요청을 받지 못한 것이 확실한 실패면 줄을 지워(release)
        #    같은 키로 다시 시도할 수 있게 한다. 쓰기 도구의 응답을 잃은 경우는 execute가 unknown_outcome 결과를 돌려준다.
        try:
            result = self.execute(body, tool, policy, trace, budget, token)
            # Guardrails 도구 집행 지점: 읽기 도구의 결과를 Agent에 넘기기 전에 검사한다. 거부면 저장하지 않고(release) 403.
            if tool["effect"] != "write":
                guard_check(self.guard_url, "tool", result["output"]["content"], identity, trace)
        except BaseException:
            self.ledger.release(ledger_key)
            raise
        self.ledger.finish(ledger_key, result)
        outcome = "executed" if result["status"] == "succeeded" else "unknown_outcome"
        self.record("tool-gateway", trace, {"toolId": body["toolId"], "tenantId": identity["tenantId"], "outcome": outcome})
        return result

    # 자격증명을 발급·소비하고 가짜 도구 서버를 한 번 부른다. 실패는 계약 0.2.0대로 504·503·502로 나눈다.
    # 쓰기 도구는 요청을 보낸 뒤의 실패(시간 초과, 답 없이 끊김, 이상한 답)면 실행됐는지 알 수 없으므로
    # 오류 대신 unknown_outcome 결과를 돌려준다. 보내기 전의 연결 실패만 503(실행 안 됨이 확실)이다.
    # shortcut: 도구 호출은 재시도하지 않는다. 앱이나 Runtime이 같은 키로 다시 보내면 ledger가 중복을 막아 준다.
    #           unknown_outcome을 실제 결과로 확정하는 reconciliation은 2단계(Runtime)에서 한다.
    def execute(self, body, tool, policy, trace, budget, token=None):
        identity = body["identity"]
        lease = self.broker.issue({"identity": identity, "toolId": body["toolId"], "toolVersion": body["version"],
                                   "resource": tool["resource"], "scopes": tool["allowedScopes"],
                                   "policyDecisionId": policy["decisionId"], "invocationId": body["invocationId"]},
                                  policy, trace)
        self.broker.consume(lease["credentialRef"], identity["workloadId"], body["invocationId"], tool["resource"])
        write = tool["effect"] == "write"
        if tool.get("kind") == "retrieval":
            return tool_result(body, trace, "succeeded", self.retrieve(body, tool, policy, trace, budget))
        if tool["protocol"] == "mcp":  # 읽기 도구라 실패하면 오류로 돌려준다(unknown_outcome은 쓰기 도구에만)
            return tool_result(body, trace, "succeeded", call_mcp(self.mcp_url, token, trace, body["toolId"], body["arguments"], budget))

        try:
            status, _, out = call_json("POST", self.upstream + UPSTREAM_PATHS[body["toolId"]], body["arguments"],
                                       timeout=budget)
        except (TimeoutError, ResponseLost, ValueError) as exc:
            if write:
                return tool_result(body, trace, "unknown_outcome", UNKNOWN_CONTENT)
            if isinstance(exc, TimeoutError):
                raise ref.Fault(504, "UPSTREAM_TIMEOUT", "Tool upstream timed out") from None
            if isinstance(exc, ResponseLost):
                raise ref.Fault(503, "UPSTREAM_UNAVAILABLE", "Tool upstream unreachable") from None
            raise ref.Fault(502, "UPSTREAM_ERROR", "Tool upstream returned an invalid response") from None
        except ConnectionError:
            raise ref.Fault(503, "UPSTREAM_UNAVAILABLE", "Tool upstream unreachable") from None
        try:
            if status != 200:
                raise ref.Fault(502, "UPSTREAM_ERROR", "Tool upstream returned an error")
            output = {"content": out["content"]}
            ref.validate("tool-output", output)
        except (KeyError, TypeError, ref.Fault):
            if write:
                return tool_result(body, trace, "unknown_outcome", UNKNOWN_CONTENT)
            raise ref.Fault(502, "UPSTREAM_ERROR", "Tool upstream returned an invalid response") from None
        return tool_result(body, trace, "succeeded", output["content"])


    # 검색 도구: 계약 retrieval-request를 서명해 검색 서비스에 보낸다. knowledgeId는 인자가 아니라 호출한 Agent다
    # (Agent가 다른 Agent의 자료를 고를 수 없다). 받은 문서는 하나씩 Guardrails rag 지점에 묻고, 거부된 문서는 뺀다.
    def retrieve(self, body, tool, policy, trace, budget):
        query = body["arguments"].get("query")
        if not isinstance(query, str) or not query.strip():
            raise ref.Fault(422, "VALIDATION_ERROR", "kb-search needs a query")
        request = {"query": query, "knowledgeId": body["identity"]["agentId"], "identity": body["identity"], "policy": policy,
                   "traceparent": trace, "limit": 3}
        try:
            status, _, out = call_json("POST", tool["endpoint"].rstrip("/") + "/v1/retrievals", request,
                                       {SIGNATURE_HEADER: sign(self.key, request)}, timeout=budget)
        except TimeoutError:
            raise ref.Fault(504, "UPSTREAM_TIMEOUT", "Tool upstream timed out") from None
        except ConnectionError:
            raise ref.Fault(503, "UPSTREAM_UNAVAILABLE", "Tool upstream unreachable") from None
        try:
            if status != 200:
                raise ref.Fault(502, "UPSTREAM_ERROR", "Tool upstream returned an error")
            ref.validate("retrieval", out)
        except ref.Fault:
            raise ref.Fault(502, "UPSTREAM_ERROR", "Tool upstream returned an invalid response") from None
        kept = []
        for doc in out["documents"]:
            try:
                guard_check(self.guard_url, "rag", doc["content"], body["identity"], trace,
                            classification=policy["classification"], documentClassification=doc["classification"])
            except ref.Fault as exc:
                if exc.status != 403:
                    raise  # 검사 서비스 장애는 통과시키지 않는다(fail closed)
                continue
            kept.append(doc)
        return "\n\n".join(f"[{i}] {d['content']}\n(출처: {d['citation']})" for i, d in enumerate(kept, 1)) or NO_RESULTS


# HTTP 서버를 만든다. port 0이면 OS가 빈 포트를 골라 준다.
def make_server(upstream, key, database_url, port=0, mcp_url=None, guard_url=None):
    route = ToolRoute(upstream, key, database_url, mcp_url, guard_url)

    class Handler(JsonHandler):
        # GET: 기동 확인과 감사 기록 조회만 있다.
        def do_GET(self):
            if self.path == "/health/ready":
                self.send_json(200, {"status": "ok"})
            elif self.path == "/_audit":
                with route.lock:
                    self.send_json(200, list(route.audit))
            elif self.path == "/v1/tools":
                self.send_json(200, route.tools.all())
            else:
                self.send_json(404, ref.Fault(404, "NOT_FOUND", "Unknown path").problem(), "application/problem+json")

        # POST: 도구 호출. 같은 키가 실행 중이면 본문 없는 202와 Retry-After, 오류는 Problem Details.
        #       /_approvals 는 승인 기록 저장(로컬 시나리오용).
        def do_POST(self):
            trace = self.headers.get("traceparent")
            try:
                if self.path == "/v1/tools":  # 도구 등록(서명 필요: 플랫폼 운영자만)
                    record = self.read_json()
                    signature = self.headers.get(SIGNATURE_HEADER)
                    if not signature or not hmac.compare_digest(signature, sign(route.key, record)):
                        raise ref.Fault(403, "FORBIDDEN", "Internal signature missing or invalid")
                    if not route.tools.add(record):
                        raise ref.Fault(409, "CONFLICT", "Tool version already registered")
                    self.send_json(201, {k: v for k, v in record.items() if k != "endpoint"})
                    return
                if self.path == "/_approvals":
                    approval = self.read_json()
                    ref.validate("approval", approval)
                    route.ledger.save_approval(approval)
                    self.send_json(200, approval)
                    return
                if self.path != "/v1/tool-invocations":
                    raise ref.Fault(404, "NOT_FOUND", "Unknown path")
                out = route.invoke(self.read_json(), self.headers.get("Idempotency-Key"), trace,
                                   self.headers.get(SIGNATURE_HEADER), self.headers.get(TIMEOUT_HEADER),
                                   self.headers.get("Authorization"))
                if out is None:
                    self.send_response(202)
                    self.send_header("Retry-After", "1")
                    self.send_header("Content-Length", "0")
                    if trace:
                        self.send_header("traceparent", trace)
                    self.end_headers()
                    return
                self.send_json(200, out, headers={"traceparent": out["traceparent"]})
            except ref.Fault as exc:
                self.send_json(exc.status, exc.problem(trace), "application/problem+json")
            except (ValueError, TypeError):
                self.send_json(400, ref.Fault(400, "VALIDATION_ERROR", "Malformed request").problem(trace),
                               "application/problem+json")

    return serve(Handler, port)


# 단독 실행: 첫 줄에 포트 번호를 출력한다. stack.py가 이 줄을 읽어 주소를 안다.
if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--name", default="tool-route", help="span의 service.name(worker마다 다르게)")
    parser.add_argument("--upstream", required=True)
    parser.add_argument("--mcp", help="MCP 도구를 둔 MCP 서버의 엔드포인트")
    parser.add_argument("--guard", help="Guardrails 공통 검사 서비스")
    parser.add_argument("--port", type=int, default=0)
    args = parser.parse_args()
    telemetry.setup(args.name)  # IMPL_OTLP_ENDPOINT가 있으면 span을 로컬 수집기로 보낸다
    # 서명 키와 DB 주소가 없으면 안전하게 동작할 수 없으므로 아예 뜨지 않는다.
    for name in (KEY_ENV, DATABASE_ENV):
        if not os.environ.get(name):
            sys.exit(f"{name} is required")
    server = make_server(args.upstream, os.environ[KEY_ENV], os.environ[DATABASE_ENV], args.port, args.mcp, args.guard)
    print(server.server_address[1], flush=True)
    server.serve_forever()
