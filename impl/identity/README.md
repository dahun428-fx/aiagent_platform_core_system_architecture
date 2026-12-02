# identity/ — Agent Identity

사람·Agent workload·위임 토큰을 나눠 발급하는 IdP stub과 그 클라이언트.

## 파일

- `idp.py`: `POST /token`(password, client_credentials, RFC 8693 token-exchange), JWKS.
- `client.py`: 토큰 요청 도우미.

## 의존 허용

`common`

규칙은 [`impl/layers.json`](../layers.json)에 있고 `test_layers.py`가 코드와 이 절을 함께 검사한다. 바꿀 때는 셋을 같은 PR에서 바꾼다.

## 테스트

`python -m unittest discover -s impl/tests -p test_identity.py` 처럼 해당 파일만 돌리고, 끝에 `make test-impl`로 전체를 한 번 돌린다. 관련 테스트: `test_identity.py`

## 고칠 때 주의

- 정적 API 키를 만들지 않는다. 위임 토큰은 도구 하나(`aud`)에 60초.
