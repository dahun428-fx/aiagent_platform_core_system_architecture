"""impl/ 서비스들이 함께 쓰는 도구: 참조 구현 모듈 로딩, 작은 JSON HTTP 서버와 클라이언트, 내부 구간 서명과 서명한 호출."""
from __future__ import annotations

import hmac
import importlib.util
import json
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import telemetry  # 같은 impl/ 폴더의 OTel 도우미

ROOT = Path(__file__).resolve().parents[1]  # 저장소 루트
KEY_ENV = "IMPL_INTERNAL_KEY"  # 내부 구간 서명에 쓰는 공유 비밀값을 담는 환경 변수 이름
DATABASE_ENV = "IMPL_DATABASE_URL"  # 도구 경로 effect ledger가 쓰는 PostgreSQL 주소를 담는 환경 변수 이름
SIGNATURE_HEADER = "X-Internal-Signature"
TIMEOUT_HEADER = "Request-Timeout-Ms"  # 호출자에게 남은 시간(ms). 계약 0.2.0(ADR-038)
VERSION_HEADER = "Agent-Version"  # 정문 API에서 부를 Agent 버전(SemVer). 없으면 Registry의 최신 버전(K9)
SEMVER = re.compile(r"(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)")  # SemVer 2.0의 MAJOR.MINOR.PATCH(앞자리 0 금지)
MAX_BODY = 65536  # 요청 본문 최대 크기(64KB). 이보다 크면 거부한다.
# 받는 쪽이 남은 시간에 맞춰 먼저 504를 돌려줄 수 있도록, 보내는 쪽은 그보다 조금 더 기다린다.
ANSWER_MARGIN_S = 0.1
class TooLarge(Exception):
    """요청 본문이 받는 쪽의 상한보다 크다."""


# 요청 스레드마다 지금 처리 중인 Agent 호출의 deadline(time.monotonic 기준)과 앱에 돌려줄 Retry-After를 담는다.
# ThreadingHTTPServer는 요청 하나를 스레드 하나가 끝까지 처리하므로, 중간 코드를 고치지 않고 다음 구간 호출까지 전달된다.
current = threading.local()


# examples/ 의 참조 구현을 한 번만 불러와 모두가 공유한다.
# sys.modules 에 등록해 두므로 계약 검증기와 Fault 클래스가 어디서 불러도 같은 객체다.
def load_ref():
    if "platform_ref" in sys.modules:
        return sys.modules["platform_ref"]
    spec = importlib.util.spec_from_file_location("platform_ref", ROOT / "examples/python/platform_ref.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules["platform_ref"] = module
    spec.loader.exec_module(module)
    return module


class JsonHandler(BaseHTTPRequestHandler):
    """기본 HTTP 핸들러: 접속 로그를 끄고, 본문 크기를 제한해 JSON을 읽고, JSON으로 응답한다."""

    # 응답은 헤더와 본문을 따로 보낸다. Nagle 알고리즘이 켜져 있으면 본문이 헤더의 ACK를 기다리는데, 받는 쪽이 ACK를
    # 늦추면(delayed ACK, Windows는 최대 200ms) 응답 하나가 그만큼 늦는다. 서비스를 여러 번 거칠수록 쌓이므로 끈다(TCP_NODELAY).
    disable_nagle_algorithm = True

    status_sent = None  # 마지막으로 보낸 응답 상태(span의 http.response.status_code에 쓴다)

    def send_response(self, code, message=None):
        self.status_sent = code
        super().send_response(code, message)

    # 요청마다 찍히는 접속 로그를 끈다.
    def log_message(self, *_):
        pass

    # 요청 본문을 JSON으로 읽는다. 크기가 0이거나 64KB를 넘으면 ValueError.
    def read_json(self):
        size = int(self.headers.get("Content-Length", "0"))
        if size <= 0 or size > MAX_BODY:
            raise ValueError("invalid body size")
        return json.loads(self.rfile.read(size))

    # 요청 본문을 바이트 그대로 읽는다(Agent 패키지 zip). 크기가 0이면 ValueError, limit을 넘으면 TooLarge.
    def read_body(self, limit):
        size = int(self.headers.get("Content-Length", "0"))
        if size <= 0:
            raise ValueError("invalid body size")
        if size > limit:
            raise TooLarge()
        return self.rfile.read(size)

    # JSON 응답을 보낸다. 브라우저가 내용 형식을 추측하지 않도록 nosniff 헤더를 붙인다.
    def send_json(self, status, payload, content_type="application/json", headers=None):
        raw = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("X-Content-Type-Options", "nosniff")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(raw)


# 요청마다 스레드 하나로 처리하는 HTTP 서버.
class Server(ThreadingHTTPServer):
    # 연결 대기열 길이. 기본값 5는 동시 요청이 몰리면(동시 실행 시나리오의 20개) 넘쳐서 연결이 reset된다.
    request_queue_size = 128


# 서버를 127.0.0.1(이 컴퓨터)에만 바인딩한다. port 0이면 OS가 빈 포트를 골라 준다.
def serve(handler_class, port):
    return Server(("127.0.0.1", port), handler_class)


# 두 traceparent가 같은 trace인가. W3C Trace Context에서 trace id는 호출 내내 같고, 부모 span id는 구간마다 바뀐다.
# (헤더는 보내는 쪽 span을 가리키고, 본문의 traceparent는 처음 값 그대로다.)
def same_trace(header, body):
    return isinstance(header, str) and isinstance(body, str) and header.split("-")[1:2] == body.split("-")[1:2]


# 내부 구간 서명: 요청 본문을 키 순서와 공백을 고정한 JSON(참조 구현의 canonical_digest)으로 만든 뒤 HMAC-SHA256으로 서명한다.
# 본문의 identity·policy가 한 글자라도 바뀌면 서명이 맞지 않는다.
# shortcut: 만료 시각이나 nonce가 없어 가로챈 요청을 그대로 다시 보내면 통과한다. 3단계(Identity)에서 워크로드 토큰으로 바꾼다.
def sign(key, body):
    return hmac.new(key.encode(), load_ref().canonical_digest(body).encode(), "sha256").hexdigest()


class ResponseLost(ConnectionError):
    """요청을 보낸 뒤 답을 받기 전에 연결이 끊겼다. upstream이 요청을 실행했는지 알 수 없다.
    (보내기 전의 연결 실패는 그냥 ConnectionError다. 그때는 upstream이 요청을 받지 못한 것이 확실하다.)"""


# JSON HTTP 요청을 보내고 (상태 코드, 헤더, JSON 본문)을 돌려준다.
# 4xx·5xx 응답도 예외 없이 그대로 돌려준다. 시간 안에 답이 없으면 TimeoutError, 연결 자체가 안 되면 ConnectionError,
# 보낸 뒤 답을 받다가 끊기면 ResponseLost.
# shortcut: urllib의 timeout은 소켓 동작 하나(연결, 읽기 한 번)마다 걸린다. 조금씩 흘려 보내는 upstream은 전체로는 더 오래 걸릴 수 있다.
#           실제 upstream을 붙일 때 전체 시간 상한을 따로 둔다.
def call_json(method, url, body=None, headers=None, timeout=5.0):
    data = None if body is None else json.dumps(body).encode()
    return send(Request(url, data=data, method=method, headers={"Content-Type": "application/json", **(headers or {})}), timeout)


# 바이트 본문(zip 같은)을 POST한다. 돌려주는 값과 예외는 call_json과 같다.
def call_bytes(url, data, content_type, headers=None, timeout=5.0):
    return send(Request(url, data=data, method="POST", headers={"Content-Type": content_type, **(headers or {})}), timeout)


# GET으로 바이트 본문(zip 같은)을 받는다. (상태 코드, 바이트). 예외는 call_json과 같다.
def call_bytes_get(url, timeout=5.0):
    try:
        with urlopen(Request(url, method="GET"), timeout=timeout) as response:
            return response.status, response.read()
    except HTTPError as exc:
        return exc.code, exc.read()
    except URLError as exc:
        if isinstance(exc.reason, TimeoutError):
            raise TimeoutError(str(exc)) from exc
        raise ConnectionError(str(exc)) from exc


# OAuth 토큰 엔드포인트처럼 form(application/x-www-form-urlencoded)으로 POST한다(RFC 6749). 돌려주는 값과 예외는 call_json과 같다.
def call_form(url, fields, timeout=5.0):
    data = urlencode(fields).encode()
    return send(Request(url, data=data, method="POST", headers={"Content-Type": "application/x-www-form-urlencoded"}), timeout)


# 만든 요청을 보내고 (상태 코드, 헤더, JSON 본문)을 돌려준다. call_json·call_form이 함께 쓴다.
def send(req, timeout):
    try:
        with urlopen(req, timeout=timeout) as response:
            return response.status, dict(response.headers), json.loads(response.read() or b"null")
    except HTTPError as exc:
        raw = exc.read()
        return exc.code, dict(exc.headers), json.loads(raw) if raw else None
    except TimeoutError:
        raise  # 읽는 중 시간 초과. 이 함수를 빠져나가면서 연결이 닫히므로 upstream도 끊긴 것을 안다.
    except URLError as exc:
        if isinstance(exc.reason, TimeoutError):  # 연결하는 중 시간 초과
            raise TimeoutError(str(exc)) from exc
        raise ConnectionError(str(exc)) from exc
    except OSError as exc:  # 요청은 이미 보냈는데 답을 읽다가 연결이 끊겼다
        raise ResponseLost(str(exc)) from exc


# 내부 서비스(Runtime, Gateway 경로)에 서명한 요청을 보내고 (상태, 헤더, 본문)을 돌려준다.
#   본문 전체에 서명해서, 받는 쪽이 identity·policy가 중간에 바뀌지 않았음을 확인할 수 있게 한다.
#   남은 시간(current.deadline)을 Request-Timeout-Ms로 넘기고, 이미 다 썼으면 보내지 않고 504.
#   받는 쪽이 먼저 504를 줄 수 있게 margin만큼 더 기다리고, 그래도 답이 없으면 504, 연결이 안 되면 503.
# 재시도는 하지 않는다(단계마다 재시도하면 횟수가 곱해진다). 응답 상태의 의미는 부르는 쪽이 정한다.
# extra_headers는 서명 대상이 아닌 헤더(예: 도구 경로로 보내는 위임 토큰 Authorization)다.
def post_signed(url, body, key, traceparent, idempotency_key, name, margin=ANSWER_MARGIN_S, extra_headers=None):
    fault = load_ref().Fault
    # traceparent 헤더는 지금 span(있으면)을 가리킨다. 받는 쪽 span이 이 span의 자식이 된다. 본문의 traceparent는 그대로다.
    headers = {**(extra_headers or {}), "traceparent": telemetry.outgoing_traceparent(traceparent),
               "Idempotency-Key": idempotency_key, SIGNATURE_HEADER: sign(key, body)}
    deadline = getattr(current, "deadline", None)
    left = None if deadline is None else deadline - time.monotonic()
    if left is not None and left * 1000 < 1:
        raise fault(504, "UPSTREAM_TIMEOUT", "Invocation deadline exceeded")
    if left is not None:
        headers[TIMEOUT_HEADER] = str(int(left * 1000))
    try:
        return call_json("POST", url, body, headers, timeout=(left if left is not None else 5.0) + margin)
    except TimeoutError:
        raise fault(504, "UPSTREAM_TIMEOUT", f"{name} timed out") from None
    except ConnectionError:
        raise fault(503, "UPSTREAM_UNAVAILABLE", f"{name} unreachable") from None


# 응답의 Retry-After(초)를 앱 응답까지 전하도록 담아 둔다. 서버의 end_headers가 current.retry_after를 헤더로 붙인다.
def keep_retry_after(headers):
    value = {k.lower(): v for k, v in headers.items()}.get("retry-after")
    if value and value.isascii() and value.isdigit():
        current.retry_after = value


# 이 플랫폼이 아는 Agent 폴더: 참조 구현 예제 agent-demo, templates/agents, impl/agents.
# 정문 API는 이 폴더들의 Manifest만 읽고, Runtime은 코드까지 불러온다. shortcut: 배포 저장소 대신 로컬 폴더를 읽는다.
def agent_dirs():
    ref = load_ref()
    dirs = [ref.BUILTIN_AGENTS / "agent-demo"]
    for parent in (ROOT / "templates" / "agents", Path(__file__).resolve().parent / "agents"):
        dirs += [d for d in sorted(parent.iterdir()) if (d / "agent-manifest.json").is_file()]
    return dirs


GUARD_TIMEOUT_S = 2.0  # 검사 서비스 응답을 기다리는 상한
GUARD_DECISION = "/v1/data/guardrails/decision"  # 검사 서비스의 결정 API(OPA Data API 모양)


# 집행 지점이 공통 검사 서비스(impl/guardrails/guard.py)에 결정을 묻는다. guard_url이 없으면 검사하지 않는다(테스트용 단독 서비스).
# 거부면 403 "Blocked by guardrail: <규칙>"(검사한 내용은 넣지 않는다). 닿지 않거나 결정이 아닌 답이면 통과시키지 않고 503(fail closed).
def guard_check(guard_url, point, text, identity, traceparent, **fields):
    if not guard_url:
        return
    fault = load_ref().Fault
    given = {"point": point, "text": text, "tenantId": identity["tenantId"], "agentId": identity["agentId"],
             "traceparent": traceparent, **fields}
    try:
        status, _, out = call_json("POST", guard_url.rstrip("/") + GUARD_DECISION, {"input": given},
                                   {"traceparent": telemetry.outgoing_traceparent(traceparent)}, timeout=GUARD_TIMEOUT_S)
        allow = out["result"]["allow"] if status == 200 else None
    except (ConnectionError, TimeoutError, ValueError, KeyError, TypeError):
        allow = None
    if allow is True:
        return
    if allow is False:
        raise fault(403, "FORBIDDEN", "Blocked by guardrail: " + ", ".join(r["rule"] for r in out["result"]["reasons"]))
    raise fault(503, "UPSTREAM_UNAVAILABLE", "Guardrail service unavailable")
