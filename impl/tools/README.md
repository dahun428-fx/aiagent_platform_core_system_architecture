# tools/ — Agent Tools

Gateway 뒤에 있는 실제 도구 서버들.

## 파일

- `invoice_mcp.py`: 청구서 조회 MCP 서버(공식 `mcp` SDK, Streamable HTTP). 위임 토큰의 대상이 이 서버일 때만 받는다.
- `kb_search.py`: 검색 서비스(`kb-search` 도구의 upstream). `PUT /v1/collections/<knowledgeId>`(자료 넣기), `POST /v1/retrievals`(계약 retrieval-request → retrieval). 둘 다 내부 서명 필요. tenant·분류·허용 주체로 거르고, 키워드 겹침으로 점수를 매긴다. `chunk()`는 Markdown을 제목마다 조각낸다.

## 의존 허용

`common`, `telemetry`

규칙은 [`impl/layers.json`](../layers.json)에 있고 `test_layers.py`가 코드와 이 절을 함께 검사한다. 바꿀 때는 셋을 같은 PR에서 바꾼다.

## 테스트

`python -m unittest discover -s impl/tests -p test_tools_mcp.py` 처럼 해당 파일만 돌리고, 끝에 `make test-impl`로 전체를 한 번 돌린다. 관련 테스트: `test_tools_mcp.py`, `test_kb_search.py`

## 고칠 때 주의

- 도구 서버는 다른 층을 모른다. 토큰 검증은 IdP의 JWKS로만 한다(token passthrough 금지).
- 검색 서비스는 받은 knowledgeId만 찾는다. 어느 Agent의 자료인지 정하는 것은 도구 경로다(Agent가 고르지 못하게).
