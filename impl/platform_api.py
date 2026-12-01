"""Agent Platform APIs: 앱이 Agent를 부르는 정문 API. Registry에 등록된 Agent만 호출한다.

GET  /v1/agents/<id>                               등록된 Agent의 Agent Card(Registry 최신 버전), 없으면 404
POST /v1/agents/<id>/invocations                   호출. 등록되지 않은 Agent면 404, Registry에 닿지 않으면 503
GET  /v1/agents/<id>/invocations/<invocationId>    저장된 호출 결과(PostgreSQL 표 invocations)
인증은 IdP stub(impl/identity/idp.py)이 발급한 RFC 9068 JWT를 JWKS로 검증한다(없거나 틀리면 401, tenant가 다르면 403).
오류는 RFC 9457 Problem Details, trace는 W3C traceparent(없으면 새로 만들어 응답 헤더로 돌려줌).

호출 실행(정책·Runtime)은 아직 참조 구현의 Platform을 쓰고, 모델·도구 호출만 별도 Agent Gateway 서비스
(모델 경로, 도구 경로)로 HTTP를 거쳐 보낸다. K3(Identity)·K4(Runtime)에서 바꾼다.

모델 경로로 가는 요청에는 공유 비밀값(환경 변수 IMPL_INTERNAL_KEY)으로 만든 서명을 붙인다.
Agent 호출마다 deadline을 정한다: 요청 본문의 execution.timeoutMs와 앱이 보낸 Request-Timeout-Ms 중 짧은 쪽.
모델 경로에는 남은 시간을 Request-Timeout-Ms로 넘기고, 시간이 다 되면 504 UPSTREAM_TIMEOUT.
Credential Broker는 아직 도구 경로 프로세스 안에 있다(네트워크 분리는 후속 조각).
GET /_audit 은 이 프로세스의 감사 기록을 돌려준다 (로컬 시나리오 확인용).
"""
from __future__ import annotations

import argparse
import os
import re
import sys
import threading
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import jwt  # noqa: E402
import psycopg  # noqa: E402
from psycopg.types.json import Jsonb  # noqa: E402

from common import (DATABASE_ENV, KEY_ENV, SIGNATURE_HEADER, TIMEOUT_HEADER, JsonHandler, call_json, load_ref,  # noqa: E402
                    serve, sign)

ref = load_ref()
ID = r"[a-z][a-z0-9.-]{1,63}"  # Agent 이름(Registry와 같은 규칙)
AGENT_PATH = re.compile(f"/v1/agents/({ID})")
INVOKE_PATH = re.compile(f"/v1/agents/({ID})/invocations")
RESULT_PATH = re.compile(f"/v1/agents/({ID})/invocations/(inv-[0-9a-f]{{32}})")
PLATFORM_AUDIENCE = "agent-platform"  # 정문 API가 받는 토큰의 대상(aud)
REF_TOKEN = "Bearer mock-user"  # 참조 구현 Platform.invoke가 받는 고정 토큰(정문 밖으로 나가지 않음)
REGISTRY_WAIT_S = 2.0  # Registry 확인을 기다리는 상한(초). 로컬 스켈레톤용 값이다.
# 모델 경로가 남은 시간에 맞춰 먼저 504를 돌려줄 수 있도록, 여기서는 그보다 조금 더 기다린다.
ANSWER_MARGIN_S = 0.1
# 모델 경로가 돌려준 upstream 실패 상태와 오류 코드(계약 0.2.0, ADR-038)
UPSTREAM_FAULTS = {429: "RATE_LIMITED", 502: "UPSTREAM_ERROR", 503: "UPSTREAM_UNAVAILABLE", 504: "UPSTREAM_TIMEOUT"}
# 요청 스레드마다 지금 처리 중인 Agent 호출의 deadline(time.monotonic 기준)을 담는다.
# ThreadingHTTPServer는 요청 하나를 스레드 하나가 끝까지 처리하므로, Runtime을 고치지 않고 모델 호출까지 전달된다.
current = threading.local()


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


# Gateway의 한 경로(모델·도구)에 서명한 요청을 보내고 (상태, 헤더, 본문)을 돌려준다. 두 경로가 함께 쓰는 부분:
#   남은 시간을 Request-Timeout-Ms로 넘기고(이미 다 썼으면 보내지 않고 504), 연결 실패는 503, 시간 초과는 504.
#   정책 거부 403과 Gateway가 정한 upstream 실패(429·502·503·504)는 같은 상태로 전하고, Retry-After도 앱 응답까지 전한다.
# 재시도는 Gateway가 이미 했으므로 여기서는 다시 시도하지 않는다(단계마다 재시도하면 횟수가 곱해진다).
def post_signed(url, body, key, traceparent, idempotency_key, name):
    # 본문 전체에 서명해서, Gateway가 identity·policy가 중간에 바뀌지 않았음을 확인할 수 있게 한다.
    headers = {"traceparent": traceparent, "Idempotency-Key": idempotency_key, SIGNATURE_HEADER: sign(key, body)}
    deadline = getattr(current, "deadline", None)
    left = None if deadline is None else deadline - time.monotonic()
    if left is not None and left * 1000 < 1:
        raise ref.Fault(504, "UPSTREAM_TIMEOUT", "Invocation deadline exceeded")
    if left is not None:
        headers[TIMEOUT_HEADER] = str(int(left * 1000))
    try:
        # Gateway가 남은 시간에 맞춰 먼저 504를 줄 수 있도록 여기서는 조금 더(ANSWER_MARGIN_S) 기다린다.
        status, resp_headers, out = call_json("POST", url, body, headers,
                                              timeout=(left if left is not None else 5.0) + ANSWER_MARGIN_S)
    except TimeoutError:
        raise ref.Fault(504, "UPSTREAM_TIMEOUT", f"Agent Gateway {name} route timed out") from None
    except ConnectionError:
        raise ref.Fault(503, "UPSTREAM_UNAVAILABLE", f"Agent Gateway {name} route unreachable") from None
    if status == 403:
        raise ref.Fault(403, "FORBIDDEN", "Policy denied")
    if status in UPSTREAM_FAULTS:
        # Gateway가 준 Retry-After(초)를 앱 응답까지 전한다. 아래 Handler.end_headers가 헤더로 붙인다.
        retry_after = {k.lower(): v for k, v in resp_headers.items()}.get("retry-after")
        if retry_after and retry_after.isascii() and retry_after.isdigit():
            current.retry_after = retry_after
        detail = "Rate limit exceeded" if status == 429 else f"{name.capitalize()} upstream failed"
        raise ref.Fault(status, UPSTREAM_FAULTS[status], detail)
    return status, out


class HttpModelRoute:
    """ref.ModelGateway.invoke 와 같은 모양의 함수를 HTTP로 구현한다. 오류 응답은 다시 ref.Fault 로 바꾼다.

    이 클래스로 바꿔 끼우기만 하면 Runtime 코드는 손대지 않고 모델 호출이 네트워크를 넘게 된다.
    """

    def __init__(self, base_url, key):
        self.base_url = base_url.rstrip("/")
        self.key = key  # 모델 경로와 공유하는 서명 키

    # Runtime이 모델을 부를 때마다 실행된다: model-request를 만들어 모델 경로 서비스로 보낸다.
    def invoke(self, content, identity, policy, traceparent):
        body = {"capability": "chat", "messages": [{"role": "user", "content": content}],
                "identity": identity, "policy": policy, "traceparent": traceparent}
        # shortcut: 모델 호출마다 새 키를 만들어서 앱이 재시도해도 여기서는 중복이 걸러지지 않는다.
        #           모델 호출은 외부 효과가 없어 지금은 문제가 없다. 비용 중복을 막아야 할 때 앱 키로부터 만든다.
        status, out = post_signed(self.base_url + "/v1/model-invocations", body, self.key, traceparent,
                                  "model-" + uuid.uuid4().hex, "model")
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

    def __init__(self, base_url, key):
        self.base_url = base_url.rstrip("/")
        self.key = key  # 도구 경로와 공유하는 서명 키

    def invoke(self, request):
        status, out = post_signed(self.base_url + "/v1/tool-invocations", request, self.key, request["traceparent"],
                                  request["idempotencyKey"], "tool")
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


# Registry에서 그 Agent의 최신 Agent Card를 읽는다. 등록되지 않았으면 404, Registry에 닿지 않으면 503(등록 여부를 모르므로 호출하지 않음).
# Registry는 최대 2초(REGISTRY_WAIT_S) 기다리되, 이번 호출의 deadline(current.deadline)이 더 이르면 그때까지만 기다린다.
# 기다리다 끝났을 때: deadline 때문에 끊었으면 앱의 시간이 다 된 것이라 504, 2초 상한에 걸렸으면 Registry 장애라 503.
def registered_card(registry_url, agent_id, traceparent):
    deadline = getattr(current, "deadline", None)
    left = None if deadline is None else deadline - time.monotonic()
    if left is not None and left <= 0:
        raise ref.Fault(504, "UPSTREAM_TIMEOUT", "Invocation deadline exceeded")
    deadline_bound = left is not None and left < REGISTRY_WAIT_S
    try:
        status, _, card = call_json("GET", f"{registry_url}/v1/agents/{agent_id}", None,
                                    {"traceparent": traceparent} if traceparent else None,
                                    timeout=left if deadline_bound else REGISTRY_WAIT_S)
    except TimeoutError:
        if deadline_bound:
            raise ref.Fault(504, "UPSTREAM_TIMEOUT", "Invocation deadline exceeded") from None
        raise ref.Fault(503, "UPSTREAM_UNAVAILABLE", "Agent Registry unreachable") from None
    except ConnectionError:
        raise ref.Fault(503, "UPSTREAM_UNAVAILABLE", "Agent Registry unreachable") from None
    if status == 404:
        raise ref.Fault(404, "NOT_FOUND", "Agent is not registered")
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
# 호출 실행은 참조 구현의 Platform.invoke에 맡긴다(모델·도구 호출만 HttpModelRoute·HttpToolRoute로 교체).
# 사용자 인증은 IdP 토큰 검증으로 한다. shortcut: 정책·Runtime은 아직 참조 구현이라, 검증을 통과한 호출을 참조 구현이 받는
# 고정 토큰(REF_TOKEN)으로 넘기고, 참조 구현은 토큰의 사용자 대신 예제 identity로 실행한다. K4(Runtime)에서 토큰의 신원을 넘긴다.
# Agent 코드는 참조 구현 예제(agent-demo), templates/agents, impl/agents 폴더에서 읽지만, Registry에 등록된 Agent만 호출된다.
def make_server(gateway_url, tools_url, registry_url, idp_url, key, database_url, port=0):
    jwks = jwt.PyJWKClient(idp_url + "/.well-known/jwks.json", timeout=2)
    platform = ref.Platform(agents_dir=ref.ROOT / "templates/agents")
    for agent_dir in sorted((Path(__file__).resolve().parent / "agents").iterdir()):
        platform.register(agent_dir)
    route = HttpModelRoute(gateway_url, key)
    # Runtime도 모델·도구 참조를 따로 들고 있으므로 두 곳을 모두 바꿔야 한다.
    platform.model = platform.runtime.model = route
    platform.tools = platform.runtime.tools = HttpToolRoute(tools_url, key)
    store = InvocationStore(database_url)

    class Handler(JsonHandler):
        # Gateway가 준 Retry-After를 앱 응답 헤더에 끼워 넣는다(post_signed가 current.retry_after에 담아 둔다).
        def end_headers(self):
            if getattr(current, "retry_after", None):
                self.send_header("Retry-After", current.retry_after)
            super().end_headers()

        # 오류는 RFC 9457 Problem Details로, 요청의 traceparent에서 trace id를 담는다.
        # 401에는 RFC 6750의 WWW-Authenticate 헤더를 붙여 Bearer 토큰이 필요하다고 알린다.
        def fail(self, exc):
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

        # POST /v1/agents/<id>/invocations: 등록된 Agent인지 Registry에 확인한 뒤 호출하고, 결과를 저장해 돌려준다.
        # deadline은 본문의 execution.timeoutMs와 Request-Timeout-Ms 헤더 중 짧은 쪽이고, 요청이 들어온 순간부터 잰다.
        def do_POST(self):
            current.retry_after = None
            trace = self.headers.get("traceparent")
            try:
                claims = self.authenticate()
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
                    registered_card(registry_url, match[1], trace)
                    result = platform.invoke(match[1], body, REF_TOKEN, self.headers.get("Idempotency-Key"), trace)
                finally:
                    current.deadline = None
                store.save(match[1], result)
                self.send_json(200, result, headers={"traceparent": result["traceparent"]})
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
    parser = argparse.ArgumentParser()
    parser.add_argument("--gateway", required=True)
    parser.add_argument("--tools", required=True)
    parser.add_argument("--registry", required=True)
    parser.add_argument("--idp", required=True)
    parser.add_argument("--port", type=int, default=0)
    args = parser.parse_args()
    # 서명 키가 없으면 모델 경로가 모든 요청을 거부하고, DB가 없으면 결과를 저장할 수 없으므로 아예 뜨지 않는다.
    for name in (KEY_ENV, DATABASE_ENV):
        if not os.environ.get(name):
            sys.exit(f"{name} is required")
    server = make_server(args.gateway, args.tools, args.registry, args.idp, os.environ[KEY_ENV], os.environ[DATABASE_ENV], args.port)
    print(server.server_address[1], flush=True)
    server.serve_forever()
