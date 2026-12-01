"""K3 Agent Identity: IdP stub이 사용자·workload 토큰(RFC 9068 JWT)을 발급하고, RFC 8693으로 도구용 위임 토큰을 바꿔 준다.

토큰은 IdP가 공개한 JWKS로 검증한다(토큰을 디코딩만 해서 믿지 않는다). IdP는 이 테스트 안에서 띄운다.
"""
import sys
import threading
import unittest
from pathlib import Path

import jwt

IMPL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(IMPL))

from common import call_form, call_json  # noqa: E402
from identity import client  # noqa: E402

PLATFORM_AUDIENCE = "agent-platform"
TOOL = "urn:agent-platform:tool:tool-search"  # 위임 토큰을 쓸 도구 하나(RFC 8707 resource)
WORKLOAD = "spiffe://agent-platform.local/agent/invoice-summary"


class IdentityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from identity import idp
        cls.server = idp.make_server(0)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.url = f"http://127.0.0.1:{cls.server.server_address[1]}"
        cls.jwks = jwt.PyJWKClient(cls.url + "/.well-known/jwks.json")

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    # IdP가 공개한 JWKS의 공개 키로 서명·만료·발급자·대상을 검증하고 클레임을 돌려준다.
    def verify(self, token, audience):
        key = self.jwks.get_signing_key_from_jwt(token)
        return jwt.decode(token, key, algorithms=["RS256"], audience=audience, issuer=self.url,
                          options={"require": ["iss", "sub", "aud", "exp", "iat", "jti", "client_id"]})

    # OAuth 오류 응답(RFC 6749): 400과 error 코드
    def assertOAuthError(self, fields, error):
        status, headers, body = call_form(self.url + "/token", fields)
        self.assertEqual((status, body["error"]), (400, error))
        self.assertEqual({k.lower(): v for k, v in headers.items()}.get("cache-control"), "no-store")

    # 사용자·workload 토큰과 교환에 쓸 기본 재료
    def tokens(self):
        return client.user_token(self.url, "user-demo"), client.workload_token(self.url, "invoice-summary")

    # 발견 문서: 발급자, JWKS 주소, 토큰 엔드포인트, 지원하는 grant(토큰 교환 포함)
    def test_discovery_document(self):
        status, _, doc = call_json("GET", self.url + "/.well-known/openid-configuration")
        self.assertEqual(status, 200)
        self.assertEqual((doc["issuer"], doc["jwks_uri"], doc["token_endpoint"]),
                         (self.url, self.url + "/.well-known/jwks.json", self.url + "/token"))
        self.assertIn(client.TOKEN_EXCHANGE, doc["grant_types_supported"])

    # 사용자 토큰은 RFC 9068 JWT access token: typ at+jwt, RS256, 필수 클레임, 정문 API 대상, tenant와 scope
    def test_user_token_is_rfc9068_jwt(self):
        token = client.user_token(self.url, "user-demo")
        self.assertEqual((jwt.get_unverified_header(token)["typ"], jwt.get_unverified_header(token)["alg"]), ("at+jwt", "RS256"))
        claims = self.verify(token, PLATFORM_AUDIENCE)
        self.assertEqual((claims["sub"], claims["tenant_id"]), ("user-demo", "tenant-demo"))
        self.assertIn("agents.invoke", claims["scope"].split())

    # 모르는 사용자에게는 발급하지 않는다.
    def test_unknown_user_is_rejected(self):
        self.assertOAuthError({"grant_type": "password", "username": "nobody"}, "invalid_grant")

    # stub 수명이 음수면 이미 만료된 토큰이 나오고, 검증하면 만료로 거부된다.
    def test_expired_token_fails_verification(self):
        token = client.user_token(self.url, "user-demo", expires_in=-60)
        with self.assertRaises(jwt.ExpiredSignatureError):
            self.verify(token, PLATFORM_AUDIENCE)

    # workload 토큰의 주체는 SPIFFE ID다. 사람 토큰과 섞이지 않게 tenant·사용자 정보를 담지 않는다.
    def test_workload_token_has_spiffe_subject(self):
        claims = self.verify(client.workload_token(self.url, "invoice-summary"), self.url)
        self.assertEqual((claims["sub"], claims["client_id"]), (WORKLOAD, WORKLOAD))
        self.assertNotIn("tenant_id", claims)

    # 교환한 위임 토큰: 주체는 사용자 그대로, act에 대신 일하는 Agent, 대상은 도구 하나, 수명 60초 이하, 요청한 scope만.
    def test_exchange_binds_actor_and_single_audience(self):
        user, workload = self.tokens()
        claims = self.verify(client.exchange(self.url, user, workload, TOOL, "tools.read"), TOOL)
        self.assertEqual((claims["sub"], claims["act"], claims["aud"], claims["scope"], claims["tenant_id"]),
                         ("user-demo", {"sub": WORKLOAD}, TOOL, "tools.read", "tenant-demo"))
        self.assertLessEqual(claims["exp"] - claims["iat"], 60)

    # 위임 토큰은 정문 API(agent-platform) 대상이 아니므로 정문에서는 검증에 실패한다(token passthrough 방지).
    def test_exchanged_token_is_not_valid_for_platform(self):
        user, workload = self.tokens()
        with self.assertRaises(jwt.InvalidAudienceError):
            self.verify(client.exchange(self.url, user, workload, TOOL, "tools.read"), PLATFORM_AUDIENCE)

    # 사용자가 가진 것보다 넓은 scope는 교환해 주지 않는다.
    def test_exchange_refuses_wider_scope(self):
        user, workload = self.tokens()
        self.assertOAuthError({"grant_type": client.TOKEN_EXCHANGE, "subject_token": user, "actor_token": workload,
                               "subject_token_type": client.ACCESS_TOKEN_TYPE, "actor_token_type": client.ACCESS_TOKEN_TYPE,
                               "resource": TOOL, "scope": "tools.read tools.write"}, "invalid_scope")

    # 위임에는 대신 일하는 Agent(actor)가 있어야 한다. 없거나, 사람 토큰을 actor로 내면 거부한다.
    def test_exchange_requires_workload_actor(self):
        user, _ = self.tokens()
        base = {"grant_type": client.TOKEN_EXCHANGE, "subject_token": user, "subject_token_type": client.ACCESS_TOKEN_TYPE,
                "resource": TOOL, "scope": "tools.read"}
        self.assertOAuthError(base, "invalid_request")
        self.assertOAuthError({**base, "actor_token": user, "actor_token_type": client.ACCESS_TOKEN_TYPE}, "invalid_grant")

    # 변조한 사용자 토큰, 이미 교환한 위임 토큰(다시 교환해 범위를 넓히는 것)은 subject로 받지 않는다.
    def test_exchange_requires_genuine_user_subject(self):
        user, workload = self.tokens()
        delegated = client.exchange(self.url, user, workload, TOOL, "tools.read")
        for label, subject in (("tampered", client.tamper(user)), ("re-exchange", delegated)):
            with self.subTest(label):
                self.assertOAuthError({"grant_type": client.TOKEN_EXCHANGE, "subject_token": subject, "actor_token": workload,
                                       "subject_token_type": client.ACCESS_TOKEN_TYPE,
                                       "actor_token_type": client.ACCESS_TOKEN_TYPE, "resource": TOOL, "scope": "tools.read"},
                                      "invalid_grant")

    # RFC 9068 access token이 아닌 JWT(헤더 typ가 at+jwt가 아님)는 같은 키로 서명됐어도 subject로 받지 않는다.
    def test_exchange_rejects_non_access_token_subject(self):
        import time
        issuer = self.server.RequestHandlerClass.issuer
        now = int(time.time())
        id_like = jwt.encode({"iss": self.url, "sub": "user-demo", "aud": PLATFORM_AUDIENCE, "client_id": "x", "iat": now,
                              "exp": now + 60, "jti": "j", "scope": "tools.read", "tenant_id": "tenant-demo"},
                             issuer.key, algorithm="RS256", headers={"typ": "JWT", "kid": issuer.kid})
        _, workload = self.tokens()
        self.assertOAuthError({"grant_type": client.TOKEN_EXCHANGE, "subject_token": id_like, "actor_token": workload,
                               "subject_token_type": client.ACCESS_TOKEN_TYPE, "actor_token_type": client.ACCESS_TOKEN_TYPE,
                               "resource": TOOL, "scope": "tools.read"}, "invalid_grant")

    # 대상 도구(resource)가 없으면 어디에 쓸 토큰인지 정할 수 없으므로 거부한다(RFC 8707 invalid_target).
    def test_exchange_requires_resource(self):
        user, workload = self.tokens()
        self.assertOAuthError({"grant_type": client.TOKEN_EXCHANGE, "subject_token": user, "actor_token": workload,
                               "subject_token_type": client.ACCESS_TOKEN_TYPE, "actor_token_type": client.ACCESS_TOKEN_TYPE,
                               "scope": "tools.read"}, "invalid_target")


class PlatformTokenVerificationTests(unittest.TestCase):
    """정문 API의 토큰 검증(platform_api.verify_token)만 따로 본다. 테스트가 만든 키로 서명하므로 IdP가 필요 없다."""

    @classmethod
    def setUpClass(cls):
        from cryptography.hazmat.primitives.asymmetric import rsa
        cls.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cls.jwks = type("Jwks", (), {"get_signing_key_from_jwt": lambda _self, token: cls.key.public_key()})()

    # 테스트 키로 서명한 토큰. typ와 클레임을 바꿔 가며 쓴다.
    def token(self, typ="at+jwt", **claims):
        import time
        now = int(time.time())
        payload = {"iss": "http://idp", "sub": "user-demo", "aud": PLATFORM_AUDIENCE, "client_id": "app", "iat": now,
                   "exp": now + 60, "jti": "j", **claims}
        return jwt.encode(payload, self.key, algorithm="RS256", headers={"typ": typ})

    # 서명·클레임이 맞아도 RFC 9068 access token(typ at+jwt)이 아니면 401.
    def test_non_access_token_is_rejected(self):
        import platform_api
        from common import load_ref
        self.assertEqual(platform_api.verify_token(self.jwks, "http://idp", "Bearer " + self.token())["sub"], "user-demo")
        with self.assertRaises(load_ref().Fault) as caught:
            platform_api.verify_token(self.jwks, "http://idp", "Bearer " + self.token(typ="JWT"))
        self.assertEqual(caught.exception.status, 401)

    # IdP의 JWKS를 받을 수 없으면 토큰이 맞는지 알 수 없으므로 401이 아니라 503.
    def test_unreachable_jwks_is_503(self):
        import platform_api
        from common import load_ref
        with self.assertRaises(load_ref().Fault) as caught:
            platform_api.verify_token(jwt.PyJWKClient("http://127.0.0.1:9/.well-known/jwks.json", timeout=1), "http://idp",
                                      "Bearer " + self.token())
        self.assertEqual((caught.exception.status, caught.exception.code), (503, "UPSTREAM_UNAVAILABLE"))


if __name__ == "__main__":
    unittest.main()
