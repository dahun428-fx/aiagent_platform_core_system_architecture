"""IdP stub(impl/identity/idp.py)에 토큰을 요청하는 작은 클라이언트. 시나리오 실행기, make skeleton, 테스트가 함께 쓴다.

모두 OAuth 2.0 토큰 엔드포인트(POST /token, form)를 부른다. 실패하면 (상태, 오류 본문)을 담은 TokenError.
"""
from __future__ import annotations

import base64
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from common import call_form  # noqa: E402

TOKEN_EXCHANGE = "urn:ietf:params:oauth:grant-type:token-exchange"  # RFC 8693
ACCESS_TOKEN_TYPE = "urn:ietf:params:oauth:token-type:access_token"


class TokenError(Exception):
    def __init__(self, status, body):
        self.status, self.body = status, body
        super().__init__(f"{status} {body}")


# 토큰 엔드포인트를 부르고 access_token을 돌려준다.
def request_token(idp_url, fields):
    status, _, body = call_form(idp_url + "/token", fields)
    if status != 200:
        raise TokenError(status, body)
    return body["access_token"]


# 앱 사용자 토큰(RFC 9068). shortcut: IdP stub의 사용자 로그인은 password grant 흉내다(비밀번호 없음).
# expires_in을 주면 그 수명(초, 음수면 이미 만료)으로 발급한다. 만료 토큰 시나리오용 stub 기능이다.
def user_token(idp_url, username, expires_in=None):
    fields = {"grant_type": "password", "username": username}
    if expires_in is not None:
        fields["stub_expires_in"] = str(expires_in)
    return request_token(idp_url, fields)


# Agent workload 토큰. 주체(sub)는 SPIFFE ID spiffe://<trust-domain>/agent/<name>.
def workload_token(idp_url, agent):
    return request_token(idp_url, {"grant_type": "client_credentials", "client_id": agent})


# RFC 8693 토큰 교환: 사용자 토큰(subject) + Agent workload 토큰(actor) → 도구 하나(resource, RFC 8707)에만 쓰는 위임 토큰.
def exchange(idp_url, subject, actor, resource, scope):
    fields = {"grant_type": TOKEN_EXCHANGE, "subject_token": subject, "subject_token_type": ACCESS_TOKEN_TYPE,
              "resource": resource, "scope": scope}
    if actor is not None:
        fields.update(actor_token=actor, actor_token_type=ACCESS_TOKEN_TYPE)
    return request_token(idp_url, fields)


# 서명은 그대로 두고 본문(payload)의 sub만 바꾼 토큰. 변조 토큰 시나리오용.
def tamper(token, sub="user-admin"):
    header, payload, signature = token.split(".")
    claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    claims["sub"] = sub
    forged = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()
    return ".".join((header, forged, signature))
