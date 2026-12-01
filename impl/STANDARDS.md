# impl이 따르는 표준

원칙: **계약은 표준, 엔진은 교체 가능.** 서비스끼리 주고받는 형식(헤더, 토큰, span 이름, 상태 값, 오류 본문)은 아래 표준을 그대로 따른다. 엔진은 직접 만든 작은 구현이어도 된다. 형식이 같으면 나중에 오픈소스 구현체로 갈아 끼울 때 호출하는 쪽 코드가 거의 바뀌지 않는다.

버전이 적힌 표준은 그 버전에 고정한다. 버전을 올릴 때는 이 파일과 해당 시나리오를 같은 PR에서 바꾼다. 근거 조사는 프로젝트 파일 `research/implementation-oss-reference-map.html`, 섹션별 체크리스트는 `research/skeleton-standards-checklist.md`다.

| 표준 | 고정 버전 | 적용하는 곳 | 상태 |
|---|---|---|---|
| 계약 0.2.0 (ADR-038) | 0.2.0 | Agent Gateway 모델·도구 경로: 오류 코드, `Retry-After`, `Request-Timeout-Ms`, 202 | 적용됨 (S0~S6b) |
| RFC 9457 Problem Details | RFC | 모든 오류 본문(`application/problem+json`) | 적용됨 |
| W3C Trace Context | Level 1 | `traceparent` 전파 | 적용됨 |
| IETF Idempotency-Key 헤더 (httpapi 초안) | 초안 | Platform APIs·도구 경로의 `Idempotency-Key` | 적용됨 |
| A2A 1.0 Agent Card | 1.0 | K1 Registry 항목 형식(공식 `a2a-sdk` 1.3.1의 `AgentCard` 타입으로 검사), 버전은 SemVer, K9 튜닝 후보가 등록 게이트를 통과하면 새 버전(새 줄)으로 등록 | 적용됨 (K1, K9) |
| A2A 1.0 Task | 1.0 | K4 Runtime의 실행 기록: `TaskState`(지금 쓰는 값 SUBMITTED, WORKING, COMPLETED, FAILED), 출력은 artifact, 공식 `a2a-sdk` 1.3.1의 `Task` 타입으로 검사 | 적용됨 (K4) |
| OAuth 2.0 / OIDC, JWT (RFC 7519), RFC 9068 JWT access token | RFC | K3 사람·workload 토큰(`PyJWT` 2.15.1, RS256, JWKS 검증), 토큰 엔드포인트 오류는 RFC 6749 | 적용됨 (K3) |
| RFC 8693 토큰 교환, RFC 8707 resource indicator | RFC | K3 IdP stub의 토큰 교환: `act` 클레임으로 위임, `aud`는 도구 하나로 한정, 60초. K5에서 Runtime이 MCP 도구마다 교환하고 MCP 서버가 검증 | 적용됨 (K3, K5) |
| RFC 9728 OAuth Protected Resource Metadata | RFC | K5 MCP 서버의 `/.well-known/oauth-protected-resource/mcp`, 401의 `WWW-Authenticate: resource_metadata` | 적용됨 (K5) |
| SPIFFE ID | 형식만 | K3 Agent workload ID `spiffe://agent-platform.local/agent/<name>` (SPIRE는 띄우지 않음) | 적용됨 (K3) |
| IETF draft-ietf-wimse-aims | 초안 | K3 설계 기준: 사람·workload·위임 신원 분리, 정적 API 키 금지 | 설계 기준 (K3) |
| MCP 2026-07-28 | 2026-07-28 | K5 청구서 조회 MCP 서버: 공식 Python SDK `mcp` 2.3.0, Streamable HTTP, 무상태, `Mcp-Method`·`Mcp-Name` 헤더(본문과 다르면 400), token passthrough 금지(대상이 이 서버인 위임 토큰만) | 적용됨 (K5) |
| OPA 정책 결정 API 형식 | 형식만 | K6 공통 검사 서비스: `POST /v1/data/guardrails/decision`, `{"input"}` → `{"result": {allow, reasons}}` (OPA Data API 모양, 엔진은 내장 규칙) | 적용됨 (K6) |
| OWASP Agentic Top 10 (OWASP Top 10 for Agentic Applications 2026) | 2026 | 시나리오의 위험 번호 태그, K6 검사 규칙의 `owasp` | 적용됨 (K0, K6) |
| OWASP Top 10 for LLM Applications | 2025 | K6 Runtime 지점 `confidential-marker`의 `owasp`(LLM02:2025 Sensitive Information Disclosure). Agentic Top 10에 맞는 항목이 없는 규칙에만 쓴다 | 적용됨 (K6) |
| OWASP MCP Top 10 | 현재판 | 도구 쪽 검사 항목 | 아직 (K6 도구 지점 규칙은 Agentic 번호 ASI01로 태그) |
| OpenTelemetry GenAI 시맨틱 규약 | 시맨틱 규약 1.44.0 (`opentelemetry-semantic-conventions` 0.66b2) | K7 span 이름(`invoke_agent {Agent}`, `execute_tool {도구}`, `chat {모델}`)과 `gen_ai.operation.name`·`gen_ai.provider.name`·`gen_ai.agent.name`·`gen_ai.tool.name`·`gen_ai.usage.*` | 적용됨 (K7) |
| OTLP/HTTP, OpenTelemetry SDK | OTLP 1.x protobuf, SDK 1.45.2 | K7 서비스 → 로컬 수집기 `POST /v1/traces`, `traceparent` 헤더로 구간마다 부모 span 전달 | 적용됨 (K7) |
| evaluation.schema.json | 이 저장소 계약 | K8 평가 결과 형식 (표준 없음, 업계 권장: 결과 채점, code grader 우선, k회 시행 pass^k) | 적용됨 (K8, `impl/evaluation/`) |

Platform APIs(K2)와 Agent Tuning(K9)은 공통 표준이 없다. K2는 오류(RFC 9457)·trace(W3C)·멱등성 키 형식만 표준을 따르고, 관리형 서비스들의 공통 리소스 모델(agent, version, session, invocation)을 따라 자체 설계하고, K9는 새 버전을 A2A Agent Card 버전으로 등록한다.

## 시나리오의 OWASP 위험 번호

`impl/scenarios/scenarios.json`의 `owasp` 필드는 그 시나리오가 막는 가장 가까운 위험이다. 거부·장애를 확인하는 시나리오에는 반드시 붙인다.

| 번호 | 위험 | 이 저장소에서 붙이는 시나리오 |
|---|---|---|
| ASI01 | Agent Goal Hijack | K6 Guardrails `injected-instruction`(도구 결과·RAG 문서에 심긴 지시) |
| ASI02 | Tool Misuse and Exploitation | 미승인 도구, 승인 없는·만료된·다른 요청의 승인, 같은 키 다른 인자 |
| ASI03 | Identity and Privilege Abuse | 토큰 없음·변조·만료·대상 다름·다른 tenant(K3), 서명 없음·변조, scope 없음, tenant 불일치, 분류 낮춤, 기밀 데이터의 외부 모델 금지, 요청 무결성(헤더와 본문의 trace·멱등성 키 다름), K6 Guardrails `secret-in-prompt`·`classification-above-policy` |
| ASI04 | Agentic Supply Chain Vulnerabilities | Registry: 같은 버전 덮어쓰기, 필수 필드 없는 카드, A2A에 없는 필드, SemVer 아닌 버전 |
| ASI08 | Cascading Failures | 시간 초과, upstream 오류·끊김, circuit breaker, 호출 한도 |
| ASI10 | Rogue Agents | Platform APIs: Registry에 등록되지 않은 Agent 호출 |
