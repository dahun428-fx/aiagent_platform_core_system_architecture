"""로컬 IdP stub: 사람·Agent workload 토큰을 발급하고, RFC 8693 토큰 교환으로 도구 하나에만 쓰는 위임 토큰을 만든다.

토큰은 모두 RFC 9068 JWT access token(헤더 typ at+jwt, RS256)이다. 서명 키는 실행마다 새로 만들어 메모리에만 두고,
공개 키는 JWKS(/.well-known/jwks.json)로 공개한다. 받는 쪽은 토큰을 디코딩만 하지 않고 이 공개 키로 검증한다.

GET  /.well-known/openid-configuration   발견 문서(발급자, JWKS 주소, 토큰 엔드포인트, 지원 grant)
GET  /.well-known/jwks.json              서명 검증용 공개 키
POST /token (form, RFC 6749)
  grant_type=password            앱 사용자 토큰(aud agent-platform). shortcut: 비밀번호 없이 정해 둔 사용자만. 실제는 OIDC 로그인
  grant_type=client_credentials  Agent workload 토큰(sub = SPIFFE ID). shortcut: attestation 없음. 실제는 SPIRE 같은 발급자
  grant_type=token-exchange      사용자 토큰(subject) + workload 토큰(actor) → 위임 토큰(sub 사용자, act Agent, aud 도구 하나)
오류는 RFC 6749의 {"error", "error_description"}와 400. 토큰 응답에는 Cache-Control: no-store를 붙인다.
"""
from __future__ import annotations

import argparse
import re
import sys
import time
import uuid
from pathlib import Path
from urllib.parse import parse_qs

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from common import MAX_BODY, JsonHandler, serve  # noqa: E402

PLATFORM_AUDIENCE = "agent-platform"  # 정문 API(Agent Platform APIs)가 받는 토큰의 대상
TRUST_DOMAIN = "agent-platform.local"  # SPIFFE trust domain
TOKEN_EXCHANGE = "urn:ietf:params:oauth:grant-type:token-exchange"
ACCESS_TOKEN_TYPE = "urn:ietf:params:oauth:token-type:access_token"
USER_TTL_S, WORKLOAD_TTL_S, DELEGATED_TTL_S = 900, 300, 60  # 위임 토큰은 짧게
AGENT_NAME = re.compile(r"[a-z][a-z0-9.-]{1,63}")
# shortcut: 사용자 디렉터리 대신 정해 둔 사용자. scope는 공백으로 구분(RFC 6749).
USERS = {"user-demo": {"tenant_id": "tenant-demo", "scope": "agents.invoke models.invoke tools.read"},
         "user-other": {"tenant_id": "tenant-other", "scope": "agents.invoke models.invoke tools.read"},
         "user-viewer": {"tenant_id": "tenant-demo", "scope": "models.invoke"},  # Agent 호출 권한이 없는 사용자
         # 평가 하네스 계정: 등록 전 후보 버전을 Agent-Version 헤더로 부를 수 있다(agents.evaluate)
         "user-developer": {"tenant_id": "tenant-demo", "scope": "agents.publish agents.invoke models.invoke tools.read"},  # Agent를 올리는 개발자
         "user-evaluator": {"tenant_id": "tenant-demo", "scope": "agents.invoke agents.evaluate models.invoke tools.read"}}


class OAuthError(Exception):
    """토큰 엔드포인트 오류(RFC 6749 5.2). 응답은 400과 {"error", "error_description"}."""

    def __init__(self, error, description):
        self.error, self.description = error, description
        super().__init__(description)


class Issuer:
    """서명 키 하나로 토큰을 발급하고 검증한다. 키는 실행마다 새로 만든다(파일에 남기지 않음)."""

    def __init__(self, url):
        self.url = url
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.kid = uuid.uuid4().hex[:16]

    # JWKS: 공개 키 하나. kid로 어떤 키로 서명했는지 찾는다.
    def jwks(self):
        jwk = jwt.algorithms.RSAAlgorithm.to_jwk(self.key.public_key(), as_dict=True)
        return {"keys": [{**jwk, "kid": self.kid, "use": "sig", "alg": "RS256"}]}

    # RFC 9068 JWT access token 하나를 서명한다. 필수 클레임 iss, sub, aud, exp, iat, jti, client_id를 넣는다.
    def sign(self, sub, aud, client_id, ttl, **claims):
        now = int(time.time())
        payload = {"iss": self.url, "sub": sub, "aud": aud, "client_id": client_id, "iat": now, "exp": now + ttl,
                   "jti": uuid.uuid4().hex, **claims}
        return jwt.encode(payload, self.key, algorithm="RS256", headers={"typ": "at+jwt", "kid": self.kid})

    # 이 IdP가 서명한 토큰인지, 만료되지 않았는지, 대상이 맞는지 검증하고 클레임을 돌려준다. 아니면 invalid_grant.
    def verify(self, token, audience, name):
        try:
            if jwt.get_unverified_header(token).get("typ") != "at+jwt":
                raise jwt.InvalidTokenError("not an RFC 9068 access token")
            return jwt.decode(token, self.key.public_key(), algorithms=["RS256"], audience=audience, issuer=self.url,
                              options={"require": ["iss", "sub", "aud", "exp", "iat", "jti", "client_id"]})
        except jwt.InvalidTokenError:
            raise OAuthError("invalid_grant", f"{name} is invalid") from None

    # grant_type=password: 정해 둔 사용자에게 정문 API용 토큰을 준다. stub_expires_in은 만료 시나리오용 stub 기능.
    def user_token(self, form):
        user = USERS.get(form.get("username"))
        if user is None:
            raise OAuthError("invalid_grant", "Unknown user")
        ttl = max(-3600, min(USER_TTL_S, int(form.get("stub_expires_in", USER_TTL_S))))
        return self.sign(form["username"], PLATFORM_AUDIENCE, "agent-platform-app", ttl, **user), ttl

    # grant_type=client_credentials: Agent workload 토큰. 주체는 SPIFFE ID이고 사람 정보(tenant, scope)는 넣지 않는다.
    # 대상은 이 IdP 자신이다(토큰 교환의 actor로만 쓴다).
    def workload_token(self, form):
        agent = form.get("client_id", "")
        if not AGENT_NAME.fullmatch(agent):
            raise OAuthError("invalid_client", "Unknown workload")
        spiffe_id = f"spiffe://{TRUST_DOMAIN}/agent/{agent}"
        return self.sign(spiffe_id, self.url, spiffe_id, WORKLOAD_TTL_S), WORKLOAD_TTL_S

    # grant_type=token-exchange(RFC 8693): 사용자가 가진 scope 안에서, 도구 하나(resource, RFC 8707)에만, 짧게 쓰는 위임 토큰.
    # 주체(sub)는 사용자 그대로이고 act.sub에 대신 일하는 Agent를 적는다. subject는 정문용 사용자 토큰만 받는다(재교환 금지).
    def exchange(self, form):
        if not form.get("actor_token"):
            raise OAuthError("invalid_request", "actor_token is required for delegation")
        resource = form.get("resource")
        if not resource:
            raise OAuthError("invalid_target", "resource is required")
        subject = self.verify(form.get("subject_token", ""), PLATFORM_AUDIENCE, "subject_token")
        # actor는 대상이 이 IdP인 토큰, 곧 workload 토큰만 통과한다(사람 토큰의 대상은 agent-platform).
        actor = self.verify(form.get("actor_token", ""), self.url, "actor_token")
        requested = form.get("scope", "").split()
        if not requested or not set(requested) <= set(subject["scope"].split()):
            raise OAuthError("invalid_scope", "Requested scope exceeds the subject's scope")
        token = self.sign(subject["sub"], resource, actor["sub"], DELEGATED_TTL_S, scope=" ".join(requested),
                          tenant_id=subject["tenant_id"], act={"sub": actor["sub"]})
        return token, DELEGATED_TTL_S

    # 토큰 엔드포인트: grant_type에 따라 발급하고 OAuth 토큰 응답을 만든다.
    def token(self, form):
        grants = {"password": self.user_token, "client_credentials": self.workload_token, TOKEN_EXCHANGE: self.exchange}
        grant = grants.get(form.get("grant_type"))
        if grant is None:
            raise OAuthError("unsupported_grant_type", "Unsupported grant_type")
        token, ttl = grant(form)
        response = {"access_token": token, "token_type": "Bearer", "expires_in": ttl}
        if form.get("grant_type") == TOKEN_EXCHANGE:
            response["issued_token_type"] = ACCESS_TOKEN_TYPE
        return response


# HTTP 서버를 만든다. 발급자(iss)는 서버가 실제로 바인딩한 주소다.
def make_server(port=0):
    server = serve(JsonHandler, port)
    issuer = Issuer(f"http://127.0.0.1:{server.server_address[1]}")

    class Handler(JsonHandler):
        # GET: 기동 확인, 발견 문서, JWKS.
        def do_GET(self):
            if self.path == "/health/ready":
                self.send_json(200, {"status": "ok"})
            elif self.path == "/.well-known/openid-configuration":
                self.send_json(200, {"issuer": issuer.url, "jwks_uri": issuer.url + "/.well-known/jwks.json",
                                     "token_endpoint": issuer.url + "/token",
                                     "grant_types_supported": ["password", "client_credentials", TOKEN_EXCHANGE],
                                     "id_token_signing_alg_values_supported": ["RS256"]})
            elif self.path == "/.well-known/jwks.json":
                self.send_json(200, issuer.jwks())
            else:
                self.send_json(404, {"error": "not_found"})

        # POST /token: form을 읽어 발급한다. 성공·실패 모두 캐시하지 않게 한다(RFC 6749 5.1).
        def do_POST(self):
            no_store = {"Cache-Control": "no-store"}
            try:
                if self.path != "/token":
                    raise OAuthError("invalid_request", "Unknown path")
                size = int(self.headers.get("Content-Length", "0"))
                if size <= 0 or size > MAX_BODY:
                    raise OAuthError("invalid_request", "Invalid body size")
                form = {k: v[0] for k, v in parse_qs(self.rfile.read(size).decode()).items()}
                self.send_json(200, issuer.token(form), headers=no_store)
            except OAuthError as exc:
                self.send_json(400, {"error": exc.error, "error_description": exc.description}, headers=no_store)
            except (ValueError, KeyError):
                self.send_json(400, {"error": "invalid_request", "error_description": "Malformed request"}, headers=no_store)

    Handler.issuer = issuer  # 테스트가 같은 키로 서명해 보기 위해 꺼내 쓴다
    server.RequestHandlerClass = Handler
    return server


# 단독 실행: 첫 줄에 포트 번호를 출력한다. stack.py가 이 줄을 읽어 주소를 안다.
if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=0)
    args = parser.parse_args()
    server = make_server(args.port)
    print(server.server_address[1], flush=True)
    server.serve_forever()
