# tools/ — Agent Tools

Gateway 뒤에 있는 실제 도구 서버들.

## 파일

- `invoice_mcp.py`: 청구서 조회 MCP 서버(공식 `mcp` SDK, Streamable HTTP). 위임 토큰의 대상이 이 서버일 때만 받는다.

## 의존 허용

`telemetry`

규칙은 [`impl/layers.json`](../layers.json)에 있고 `test_layers.py`가 코드와 이 절을 함께 검사한다. 바꿀 때는 셋을 같은 PR에서 바꾼다.

## 테스트

`python -m unittest discover -s impl/tests -p test_tools_mcp.py` 처럼 해당 파일만 돌리고, 끝에 `make test-impl`로 전체를 한 번 돌린다. 관련 테스트: `test_tools_mcp.py`

## 고칠 때 주의

- 도구 서버는 다른 층을 모른다. 토큰 검증은 IdP의 JWKS로만 한다(token passthrough 금지).
