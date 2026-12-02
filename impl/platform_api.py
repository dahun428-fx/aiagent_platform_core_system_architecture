"""Agent Platform APIs: 앱이 Agent를 부르는 정문 API. Registry에 등록된 Agent만 호출한다.

GET  /v1/agents/<id>                               등록된 Agent의 Agent Card(Registry 최신 버전), 없으면 404
POST /v1/agents/<id>/invocations                   호출. 등록되지 않은 Agent면 404, Registry에 닿지 않으면 503
                                                   Agent-Version 헤더로 버전을 고른다(없으면 Registry 최신 버전). 등록되지 않은
                                                   후보 버전은 agents.evaluate scope가 있어야 부른다(평가 하네스, K9). 아니면 404
GET  /v1/agents/<id>/invocations/<invocationId>    저장된 호출 결과(PostgreSQL 표 invocations)
인증은 IdP stub(impl/identity/idp.py)이 발급한 RFC 9068 JWT를 JWKS로 검증한다(없거나 틀리면 401, tenant가 다르면 403).
오류는 RFC 9457 Problem Details, trace는 W3C traceparent(없으면 새로 만들어 응답 헤더로 돌려줌).

호출 실행: 정책·멱등성은 아직 참조 구현의 Platform이 정하고, Agent 실행은 별도 프로세스인 Agent Runtime(impl/runtime/runtime.py)에
서명한 HTTP 요청으로 맡긴다. 정문 API는 Agent의 Manifest(신원·scope·분류)만 읽고 Agent 코드를 불러오지 않는다.
Runtime으로 가는 요청에는 공유 비밀값(환경 변수 IMPL_INTERNAL_KEY)으로 만든 서명을 붙인다.
Agent 호출마다 deadline을 정한다: 요청 본문의 execution.timeoutMs와 앱이 보낸 Request-Timeout-Ms 중 짧은 쪽.
Runtime에는 남은 시간을 Request-Timeout-Ms로 넘기고(Runtime이 다시 모델 경로에 넘긴다), 시간이 다 되면 504 UPSTREAM_TIMEOUT.
GET /_audit 은 이 프로세스의 감사 기록을 돌려준다 (로컬 시나리오 확인용).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import jwt  # noqa: E402
import psycopg  # noqa: E402
import telemetry  # noqa: E402
from telemetry import SpanKind  # noqa: E402
from psycopg.types.json import Jsonb  # noqa: E402

from common import (ANSWER_MARGIN_S, DATABASE_ENV, KEY_ENV, SEMVER, TIMEOUT_HEADER, VERSION_HEADER, JsonHandler, agent_dirs,  # noqa: E402
                    SIGNATURE_HEADER, TooLarge, call_bytes, call_json, sign, current, keep_retry_after, load_ref, post_signed, serve)
from factory.package import MAX_PACKED, unpack  # noqa: E402
from tools.kb_search import chunk  # noqa: E402

ref = load_ref()
ID = r"[a-z][a-z0-9.-]{1,63}"  # Agent 이름(Registry와 같은 규칙)
AGENT_PATH = re.compile(f"/v1/agents/({ID})")
INVOKE_ROUTE = "/v1/agents/{agentId}/invocations"  # span 이름과 http.route에 쓰는 경로 틀
INVOKE_PATH = re.compile(f"/v1/agents/({ID})/invocations")
RESULT_PATH = re.compile(f"/v1/agents/({ID})/invocations/(inv-[0-9a-f]{{32}})")
PLATFORM_AUDIENCE = "agent-platform"  # 정문 API가 받는 토큰의 대상(aud)
REF_TOKEN = "Bearer mock-user"  # 참조 구현 Platform.invoke가 받는 고정 토큰(정문 밖으로 나가지 않음)
REGISTRY_WAIT_S = 2.0  # Registry 확인을 기다리는 상한(초). 로컬 스켈레톤용 값이다.
PUBLISH_ROUTE = "/v1/agent-packages"  # Agent 패키지 올리기(U2)
PUBLISH_SCOPE = "agents.publish"  # Agent를 올릴 수 있는 scope(개발자)
PUBLISH_WAIT_S = 10.0  # Registry가 패키지를 검사·저장하는 동안 기다리는 상한
EVALUATE_SCOPE = "agents.evaluate"  # 등록 전 후보 버전을 Agent-Version 헤더로 부를 수 있는 scope(평가 하네스)


# 앱이 보낸 Request-Timeout-Ms 헤더 값을 ms 정수로 읽는다. 없거나 1 이상의 정수가 아니면 None(정문 API가 422로 거부한다).
def header_ms(value):
    return int(value) if value and value.isascii() and value.isdigit() and int(value) >= 1 else None


# 본문의 timeoutMs와 헤더 값 중 짧은 쪽으로 이번 호출의 deadline을 정한다. 본문이 계약에 안 맞으면 정하지 않는다(뒤에서 422).
def deadline_for(body, header_value):
    limits = [header_ms(header_value)]
    if isinstance(body, dict) and isinstance(body.get("execution"), dict):
        limits.append(body["execution"].get("timeoutMs"))
    limits = [v for v in limits if isinstance(v, int) and v >= 1]
    return time.monotonic() + min(limits) / 1000 if limits else None


# Agent Runtime 서비스에 실행을 맡긴다. 참조 구현 Platform.invoke가 부르는 runtime.execute와 같은 모양이라,
# 바꿔 끼우기만 하면 정책·멱등성 코드는 그대로 두고 Agent 실행이 다른 프로세스로 넘어간다.
class HttpRuntime:
    def __init__(self, base_url, key):
        self.base_url = base_url.rstrip("/")
        self.key = key  # Runtime과 공유하는 서명 키

    # 실행 요청을 서명해 보낸다. 검증한 앱 사용자 토큰(subjectToken)도 함께 보낸다: Runtime이 MCP 도구용 위임 토큰을
    # 교환할 때 subject로만 쓴다(RFC 8693). 서명한 내부 구간이고, 도구 쪽으로는 이 토큰이 가지 않는다. Runtime은 남은 시간에 맞춰 모델 경로를 기다리므로, 여기서는 그보다 한 번 더 margin을 둔다.
    # Runtime이 돌려준 Problem(정책 거부, upstream 실패, Agent 실패)은 같은 상태·코드·설명으로 앱에 전하고 Retry-After도 전한다.
    def execute(self, envelope, agent, request_key):
        # shortcut: 정책 서비스가 없어 정책은 예제 fixture다. push로 올라온 버전이면 패키지 검사(등록된 도구만)를 통과한
        # Manifest의 도구를 이 호출 정책의 allowedResources에 더한다(등록 도구는 resource = 도구 이름).
        if agent.get("pushed"):
            policy = envelope["policy"]
            policy["allowedResources"] = sorted(set(policy["allowedResources"]) | agent["tools"])
        body = {"envelope": envelope, "requestKey": request_key, "subjectToken": getattr(current, "subject_token", None)}
        status, headers, out = post_signed(self.base_url + "/v1/executions", body,
                                           self.key, envelope["traceparent"], request_key, "Agent Runtime", 2 * ANSWER_MARGIN_S)
        if status == 200:
            return out
        if 400 <= status < 600 and isinstance(out, dict) and isinstance(out.get("code"), str) and isinstance(out.get("detail"), str):
            keep_retry_after(headers)
            raise ref.Fault(status, out["code"], out["detail"])
        raise ref.Fault(502, "UPSTREAM_ERROR", "Agent Runtime failed")


class VersionedAgents(dict):
    """참조 구현 Platform.invoke가 Agent 기록을 꺼낼 때(agents.get), 이번 호출이 고른 버전(current.agent_version)을 담아 준다.
    참조 구현은 그 버전을 실행 요청(envelope.agentVersion)과 멱등성 키에 쓴다. 버전은 스레드마다라서 동시 호출이 섞이지 않는다.
    push로 올라온 버전이면(U2) 그 버전의 Manifest를 Registry에서 읽어 기록을 만든다(버전마다 도구·scope가 다를 수 있다)."""

    def __init__(self, records, registry_url=None):
        super().__init__(records)
        self.registry_url, self.pushed = registry_url, {}

    def get(self, agent_id, default=None):
        version = getattr(current, "agent_version", None)
        record = self.pushed_record(agent_id, version) if version else None
        record = record or super().get(agent_id, default)
        return {**record, "version": version} if record and version else record

    # 올라온 패키지의 Manifest로 만든 기록(한 번 읽으면 기억한다). 없거나 Registry에 닿지 않으면 None.
    def pushed_record(self, agent_id, version):
        if (agent_id, version) not in self.pushed and self.registry_url:
            try:
                status, _, record = call_json("GET", f"{self.registry_url}/v1/packages/{agent_id}/{version}", timeout=2)
            except (TimeoutError, ConnectionError):
                return None
            if status != 200:
                if status == 404:  # 버전은 바뀌지 않고, 카드만 등록된 버전에는 패키지를 올릴 수 없으므로(409) 없음도 기억한다
                    self.pushed[(agent_id, version)] = None
                return None
            manifest = record["manifest"]
            self.pushed[(agent_id, version)] = {"id": agent_id, "version": version, "manifest": manifest, "pushed": True,
                                                "classification": manifest["governance"]["classification"],
                                                "tools": set(manifest["capabilities"]["tools"])}
        return self.pushed.get((agent_id, version))


# Agent 폴더에서 Manifest만 읽어 참조 구현 Platform.invoke가 쓰는 Agent 기록을 만든다(신원 방식, 필요한 scope, 분류, 버전).
# Agent 코드(entrypoint)는 불러오지 않는다. 코드는 Runtime 프로세스에서만 돈다.
def agent_records(dirs):
    records = {}
    for agent_dir in dirs:
        manifest = json.loads((Path(agent_dir) / "agent-manifest.json").read_text(encoding="utf-8"))
        ref.validate("agent-manifest", manifest)
        agent_id = manifest["metadata"]["id"]
        if agent_id in records:
            raise ValueError("Duplicate Agent id: " + agent_id)
        records[agent_id] = {"id": agent_id, "version": manifest["metadata"]["version"], "manifest": manifest,
                             "classification": manifest["governance"]["classification"],
                             "tools": set(manifest["capabilities"]["tools"]), "dir": Path(agent_dir).resolve()}
    return records


# 참조 구현 Platform을 Agent 코드 없이 만든다. Platform()으로 만들면 예제 agent-demo의 코드를 불러오므로 생성자를 거치지 않고,
# Platform.invoke가 쓰는 속성만 채운다: 감사 기록, Agent 기록(Manifest), Runtime(HTTP), 정책 상태, 멱등성 메모.
def front_door_platform(runtime_url, key, registry_url=None):
    platform = ref.Platform.__new__(ref.Platform)
    platform.audit, platform.memo = [], {}
    platform.lock = threading.Lock()
    platform.agents = VersionedAgents(agent_records(agent_dirs()), registry_url)
    platform.runtime = HttpRuntime(runtime_url, key)
    platform.policy_available, platform.data_classification = True, None
    return platform


# 호출 결과 저장소: PostgreSQL 표 invocations에 호출마다 결과 한 줄. 앱은 invocationId로 결과를 다시 읽는다.
class InvocationStore:
    def __init__(self, url):
        self.url = url
        with self.connect() as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS invocations (invocation_id text PRIMARY KEY, agent_id text NOT NULL,"
                         " result jsonb NOT NULL, created_at timestamptz NOT NULL DEFAULT now())")

    # 호출마다 새 연결을 연다(autocommit). shortcut: 연결 풀이 없다. effect ledger, Registry와 같다.
    def connect(self):
        return psycopg.connect(self.url, autocommit=True, connect_timeout=5)

    # 결과를 저장한다. 같은 멱등성 키로 다시 와서 같은 결과를 돌려줄 때는 이미 있으므로 넣지 않는다.
    def save(self, agent_id, result):
        with self.connect() as conn:
            conn.execute("INSERT INTO invocations (invocation_id, agent_id, result) VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
                         (result["invocationId"], agent_id, Jsonb(result)))

    # 그 Agent의 호출 결과 하나. 다른 Agent의 호출이거나 없으면 None.
    def get(self, agent_id, invocation_id):
        with self.connect() as conn:
            row = conn.execute("SELECT result FROM invocations WHERE invocation_id = %s AND agent_id = %s",
                               (invocation_id, agent_id)).fetchone()
        return row[0] if row else None


# Registry에서 그 Agent의 최신 Agent Card(version이 있으면 그 버전의 카드)를 읽는다. 등록되지 않았으면 404, Registry에 닿지 않으면 503(등록 여부를 모르므로 호출하지 않음).
# Registry는 최대 2초(REGISTRY_WAIT_S) 기다리되, 이번 호출의 deadline(current.deadline)이 더 이르면 그때까지만 기다린다.
# 기다리다 끝났을 때: deadline 때문에 끊었으면 앱의 시간이 다 된 것이라 504, 2초 상한에 걸렸으면 Registry 장애라 503.
def registered_card(registry_url, agent_id, traceparent, version=None):
    deadline = getattr(current, "deadline", None)
    left = None if deadline is None else deadline - time.monotonic()
    if left is not None and left <= 0:
        raise ref.Fault(504, "UPSTREAM_TIMEOUT", "Invocation deadline exceeded")
    deadline_bound = left is not None and left < REGISTRY_WAIT_S
    try:
        path = f"/v1/agents/{agent_id}" + (f"/versions/{version}" if version else "")
        status, _, card = call_json("GET", registry_url + path, None,
                                    {"traceparent": traceparent} if traceparent else None,
                                    timeout=left if deadline_bound else REGISTRY_WAIT_S)
    except TimeoutError:
        if deadline_bound:
            raise ref.Fault(504, "UPSTREAM_TIMEOUT", "Invocation deadline exceeded") from None
        raise ref.Fault(503, "UPSTREAM_UNAVAILABLE", "Agent Registry unreachable") from None
    except ConnectionError:
        raise ref.Fault(503, "UPSTREAM_UNAVAILABLE", "Agent Registry unreachable") from None
    if status == 404:
        raise ref.Fault(404, "NOT_FOUND", "Agent version is not registered" if version else "Agent is not registered")
    if status != 200:
        raise ref.Fault(502, "UPSTREAM_ERROR", "Agent Registry failed")
    return card


# Authorization: Bearer <토큰>을 검증한다. 서명(JWKS의 공개 키), 발급자, 대상(agent-platform), 만료, RFC 9068 필수 클레임과
# 헤더 typ at+jwt를 본다. 토큰이 없거나 하나라도 틀리면 401, IdP의 JWKS를 받을 수 없으면 503.
# 도구용 위임 토큰처럼 대상이 다른 토큰도 여기서 거부된다(token passthrough 방지).
def verify_token(jwks, issuer, header):
    if not header or not header.startswith("Bearer "):
        raise ref.Fault(401, "UNAUTHENTICATED", "Bearer access token is required")
    token = header[len("Bearer "):]
    try:
        if jwt.get_unverified_header(token).get("typ") != "at+jwt":
            raise jwt.InvalidTokenError("not an RFC 9068 access token")
        return jwt.decode(token, jwks.get_signing_key_from_jwt(token), algorithms=["RS256"], audience=PLATFORM_AUDIENCE,
                          issuer=issuer, options={"require": ["iss", "sub", "aud", "exp", "iat", "jti", "client_id"]})
    except jwt.PyJWKClientConnectionError:
        raise ref.Fault(503, "UPSTREAM_UNAVAILABLE", "Identity provider unreachable") from None
    except (jwt.InvalidTokenError, jwt.PyJWKClientError):
        raise ref.Fault(401, "UNAUTHENTICATED", "Access token is invalid") from None


# 정문 API 서버를 만든다. HTTP 처리(경로, 인증 확인, 헤더 검사, 오류 본문, trace)는 여기서 직접 하고,
# 정책·멱등성은 참조 구현의 Platform.invoke에, Agent 실행은 Runtime 서비스(HttpRuntime)에 맡긴다.
# 사용자 인증은 IdP 토큰 검증으로 한다. shortcut: 정책은 아직 참조 구현이라, 검증을 통과한 호출을 참조 구현이 받는
# 고정 토큰(REF_TOKEN)으로 넘기고, 참조 구현은 토큰의 사용자 대신 예제 identity로 실행한다. 정책 층(K6)에서 토큰의 신원을 넘긴다.
# Registry에 등록된 Agent만 호출된다.
def make_server(runtime_url, registry_url, idp_url, key, database_url, port=0, kb_url=None):
    jwks = jwt.PyJWKClient(idp_url + "/.well-known/jwks.json", timeout=2)
    platform = front_door_platform(runtime_url, key, registry_url)
    store = InvocationStore(database_url)

    # 패키지의 knowledge/ 자료(Markdown)를 제목마다 조각내 검색 서비스의 그 Agent 컬렉션에 넣고(통째로 바꿈) 조각 수를 돌려준다.
    # 문서의 tenant는 올린 개발자의 tenant. shortcut: 컬렉션은 Agent마다 하나라, 새 버전을 올리면 예전 버전도 새 자료를 본다.
    # shortcut: Registry 등록 뒤에 넣으므로, 여기서 실패하면 버전은 등록됐는데 자료가 없다(502로 알린다).
    def ingest(agent_id, data, tenant_id):
        if not kb_url:
            return 0
        docs = [d for name, raw in sorted(unpack(data).items()) if name.startswith("knowledge/") and name.endswith(".md")
                for d in chunk(agent_id, name, raw.decode("utf-8", errors="replace"), tenant_id)]
        body = {"documents": docs}
        try:
            status = call_json("PUT", f"{kb_url}/v1/collections/{agent_id}", body, {SIGNATURE_HEADER: sign(key, body)})[0]
        except (TimeoutError, ConnectionError):
            status = None
        if status != 200:
            raise ref.Fault(502, "UPSTREAM_ERROR", "Agent registered but knowledge ingestion failed")
        return len(docs)

    class Handler(JsonHandler):
        # Gateway가 준 Retry-After(Runtime을 거쳐 온 것)를 앱 응답 헤더에 끼워 넣는다(HttpRuntime이 current.retry_after에 담아 둔다).
        def end_headers(self):
            if getattr(current, "retry_after", None):
                self.send_header("Retry-After", current.retry_after)
            super().end_headers()

        # 오류는 RFC 9457 Problem Details로, 요청의 traceparent에서 trace id를 담는다.
        # 401에는 RFC 6750의 WWW-Authenticate 헤더를 붙여 Bearer 토큰이 필요하다고 알린다.
        def fail(self, exc):
            telemetry.mark_error(exc.code)
            extra = None
            if exc.status == 401:  # 토큰을 냈는데 틀렸을 때만 error 코드를 붙인다
                extra = {"WWW-Authenticate": 'Bearer error="invalid_token"' if self.headers.get("Authorization") else "Bearer"}
            self.send_json(exc.status, exc.problem(self.headers.get("traceparent")), "application/problem+json", extra)

        # 정문 API는 모두 인증이 필요하다. Bearer 토큰(RFC 9068 JWT)을 IdP의 JWKS 공개 키로 검증하고 클레임을 돌려준다.
        def authenticate(self):
            return verify_token(jwks, idp_url, self.headers.get("Authorization"))

        # GET: 기동 확인, 감사 기록, Agent 조회(Registry의 Agent Card), 호출 결과 조회.
        def do_GET(self):
            current.retry_after = None
            try:
                if self.path == "/health/ready":
                    self.send_json(200, {"status": "ok"})
                    return
                if self.path == "/_audit":
                    self.send_json(200, list(platform.audit))
                    return
                self.authenticate()
                if match := RESULT_PATH.fullmatch(self.path):
                    result = store.get(*match.groups())
                    if result is None:
                        raise ref.Fault(404, "NOT_FOUND", "Invocation not found")
                    self.send_json(200, result, headers={"traceparent": result["traceparent"]})
                elif match := AGENT_PATH.fullmatch(self.path):
                    self.send_json(200, registered_card(registry_url, match[1], self.headers.get("traceparent")))
                else:
                    raise ref.Fault(404, "NOT_FOUND", "Unknown path")
            except ref.Fault as exc:
                self.fail(exc)

        # 호출 요청 하나를 OTel SERVER span으로 감싼다. 부모는 앱이 보낸 traceparent(없으면 새 trace). Runtime이 이 span의 자식이 된다.
        def do_POST(self):
            route = PUBLISH_ROUTE if self.path == PUBLISH_ROUTE else INVOKE_ROUTE
            with telemetry.span("POST " + route, self.headers.get("traceparent"), SpanKind.SERVER,
                                {"http.request.method": "POST", "http.route": route}) as span:
                (self.publish if route == PUBLISH_ROUTE else self.post)()
                span.set_attribute("http.response.status_code", self.status_sent)

        # POST /v1/agent-packages: agents.publish scope를 확인하고, 패키지(zip)를 Agent Factory Registry에 넘긴다.
        # 검사·저장·등록은 Registry가 한다. Registry의 201·4xx는 그대로 전하고, 닿지 않으면 503.
        def publish(self):
            try:
                claims = self.authenticate()
                if PUBLISH_SCOPE not in claims.get("scope", "").split():
                    raise ref.Fault(403, "FORBIDDEN", "Token lacks agents.publish scope")
                data = self.read_body(MAX_PACKED)
                trace = self.headers.get("traceparent") or telemetry.outgoing_traceparent()
                try:
                    status, _, out = call_bytes(registry_url + "/v1/packages", data, "application/zip",
                                                {"traceparent": trace} if trace else None, timeout=PUBLISH_WAIT_S)
                except (TimeoutError, ConnectionError):
                    raise ref.Fault(503, "UPSTREAM_UNAVAILABLE", "Agent Registry unreachable") from None
                if status == 201:
                    out["knowledge"] = ingest(out["agentId"], data, claims["tenant_id"])
                    self.send_json(201, out)
                elif 400 <= status < 500 and isinstance(out, dict) and isinstance(out.get("detail"), str):
                    raise ref.Fault(status, out.get("code", "VALIDATION_ERROR"), out["detail"])
                else:
                    raise ref.Fault(502, "UPSTREAM_ERROR", "Agent Registry failed")
            except ref.Fault as exc:
                self.fail(exc)
            except TooLarge:
                self.fail(ref.Fault(422, "VALIDATION_ERROR", "Package is too large"))
            except (ValueError, TypeError):
                self.fail(ref.Fault(400, "VALIDATION_ERROR", "Malformed request"))

        # 이번 호출에서 실행할 Agent 버전을 고른다. Agent-Version 헤더가 없으면 Registry의 최신 버전이다(튜닝으로 등록된 새 버전이
        # 바로 기본이 된다). 헤더가 있으면 그 버전이 등록돼 있어야 하고, 등록되지 않은 후보는 agents.evaluate scope가 있을 때만 부른다.
        def choose_version(self, agent_id, claims, trace):
            version = self.headers.get(VERSION_HEADER)
            if version is None:
                return registered_card(registry_url, agent_id, trace)["version"]
            if not SEMVER.fullmatch(version):
                raise ref.Fault(422, "VALIDATION_ERROR", "Agent-Version must be SemVer MAJOR.MINOR.PATCH")
            try:
                registered_card(registry_url, agent_id, trace, version)
            except ref.Fault as exc:
                if exc.status != 404 or EVALUATE_SCOPE not in claims.get("scope", "").split():
                    raise
                registered_card(registry_url, agent_id, trace)  # 후보라도 Agent 자체는 등록돼 있어야 한다
            return version

        # POST /v1/agents/<id>/invocations: 등록된 Agent인지 Registry에 확인한 뒤 호출하고, 결과를 저장해 돌려준다.
        # deadline은 본문의 execution.timeoutMs와 Request-Timeout-Ms 헤더 중 짧은 쪽이고, 요청이 들어온 순간부터 잰다.
        def post(self):
            current.retry_after = None
            # 앱이 traceparent를 보내지 않았으면 정문 span이 새 trace의 시작이다. 그 span을 이 호출의 traceparent로 쓴다
            # (span을 내보내지 않는 설정이면 None이고, 참조 구현이 새로 만든다). trace-flags는 sampled(01)로 맞춘다:
            # SDK는 Trace Context Level 2의 random 비트까지 켠 03을 쓰는데, 계약 예시·참조 구현은 Level 1의 01이다.
            started = telemetry.outgoing_traceparent()
            trace = self.headers.get("traceparent") or (started[:-2] + "01" if started else None)
            try:
                claims = self.authenticate()
                current.subject_token = self.headers["Authorization"][len("Bearer "):]
                match = INVOKE_PATH.fullmatch(self.path)
                if not match:
                    raise ref.Fault(404, "NOT_FOUND", "Unknown path")
                timeout_header = self.headers.get(TIMEOUT_HEADER)
                if timeout_header is not None and header_ms(timeout_header) is None:
                    raise ref.Fault(422, "VALIDATION_ERROR", "Request-Timeout-Ms must be a positive integer")
                body = self.read_json()
                # tenant는 토큰이 정한다. 본문의 tenant는 앱의 주장일 뿐이라 토큰과 다르면 거부한다.
                if not isinstance(body, dict) or body.get("context", {}).get("tenantId") != claims.get("tenant_id"):
                    raise ref.Fault(403, "FORBIDDEN", "Token tenant does not match the request")
                if "agents.invoke" not in claims.get("scope", "").split():
                    raise ref.Fault(403, "FORBIDDEN", "Token lacks agents.invoke scope")
                # 시계는 Registry 확인 전에 켠다. Registry에 걸린 시간도 앱이 준 시간에 들어간다.
                current.deadline = deadline_for(body, timeout_header)
                try:
                    current.agent_version = self.choose_version(match[1], claims, trace)
                    result = platform.invoke(match[1], body, REF_TOKEN, self.headers.get("Idempotency-Key"), trace)
                finally:
                    current.deadline = current.agent_version = None
                store.save(match[1], result)
                self.send_json(200, result, headers={"traceparent": result["traceparent"]})
            except ref.Fault as exc:
                self.fail(exc)
            except (ValueError, TypeError):
                self.fail(ref.Fault(400, "VALIDATION_ERROR", "Malformed request"))
            except Exception:  # 예상하지 못한 오류(DB 끊김 등). 내부 사정은 응답에 넣지 않는다.
                self.fail(ref.Fault(500, "UPSTREAM_UNAVAILABLE", "Internal error"))
            finally:
                current.retry_after = current.subject_token = None

    return serve(Handler, port)


# 단독 실행: 첫 줄에 포트 번호를 출력한다. stack.py가 이 줄을 읽어 주소를 안다.
if __name__ == "__main__":
    telemetry.setup("platform-api")  # IMPL_OTLP_ENDPOINT가 있으면 span을 로컬 수집기로 보낸다
    parser = argparse.ArgumentParser()
    parser.add_argument("--runtime", required=True)
    parser.add_argument("--registry", required=True)
    parser.add_argument("--idp", required=True)
    parser.add_argument("--kb", help="push한 Agent의 knowledge/ 자료를 넣을 검색 서비스")
    parser.add_argument("--port", type=int, default=0)
    args = parser.parse_args()
    # 서명 키가 없으면 Runtime이 모든 요청을 거부하고, DB가 없으면 결과를 저장할 수 없으므로 아예 뜨지 않는다.
    for name in (KEY_ENV, DATABASE_ENV):
        if not os.environ.get(name):
            sys.exit(f"{name} is required")
    server = make_server(args.runtime, args.registry, args.idp, os.environ[KEY_ENV], os.environ[DATABASE_ENV], args.port, args.kb)
    print(server.server_address[1], flush=True)
    server.serve_forever()
