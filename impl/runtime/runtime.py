"""Agent Runtime: Agent 코드를 정문 API와 다른 프로세스에서 실행하고, 실행마다 A2A 1.0 Task 상태를 PostgreSQL에 기록한다.

POST /v1/executions        정문 API가 보낸 실행 요청 {"envelope": runtime envelope, "requestKey": 앱의 Idempotency-Key,
                           "subjectToken": 앱 사용자 토큰(MCP 도구용 토큰 교환에만 씀)}
                           내부 서명(X-Internal-Signature)이 없거나 틀리면 403. 성공하면 Agent 결과(result), 실패하면 RFC 9457.
GET  /v1/tasks/<taskId>    기록된 Task(A2A 1.0 JSON). 서명 대상은 {"taskId": <taskId>}.
POST /v1/deployments       후보 버전 배포 {"agentId", "version", "settings"} → 201(서명 필요). 같은 코드에 설정만 바꾼 Agent를
                           그 버전으로 올린다(K9 튜닝). 이미 있는 버전 409, 모르는 Agent 404, 튜닝할 수 없는 Agent·틀린 설정 422
GET  /v1/deployments/<agentId>  배포된 버전과 설정 {"agentId", "versions": {버전: settings}}. 서명 대상은 {"agentId": <agentId>}
GET  /_audit               이 프로세스의 감사 기록(로컬 시나리오 확인용)

Task 상태(A2A 1.0 TaskState): 받으면 TASK_STATE_SUBMITTED, Agent를 돌리기 직전 TASK_STATE_WORKING,
끝나면 TASK_STATE_COMPLETED(출력을 artifact로) 또는 TASK_STATE_FAILED(오류 상태·코드를 metadata.error로).
지나온 상태는 metadata.stateHistory에 남긴다. Task id는 invocationId이고, 대화 묶음이 아직 없어서 contextId도 같은 값이다.

Agent 코드는 참조 구현의 Runtime(ref.Runtime)으로 돌리고, 모델·도구 호출만 Agent Gateway 서비스(모델 경로, 도구 경로)로 HTTP를 거쳐 보낸다.
MCP 도구(--mcp로 받은 MCP 서버의 invoice-lookup)를 부를 때는 Runtime이 Agent 대신 위임 토큰을 받는다(RFC 8693):
정문 API가 실행 요청에 실어 보낸 사용자 토큰(subjectToken)과 이 Agent의 workload 토큰(actor)을 IdP에 내고,
대상이 그 MCP 서버 하나(RFC 8707 resource)이고 scope가 tools.read인 60초짜리 토큰을 받아 도구 경로에 Authorization으로 보낸다.
사용자 토큰은 토큰 교환에만 쓰고 도구 쪽으로는 보내지 않는다(token passthrough 금지).
Agent의 최종 출력은 --guard 로 받은 Guardrails 공통 검사 서비스(Runtime 집행 지점)가 통과시켜야 앱에 돌려준다(K6).
실행할 버전은 envelope.agentVersion이다. 처음에는 Agent 폴더의 Manifest 버전 하나가 배포돼 있고, 배포되지 않은 버전이면 404다.
shortcut: 후보 배포는 메모리에만 있어 Runtime을 다시 띄우면 사라진다(실제는 배포 저장소에서 버전별 산출물을 받는다).
shortcut: Agent는 모두 이 프로세스 하나에서 돈다. 정문 API와는 분리되지만 Agent끼리는 분리되지 않는다(실제는 Agent마다 컨테이너·microVM).
"""
from __future__ import annotations

import argparse
import hmac
import os
import re
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import psycopg  # noqa: E402
from a2a.types import Task  # noqa: E402
from google.protobuf.json_format import ParseDict  # noqa: E402
from psycopg.types.json import Jsonb  # noqa: E402

from identity import client  # noqa: E402
from sandbox import PackageLoader  # noqa: E402
import telemetry  # noqa: E402
from telemetry import GEN_AI, SpanKind  # noqa: E402
from common import (DATABASE_ENV, KEY_ENV, SEMVER, SIGNATURE_HEADER, TIMEOUT_HEADER, JsonHandler, agent_dirs, current,  # noqa: E402
                    guard_check, keep_retry_after, load_ref, post_signed, serve, sign)

ref = load_ref()
TASK_PATH = re.compile(r"/v1/tasks/(inv-[0-9a-f]{32})")
DEPLOYMENTS_PATH = re.compile(r"/v1/deployments/([a-z][a-z0-9.-]{1,63})")
# 모델 경로가 돌려준 upstream 실패 상태와 오류 코드(계약 0.2.0, ADR-038)
UPSTREAM_FAULTS = {429: "RATE_LIMITED", 502: "UPSTREAM_ERROR", 503: "UPSTREAM_UNAVAILABLE", 504: "UPSTREAM_TIMEOUT"}
PROVIDER = "agent-platform"  # invoke_agent span의 gen_ai.provider.name: Agent를 실행하는 쪽(이 플랫폼)
GUARD_BLOCKED = "Blocked by guardrail: "  # Guardrails 집행 지점이 막았을 때 detail의 앞부분(뒤에 규칙 이름)


# Gateway 경로의 거부·실패 응답을 Fault로 바꾼다. 정책 거부 403과 Gateway가 정한 upstream 실패(429·502·503·504)는
# 같은 상태로 전하고 Retry-After도 앱 응답까지 전한다. 그 밖의 응답이면 None(부르는 쪽이 정한다).
# Guardrails가 막은 403은 막은 규칙 이름을 그대로 전하고(내용은 없다), 그 밖의 403은 "Policy denied"로 뭉뚱그린다.
def gateway_fault(status, headers, name, out=None):
    if status == 403:
        detail = out.get("detail") if isinstance(out, dict) else None
        if isinstance(detail, str) and detail.startswith(GUARD_BLOCKED):
            return ref.Fault(403, "FORBIDDEN", detail)
        return ref.Fault(403, "FORBIDDEN", "Policy denied")
    if status in UPSTREAM_FAULTS:
        keep_retry_after(headers)
        return ref.Fault(status, UPSTREAM_FAULTS[status], "Rate limit exceeded" if status == 429 else f"{name.capitalize()} upstream failed")
    return None


class HttpModelRoute:
    """ref.ModelGateway.invoke 와 같은 모양의 함수를 HTTP로 구현한다. 오류 응답은 다시 ref.Fault 로 바꾼다.

    이 클래스로 바꿔 끼우기만 하면 Runtime 코드는 손대지 않고 모델 호출이 네트워크를 넘게 된다.
    """

    def __init__(self, base_url, key):
        self.base_url = base_url.rstrip("/")
        self.key = key  # 모델 경로와 공유하는 서명 키

    # Agent가 모델을 부를 때마다 실행된다: model-request를 만들어 모델 경로 서비스로 보낸다.
    def invoke(self, content, identity, policy, traceparent):
        body = {"capability": "chat", "messages": [{"role": "user", "content": content}],
                "identity": identity, "policy": policy, "traceparent": traceparent}
        # shortcut: 모델 호출마다 새 키를 만들어서 앱이 재시도해도 여기서는 중복이 걸러지지 않는다.
        #           모델 호출은 외부 효과가 없어 지금은 문제가 없다. 비용 중복을 막아야 할 때 앱 키로부터 만든다.
        status, headers, out = post_signed(self.base_url + "/v1/model-invocations", body, self.key, traceparent,
                                           "model-" + uuid.uuid4().hex, "Agent Gateway model route")
        if fault := gateway_fault(status, headers, "model", out):
            raise fault
        # 모델 경로의 그 밖의 응답(4xx, 500, 계약에 안 맞는 200)은 우리 쪽 upstream이 잘못 답한 것이므로 502.
        if status != 200:
            raise ref.Fault(502, "UPSTREAM_ERROR", "Model route failed")
        try:
            ref.validate("model-result", out)
        except ref.Fault:
            raise ref.Fault(502, "UPSTREAM_ERROR", "Model route returned an invalid result") from None
        return out


class HttpToolRoute:
    """ref.ToolGateway.invoke 와 같은 모양의 함수를 HTTP로 구현한다. Runtime이 만든 tool-invoke를 그대로 도구 경로로 보낸다.

    Runtime은 앱의 Idempotency-Key에 ":tool-<순번>"을 붙여 도구 호출 키를 만들므로, 앱이 같은 키로 다시 보내면
    도구 경로의 effect ledger가 같은 키를 보고 도구를 다시 실행하지 않는다.
    """

    def __init__(self, base_url, key, idp_url=None, mcp_tools=None):
        self.base_url = base_url.rstrip("/")
        self.key = key  # 도구 경로와 공유하는 서명 키
        self.idp_url = idp_url
        self.mcp_tools = mcp_tools or {}  # MCP 도구 id → 그 MCP 서버의 엔드포인트(위임 토큰의 대상)

    # MCP 도구용 위임 토큰을 받는다: 실행 요청의 사용자 토큰(subject) + 이 Agent의 workload 토큰(actor) → 대상 resource 하나, tools.read.
    def delegated_token(self, agent_id, resource):
        subject = getattr(current, "subject_token", None)
        if not subject:
            raise ref.Fault(403, "FORBIDDEN", "No user token to delegate")
        try:
            return client.exchange(self.idp_url, subject, client.workload_token(self.idp_url, agent_id), resource, "tools.read")
        except client.TokenError:
            raise ref.Fault(403, "FORBIDDEN", "Delegation denied") from None
        except (ConnectionError, TimeoutError):
            raise ref.Fault(503, "UPSTREAM_UNAVAILABLE", "Identity provider unreachable") from None

    def invoke(self, request):
        resource = self.mcp_tools.get(request["toolId"])
        extra = {"Authorization": "Bearer " + self.delegated_token(request["identity"]["agentId"], resource)} if resource else None
        status, headers, out = post_signed(self.base_url + "/v1/tool-invocations", request, self.key, request["traceparent"],
                                           request["idempotencyKey"], "Agent Gateway tool route", extra_headers=extra)
        if fault := gateway_fault(status, headers, "tool", out):
            raise fault
        # 같은 키를 다른 인자로 보냈으면 409를 그대로 전한다(호출자 책임).
        if status == 409:
            raise ref.Fault(409, "CONFLICT", "Idempotency key reused for different tool request")
        # 같은 키 요청이 아직 실행 중(202). 동기 호출이라 기다릴 수 없으므로 잠시 뒤 다시 보내라고 알린다.
        if status == 202:
            current.retry_after = "1"
            raise ref.Fault(503, "UPSTREAM_UNAVAILABLE", "Same tool request still in progress")
        if status != 200:
            raise ref.Fault(502, "UPSTREAM_ERROR", "Tool route failed")
        try:
            ref.validate("tool-result", out)
        except ref.Fault:
            raise ref.Fault(502, "UPSTREAM_ERROR", "Tool route returned an invalid result") from None
        return out


# Task 저장소: PostgreSQL 표 tasks에 Task 하나당 한 줄(A2A 1.0 Task JSON). 상태가 바뀔 때마다 같은 줄을 덮어쓴다.
# 실행 하나에 쓰기가 세 번(SUBMITTED, WORKING, 끝) 있어서, 쓸 때마다 연결을 새로 열면 연결이 느린 환경(Windows)에서
# 호출 하나가 수백 ms 늘어난다. 그래서 연결 하나를 열어 두고 잠금으로 나눠 쓴다. 끊겼으면 한 번 다시 연결한다.
# shortcut: 연결 풀 대신 연결 하나다. 동시 실행이 많아지면 풀(psycopg_pool)로 바꾼다.
class TaskStore:
    def __init__(self, url):
        self.url = url
        self.conn = None
        self.lock = threading.Lock()
        self.run("CREATE TABLE IF NOT EXISTS tasks (task_id text PRIMARY KEY, agent_id text NOT NULL,"
                 " task jsonb NOT NULL, updated_at timestamptz NOT NULL DEFAULT now())")

    # SQL 하나를 열어 둔 연결로 실행하고 첫 줄을 돌려준다(없으면 None). 연결이 끊겨 있으면 다시 열어 한 번 더 해 본다.
    def run(self, sql, params=()):
        with self.lock:
            for attempt in (1, 2):
                try:
                    if self.conn is None or self.conn.closed:
                        self.conn = psycopg.connect(self.url, autocommit=True, connect_timeout=5)
                    cursor = self.conn.execute(sql, params)
                    return cursor.fetchone() if cursor.description else None
                except psycopg.OperationalError:
                    self.conn = None
                    if attempt == 2:
                        raise

    # Task를 저장한다. 저장하기 전에 공식 A2A SDK의 Task 타입으로 사양에 맞는지 확인한다(안 맞으면 ParseError).
    def save(self, task):
        ParseDict(task, Task())
        self.run("INSERT INTO tasks (task_id, agent_id, task) VALUES (%s, %s, %s) ON CONFLICT (task_id)"
                 " DO UPDATE SET task = EXCLUDED.task, updated_at = now()",
                 (task["id"], task["metadata"]["agentId"], Jsonb(task)))

    # Task 하나. 없으면 None.
    def get(self, task_id):
        row = self.run("SELECT task FROM tasks WHERE task_id = %s", (task_id,))
        return row[0] if row else None


# 실행 하나의 Task 기록. 상태를 바꿀 때마다 move()로 새 상태를 더하고 저장한다.
class TaskRecord:
    def __init__(self, store, envelope):
        self.store = store
        self.task = {"id": envelope["invocationId"], "contextId": envelope["invocationId"], "status": {},
                     "metadata": {"agentId": envelope["agentId"], "agentVersion": envelope["agentVersion"],
                                  "traceparent": envelope["traceparent"], "stateHistory": []}}

    # 상태를 바꾸고(지나온 상태에 더하고) 저장한다. output이 있으면 artifact로, error가 있으면 metadata.error로 남긴다.
    def move(self, state, output=None, error=None):
        now = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        self.task["status"] = {"state": state, "timestamp": now}
        self.task["metadata"]["stateHistory"].append(state)
        if output is not None:
            self.task["artifacts"] = [{"artifactId": "output", "parts": [{"data": output}]}]
        if error is not None:
            self.task["metadata"]["error"] = error
        self.store.save(self.task)


# Runtime 서버를 만든다. Agent 폴더를 모두 불러오고(코드 실행은 여기서만), 모델·도구 호출은 Gateway 서비스로 보낸다.
# idp_url과 mcp_url이 있으면 MCP 도구(invoice-lookup)를 위임 토큰으로 부를 수 있다.
# guard_url이 있으면 Agent의 최종 출력을 Guardrails 공통 검사 서비스에 물은 뒤에만 돌려준다(Runtime 집행 지점).
# registry_url과 work_dir가 있으면, 처음 부르는 Agent 버전을 Registry의 패키지 저장소에서 받아 별도 프로세스로 띄운다(U3, 재시작 없음).
def make_server(gateway_url, tools_url, key, database_url, port=0, idp_url=None, mcp_url=None, guard_url=None,
                registry_url=None, work_dir=None):
    audit = []

    # 감사 기록: 참조 구현 Platform.record와 같은 허용 필드만 남긴다(사용자 입력·출력은 남기지 않음).
    def record(component, traceparent, fields):
        allowed = {"tenantId", "invocationId", "decisionId", "toolId", "provider"}
        audit.append({"component": component, "traceparent": traceparent, **{k: v for k, v in fields.items() if k in allowed}})

    agents, deploy_lock = {}, threading.Lock()  # Agent id → {버전: Agent 기록}
    for agent_dir in agent_dirs():
        agent = ref.load_agent(agent_dir)
        agents[agent["id"]] = {agent["version"]: agent}
    loader = PackageLoader(registry_url, work_dir) if registry_url and work_dir else None

    # 실행할 Agent 기록. 처음 부르는 버전이면 올라온 패키지에서 불러온다(같은 버전을 두 번 띄우지 않게 lock 안에서). 없으면 None.
    def find(agent_id, version):
        agent = agents.get(agent_id, {}).get(version)
        if agent is not None or loader is None:
            return agent
        with deploy_lock:
            agent = agents.get(agent_id, {}).get(version)
            if agent is None and (agent := loader.load(agent_id, version)) is not None:
                agents.setdefault(agent_id, {})[version] = agent
        return agent

    # 후보 버전 배포: 같은 코드에 설정만 바꾼 Agent(adapter.with_settings)를 새 버전으로 올린다.
    # 설정 키는 지금 설정과 같아야 하고 값은 문자열이다(튜닝이 지시문 같은 값만 바꾸게).
    def deploy(body):
        if not isinstance(body, dict) or not all(isinstance(body.get(k), str) for k in ("agentId", "version")):
            raise ref.Fault(422, "VALIDATION_ERROR", "agentId and version are required")
        versions = agents.get(body["agentId"])
        if versions is None:
            raise ref.Fault(404, "NOT_FOUND", "Agent is not deployed to the Runtime")
        if not SEMVER.fullmatch(body["version"]):
            raise ref.Fault(422, "VALIDATION_ERROR", "version must be SemVer MAJOR.MINOR.PATCH")
        base = next(iter(versions.values()))  # Manifest에서 불러온 처음 버전
        current_settings = getattr(base["adapter"], "settings", None)
        settings = body.get("settings")
        if current_settings is None:
            raise ref.Fault(422, "VALIDATION_ERROR", "Agent is not tunable")
        if not isinstance(settings, dict) or set(settings) != set(current_settings) or \
                not all(isinstance(v, str) for v in settings.values()):
            raise ref.Fault(422, "VALIDATION_ERROR", "settings must have the same keys as the Agent's settings")
        with deploy_lock:
            if body["version"] in versions:
                raise ref.Fault(409, "CONFLICT", "Agent version already deployed")
            versions[body["version"]] = {**base, "version": body["version"], "adapter": base["adapter"].with_settings(settings)}
    mcp_tools = {"invoice-lookup": mcp_url} if mcp_url else {}
    runtime = ref.Runtime(HttpModelRoute(gateway_url, key), HttpToolRoute(tools_url, key, idp_url, mcp_tools), record)
    store = TaskStore(database_url)

    # 서명 확인. compare_digest는 비교 시간이 일정해서, 응답 시간으로 서명을 한 글자씩 맞춰 보는 공격을 막는다.
    def check_signature(signature, signed):
        if not signature or not hmac.compare_digest(signature, sign(key, signed)):
            raise ref.Fault(403, "FORBIDDEN", "Internal signature missing or invalid")

    class Handler(JsonHandler):
        # Gateway가 준 Retry-After를 응답 헤더에 끼워 넣는다(정문 API가 받아 앱까지 전한다).
        def end_headers(self):
            if getattr(current, "retry_after", None):
                self.send_header("Retry-After", current.retry_after)
            super().end_headers()

        def fail(self, exc):
            self.send_json(exc.status, exc.problem(self.headers.get("traceparent")), "application/problem+json")

        # GET: 기동 확인, 감사 기록, Task 조회(서명 필요).
        def do_GET(self):
            current.retry_after = None
            try:
                if self.path == "/health/ready":
                    self.send_json(200, {"status": "ok"})
                elif self.path == "/_audit":
                    self.send_json(200, list(audit))
                elif match := DEPLOYMENTS_PATH.fullmatch(self.path):
                    check_signature(self.headers.get(SIGNATURE_HEADER), {"agentId": match[1]})
                    if match[1] not in agents:
                        raise ref.Fault(404, "NOT_FOUND", "Agent is not deployed to the Runtime")
                    self.send_json(200, {"agentId": match[1], "versions": {
                        v: getattr(a["adapter"], "settings", {}) for v, a in agents[match[1]].items()}})
                elif match := TASK_PATH.fullmatch(self.path):
                    check_signature(self.headers.get(SIGNATURE_HEADER), {"taskId": match[1]})
                    task = store.get(match[1])
                    if task is None:
                        raise ref.Fault(404, "NOT_FOUND", "Task not found")
                    self.send_json(200, task)
                else:
                    raise ref.Fault(404, "NOT_FOUND", "Unknown path")
            except ref.Fault as exc:
                self.fail(exc)

        # POST /v1/executions: 서명 확인 → 실행 요청 검사 → Task SUBMITTED → WORKING → Agent 실행 → COMPLETED 또는 FAILED.
        # deadline은 정문 API가 넘긴 Request-Timeout-Ms(남은 시간)이고, 모델 경로에 다시 남은 시간을 넘긴다.
        def do_POST(self):
            current.retry_after = None
            try:
                if self.path == "/v1/deployments":
                    body = self.read_json()
                    check_signature(self.headers.get(SIGNATURE_HEADER), body)
                    deploy(body)
                    self.send_json(201, {"agentId": body["agentId"], "version": body["version"]})
                    return
                if self.path != "/v1/executions":
                    raise ref.Fault(404, "NOT_FOUND", "Unknown path")
                body = self.read_json()
                check_signature(self.headers.get(SIGNATURE_HEADER), body)
                if not isinstance(body, dict) or not isinstance(body.get("requestKey"), str) or not body["requestKey"].strip():
                    raise ref.Fault(422, "VALIDATION_ERROR", "requestKey is required")
                envelope = body.get("envelope")
                ref.validate("runtime", envelope)
                agent = find(envelope["agentId"], envelope["agentVersion"])
                if agent is None:
                    detail = "Agent version is not deployed" if envelope["agentId"] in agents else "Agent is not deployed"
                    raise ref.Fault(404, "NOT_FOUND", detail + " to the Runtime")
                timeout = self.headers.get(TIMEOUT_HEADER)
                current.deadline = time.monotonic() + int(timeout) / 1000 if timeout and timeout.isdigit() else None
                current.subject_token = body.get("subjectToken")  # MCP 도구용 토큰 교환에만 쓴다
                task = TaskRecord(store, envelope)
                task.move("TASK_STATE_SUBMITTED")
                task.move("TASK_STATE_WORKING")
                # Agent 실행 하나 = OTel span invoke_agent {Agent}(GenAI 규약). 부모는 정문 API가 보낸 traceparent 헤더(정문 span).
                # 안에서 부르는 모델·도구 경로, Guardrails가 이 span의 자식이 된다.
                attributes = {GEN_AI.GEN_AI_OPERATION_NAME: "invoke_agent", GEN_AI.GEN_AI_PROVIDER_NAME: PROVIDER,
                              GEN_AI.GEN_AI_AGENT_NAME: envelope["agentId"], GEN_AI.GEN_AI_AGENT_VERSION: envelope["agentVersion"]}
                try:
                    with telemetry.span("invoke_agent " + envelope["agentId"],
                                        self.headers.get("traceparent") or envelope["traceparent"], SpanKind.INTERNAL, attributes):
                        result = runtime.execute(envelope, agent, body["requestKey"])
                        # Guardrails Runtime 집행 지점: 최종 출력을 앱에 내보내기 전에 검사한다. 거부면 Task는 FAILED, 앱에는 403.
                        guard_check(guard_url, "runtime", result["output"].get("content", ""), envelope["identity"],
                                    envelope["traceparent"])
                except ref.Fault as exc:
                    task.move("TASK_STATE_FAILED", error={"status": exc.status, "code": exc.code})
                    raise
                finally:
                    current.deadline = current.subject_token = None
                task.move("TASK_STATE_COMPLETED", output=result["output"])
                self.send_json(200, result)
            except ref.Fault as exc:
                self.fail(exc)
            except (ValueError, TypeError):
                self.fail(ref.Fault(400, "VALIDATION_ERROR", "Malformed request"))
            except Exception:  # 예상하지 못한 오류(DB 끊김 등). 내부 사정은 응답에 넣지 않는다.
                self.fail(ref.Fault(500, "UPSTREAM_UNAVAILABLE", "Internal error"))
            finally:
                current.retry_after = None

    return serve(Handler, port)


# 단독 실행: 첫 줄에 포트 번호를 출력한다. stack.py가 이 줄을 읽어 주소를 안다.
if __name__ == "__main__":
    telemetry.setup("agent-runtime")  # IMPL_OTLP_ENDPOINT가 있으면 span을 로컬 수집기로 보낸다
    parser = argparse.ArgumentParser()
    parser.add_argument("--gateway", required=True)
    parser.add_argument("--tools", required=True)
    parser.add_argument("--idp", help="위임 토큰을 받을 IdP")
    parser.add_argument("--mcp", help="MCP 도구를 둔 MCP 서버의 엔드포인트")
    parser.add_argument("--guard", help="Guardrails 공통 검사 서비스")
    parser.add_argument("--registry", help="올라온 Agent 패키지를 받을 Agent Factory Registry")
    parser.add_argument("--work", help="올라온 Agent 패키지를 풀어 둘 폴더")
    parser.add_argument("--port", type=int, default=0)
    args = parser.parse_args()
    for name in (KEY_ENV, DATABASE_ENV):
        if not os.environ.get(name):
            sys.exit(f"{name} is required")
    server = make_server(args.gateway, args.tools, os.environ[KEY_ENV], os.environ[DATABASE_ENV], args.port, args.idp, args.mcp, args.guard,
                         args.registry, args.work)
    print(server.server_address[1], flush=True)
    server.serve_forever()
