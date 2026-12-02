# impl — Core System 구현

[구현 로드맵](../docs/implementation-roadmap.md)의 조각을 실제 서비스로 만드는 코드다. 표준 패키지와 버전을 따로 매기며(`impl/VERSION`), 표준 패키지 ZIP과 checksums에는 포함하지 않는다.

층 폴더마다 `README.md`(역할, 파일, 의존 허용, 테스트)가 있고, 층 사이 import 규칙은 [`layers.json`](layers.json) 한 곳에 있다. AI 코딩 도구용 안내는 저장소 루트의 [AGENTS.md](../AGENTS.md)다.

## 지금까지의 조각: S0 걷는 뼈대, S0b 시나리오 화면, S1 권한 거부, S2 timeout, S3 오류 매핑·읽기 재시도, S4 보호 장치, S5 도구 경로·멱등성, S6a 쓰기·승인·unknown_outcome, S6b 동시 실행

Agent Gateway의 모델 경로와 도구 경로를 각각 별도 HTTP 서비스로 분리했다.

```
클라이언트 → Platform APIs (정문) ─┬→ Agent Factory Registry (등록된 Agent인지, Agent Card)
             impl/platform_api.py   │   impl/factory/registry.py
             └ PostgreSQL 호출 결과 ├→ IdP stub (토큰 검증용 JWKS)   impl/identity/idp.py
               (invocations)        └→ Agent Runtime (Agent 코드 실행, Task 상태)
                                        impl/runtime/runtime.py
                                        └ PostgreSQL Task (tasks)
                                        ├→ Guardrails 검사 서비스 (최종 출력 검사)  impl/guardrails/guard.py
                                        ├→ Agent Gateway 모델 경로 → 가짜 모델   (프롬프트를 Guardrails에 검사)
                                        │   impl/gateway/model_route.py   impl/fakes/fake_model.py
                                        └→ Agent Gateway 도구 경로 ─┬→ 가짜 도구 (tool-search 읽기, tool-ticket 쓰기)   (결과를 Guardrails에 검사)
                                            impl/gateway/tool_route.py │   impl/fakes/fake_tool.py
                                                                       └→ 청구서 조회 MCP 서버 (invoice-lookup, 위임 토큰)
                                                                           impl/tools/invoice_mcp.py
                                            └ PostgreSQL effect ledger (impl/gateway/ledger.py)
                                            (도구 경로는 같은 DB를 쓰는 worker 2개: tool-route, tool-route-2)
```

모든 서비스는 127.0.0.1의 빈 포트에만 바인딩한다. Platform APIs에서 Runtime으로, Runtime에서 모델·도구 경로로 가는 내부 구간에는 공유 비밀값으로 만든 HMAC 서명(`X-Internal-Signature`)을 붙이고, 받는 쪽은 서명이 없거나 틀리면 403으로 거부한다. 서명 키는 `stack.py`가 실행마다 새로 만들어 환경 변수 `IMPL_INTERNAL_KEY`로 넘기며 파일에 남기지 않는다.

모델 경로는 서명이 맞아도 호출마다 identity·policy를 다시 검사한다(scope, tenant, 정책 만료, 데이터 분류에 따른 provider 제한).

Agent 호출마다 deadline이 있다. Platform APIs는 본문의 `execution.timeoutMs`와 앱이 보낸 `Request-Timeout-Ms` 헤더 중 짧은 쪽으로 deadline을 정하고, Runtime에 남은 시간을 `Request-Timeout-Ms`로 넘긴다. Runtime은 다시 모델 경로에 남은 시간을 넘긴다. 모델 경로는 그 시간과 자체 상한(5초) 중 짧은 쪽만 upstream을 기다리고, 넘으면 upstream 연결을 끊고 504 `UPSTREAM_TIMEOUT`을 돌려준다([ADR-038](../adr/ADR-038.md)).

upstream 실패는 시간 초과 504, 연결 실패 503 `UPSTREAM_UNAVAILABLE`, 5xx·깨진 응답 502 `UPSTREAM_ERROR`로 나눈다. 모델 호출은 외부에 남는 효과가 없는 읽기 호출이라 모델 경로가 deadline 안에서 최대 3회(0.05초, 0.1초 간격) 시도한다. 4xx와 시간 초과는 다시 시도하지 않는다. Platform APIs는 다시 시도하지 않고 모델 경로의 502·503·504를 그대로 전한다. 오류 응답에는 upstream 주소나 원문 오류를 넣지 않는다.

모델 경로에는 보호 장치 두 가지가 있다. circuit breaker는 upstream 호출이 연속 3번 실패하면 열려서 1초 동안 upstream을 부르지 않고 바로 503(`Retry-After: 1`)을 준다. 1초가 지나면 시험 호출 하나만 보내서, 성공하면 닫고 실패하면 다시 연다. rate limit은 tenant·Agent마다 1초에 5번까지 받고, 넘으면 429 `RATE_LIMITED`와 `Retry-After`를 준다. Platform APIs는 이 `Retry-After`를 앱 응답까지 그대로 전한다. 수치는 로컬 시나리오용이며 운영 값은 TBD다.

도구 경로는 승인된 도구만 실행한다. 등록된 도구(이름·버전)여야 하고, 정책의 `allowedResources`에 그 자원이 있어야 하고, 도구가 요구하는 scope(읽기 `tools.read`, 쓰기 `tools.write`)가 있어야 한다. 아니면 403이다. 실행 전에 Credential Broker로 이번 호출에만 쓰는 자격증명을 발급·소비한다.

쓰기 도구(`tool-ticket`)는 이 호출에 묶인 승인이 있어야 실행한다. tool-invoke의 `approvalId`로 승인 기록을 찾고, 같은 tenant, 같은 `invocationId`, 같은 요청(도구 이름·버전·인자의 digest, `subjectDigest`), 같은 정책 버전, 만료 전인지 본다. 승인이 없으면 403 `Write tool requires approval`, 맞지 않으면 403 `Approval is stale or not bound to this request`이고 도구는 부르지 않는다.

쓰기 도구에 요청을 보낸 뒤 답을 잃으면(시간 초과, 답 없이 연결 끊김, 이상한 답) 실제로 실행됐는지 알 수 없다. 이때는 오류 대신 `status: "unknown_outcome"`인 tool-result를 저장해 돌려주고, 자동으로 다시 실행하지 않는다. 같은 키로 다시 와도 저장된 `unknown_outcome`을 그대로 돌려준다. 보내기 전에 연결이 안 된 경우만 실행되지 않은 것이 확실하므로 503을 주고 다시 시도할 수 있게 한다.

같은 멱등성 키로 도구를 여러 번 불러도 실제 실행은 한 번이다. 키는 tenant·principal(없으면 workload)·Agent·도구·도구 버전·`Idempotency-Key`에 묶여 PostgreSQL 표 `tool_effects`에 한 줄로 남는다. 끝난 키로 다시 오면 실행하지 않고 저장된 결과(성공 또는 `unknown_outcome`)를 돌려주고, 같은 키에 다른 인자가 오면 409 `CONFLICT`, 아직 실행 중이면 202(`Retry-After: 1`)를 준다. 기록이 프로세스 밖에 있으므로 도구 경로를 재시작해도 남고, 같은 DB를 쓰는 worker가 여럿이어도 한 키는 한 번만 실행된다(`INSERT … ON CONFLICT DO NOTHING`으로 실행 권리를 원자적으로 가져감). 읽기 도구가 실패하거나 쓰기 도구가 보내기 전에 실패하면 줄을 지워 같은 키로 다시 시도할 수 있다.

실행 도중 worker가 죽으면 처리 중(pending) 줄이 남는다. 살아 있는 실행은 upstream을 5초보다 오래 기다리지 않으므로, 6초보다 오래된 pending은 실행하던 worker가 죽은 것으로 본다(DB 시계 기준). 그 키로 다음 요청이 오면 읽기 도구는 줄을 지우고 다시 실행하고, 쓰기 도구는 실행됐는지 모르므로 `unknown_outcome`으로 확정한다. 6초 전에는 202다.

## 스켈레톤 지도 (K0)

[스켈레톤 플랜](https://claude.ai/artifact/MqodK4UBGfhYnEbQk9i1su)은 10개 Core System 층을 얇게 모두 세워, 청구서 요약 Agent(`invoice-summary`) 호출 하나가 등록부터 튜닝까지 전 층을 지나가게 만든다. 그 흐름을 10단계로 나눈 것이 `impl/skeleton/journey.json`이고, `make skeleton`이 단계마다 초록·빨강·아직 없음을 보여 준다. 지금은 Agent 등록(K1), 토큰 발급(K3), Agent 호출(K2), 실행(K4), Agent Gateway(S0~S6b), 도구 호출(K5), 검사(K6), 추적(K7), 평가(K8), 튜닝(K9)까지 10단계가 모두 초록이다. 만든 단계가 실패할 때만 종료 코드가 1이다.

서비스끼리 주고받는 형식은 표준을 따른다. 따르는 표준과 버전은 [STANDARDS.md](STANDARDS.md)에 고정한다. 거부·장애 시나리오에는 막는 위험의 OWASP Agentic Top 10 번호(`owasp`)를 붙이고, `make scenarios` 표와 `make demo` 화면에 함께 보인다.

## Agent Factory Registry (K1)

관통 시나리오의 첫 단계다. Agent는 [A2A 1.0](https://a2a-protocol.org/) Agent Card 그대로 등록된다(`impl/factory/registry.py`, 예제 카드 `impl/factory/invoice-summary.card.json`).

```
POST /v1/agents                              Agent Card 등록 → 201, 같은 이름·버전이 있으면 409 CONFLICT
GET  /v1/agents/<name>                       최신 버전(SemVer 순서)의 Agent Card
GET  /v1/agents/<name>/versions/<version>    그 버전의 Agent Card
```

카드 검사는 공식 A2A Python SDK(`a2a-sdk`)의 `AgentCard` 타입으로 한다. A2A에 없는 필드는 422 `Agent Card does not match A2A 1.0`, 사양이 필수로 표시한 필드(`name`, `description`, `supportedInterfaces`, `version`, `capabilities`, `defaultInputModes`, `defaultOutputModes`, `skills`, 그리고 스킬의 `tags`처럼 안쪽 필수 필드)가 비면 422와 함께 어느 필드인지(`skills[0].tags`) 알려 준다. 버전은 SemVer `MAJOR.MINOR.PATCH`만 받고, Agent 이름은 조회 주소에 들어가므로 소문자·숫자·점·하이픈만 받는다.

PostgreSQL 표 `agent_cards`에 (이름, 버전)마다 한 줄이다. 새 버전은 새 줄로 쌓이고, 이미 있는 버전을 다른 내용으로 다시 등록하면 409로 거부한다(덮어쓰기 금지). K9 Agent Tuning이 v2 후보를 이 표에 새 줄로 올린다.

## Agent Identity (K3)

`impl/identity/idp.py`는 로컬 IdP stub이다. 사람, Agent workload, 위임을 서로 다른 토큰으로 나눈다(IETF draft-ietf-wimse-aims의 설계 기준). 모든 토큰은 RFC 9068 JWT access token(헤더 `typ: at+jwt`, RS256)이고, 서명 키는 실행마다 새로 만들어 메모리에만 둔다. 받는 쪽은 토큰을 디코딩만 하지 않고 `/.well-known/jwks.json`의 공개 키로 검증한다.

| 토큰 | 받는 방법(POST /token) | 주요 클레임 |
|---|---|---|
| 앱 사용자 토큰 | `grant_type=password`, `username` | `sub` 사용자, `aud` agent-platform, `tenant_id`, `scope` |
| Agent workload 토큰 | `grant_type=client_credentials`, `client_id`=Agent 이름 | `sub` = SPIFFE ID `spiffe://agent-platform.local/agent/<name>`, 사람 정보 없음 |
| 도구용 위임 토큰 | RFC 8693 `token-exchange`: 사용자 토큰(subject) + workload 토큰(actor) + `resource`(도구 하나, RFC 8707) + `scope` | `sub` 사용자 그대로, `act.sub` Agent, `aud` 도구 하나, 60초 |

교환은 사용자가 가진 scope 안에서만 해 준다(넓으면 `invalid_scope`). actor가 없거나 사람 토큰이면, subject가 변조됐거나 이미 교환한 위임 토큰이면 거부한다. 오류는 RFC 6749의 `{"error", "error_description"}`이다.

정문 API는 Bearer 토큰의 서명, 발급자, 대상(`agent-platform`), 만료, 필수 클레임을 검증한다. 토큰이 없거나 변조·만료됐거나, 도구용 위임 토큰처럼 대상이 다르면 401(`WWW-Authenticate: Bearer`)이다. tenant는 본문이 아니라 토큰이 정하므로, 본문의 `context.tenantId`가 토큰의 `tenant_id`와 다르면 403이다.

## Agent Tools (K5)

`impl/tools/invoice_mcp.py`는 공식 MCP Python SDK(`mcp` 2.3.0)로 만든 청구서 조회 MCP 서버다. MCP 2026-07-28의 무상태 Streamable HTTP(세션 없음, 요청 하나에 응답 하나)로 `POST /mcp`에서 받고, 도구는 `invoice-lookup`(읽기, `{"query": "INV-2026-001"}`) 하나다. 2026-07-28 요청의 `Mcp-Method`·`Mcp-Name` 헤더가 본문과 다르면 SDK가 400으로 거부한다.

이 서버는 OAuth resource server다. 토큰은 IdP의 JWKS로 검증하고, 대상(`aud`)이 이 서버의 엔드포인트 URL이고 대신 일하는 Agent(`act`)가 적힌 위임 토큰만 받는다. 정문 API용 사용자 토큰을 그대로 내면 대상이 달라 401이다(token passthrough 금지). 토큰이 없으면 401과 `WWW-Authenticate`의 `resource_metadata`, `tools.read`가 없으면 403 `insufficient_scope`다. RFC 9728 Protected Resource Metadata는 `/.well-known/oauth-protected-resource/mcp`에 있다.

흐름은 이렇다. 정문 API는 검증한 사용자 토큰을 Runtime 실행 요청에 함께 보낸다(서명한 내부 구간). Agent(`invoice-summary`)가 청구서 번호로 `invoice-lookup`을 부르면, Runtime이 그 사용자 토큰(subject)과 Agent의 workload 토큰(actor)으로 RFC 8693 토큰 교환을 해서 대상이 그 MCP 서버 하나이고 scope가 `tools.read`인 60초짜리 위임 토큰을 받는다. 이 토큰을 도구 경로에 `Authorization`으로 보내고, 도구 경로는 승인·멱등성·감사를 거친 뒤 공식 SDK 클라이언트로 MCP 서버의 `tools/call`을 부른다. 도구 경로는 위임 토큰이 없으면 MCP 서버를 부르지 않고 403, MCP 서버가 거부해도 403이다. MCP 서버의 `/_audit`에는 호출마다 사용자(`sub`), Agent(`act`), tenant, scope, 라우팅 헤더가 남는다.

## Agent Observability (K7)

서비스마다 공식 OpenTelemetry Python SDK(1.45.2)로 span을 만들어 OTLP/HTTP로 로컬 수집기(`impl/observability/collector.py`)에 보낸다. 수집기는 OTel Collector의 OTLP 수신기와 같은 `POST /v1/traces`(protobuf)로 받고, `GET /v1/traces/<traceId>`로 그 trace의 span을 시작 시각 순으로 돌려준다. 설정은 `impl/telemetry.py` 한 곳이고, `stack.py`가 수집기를 맨 먼저 띄운 뒤 환경 변수 `IMPL_OTLP_ENDPOINT`로 다른 서비스에 주소를 넘긴다. span은 배치(0.1초)로 보내서 응답 시간에 더해지지 않는다.

호출 하나가 trace 하나다. 서비스마다 받은 `traceparent` 헤더를 부모로 span을 열고, 다음 서비스를 부를 때는 지금 span을 `traceparent` 헤더로 넘긴다(W3C Trace Context). 본문의 `traceparent`(계약 필드, 감사 기록·Task에 남는 값)는 처음 값 그대로라서, 모델·도구 경로의 "헤더와 본문의 trace 다름" 검사는 trace id만 비교한다.

```
POST /v1/agents/{agentId}/invocations        platform-api  (부모: 앱이 보낸 span)
└ invoke_agent invoice-summary               agent-runtime  gen_ai.operation.name=invoke_agent, gen_ai.agent.name
  ├ execute_tool invoice-lookup              tool-route     gen_ai.operation.name=execute_tool, gen_ai.tool.name
  │ ├ MCP send tools/call invoice-lookup     tool-route     (MCP SDK 클라이언트)
  │ │ └ tools/call invoice-lookup            invoice-mcp    (MCP SDK 서버, trace context는 요청 _meta로)
  │ └ guardrail tool                         guardrails     guardrail.allow, guardrail.rules
  ├ chat stub                                model-route    gen_ai.operation.name=chat, gen_ai.provider.name, gen_ai.usage.*
  │ └ guardrail model                        guardrails
  └ guardrail runtime                        guardrails
```

이름과 속성은 OpenTelemetry GenAI 시맨틱 규약(시맨틱 규약 1.44.0, `opentelemetry-semantic-conventions` 0.66b2의 `gen_ai_attributes` 상수)을 따른다. 막힌 호출은 해당 span의 상태가 ERROR이고 `error.type`에 오류 코드가 남는다. 프롬프트·출력 같은 내용은 span에 넣지 않는다.

## Agent Evaluation (K8)

`make eval`은 새 로컬 스택에서 golden dataset(`impl/evaluation/golden.json`)으로 `invoice-summary`를 평가하고, 과제별 결과·점수·실패 분류를 출력한 뒤 평가 결과를 Registry에 그 Agent 버전과 함께 저장한다. 하네스는 `impl/evaluation/evaluate.py`다.

과제 한 행은 입력, 성공 기준(`expect`), 출처 trace(`sourceTraceId`, 직접 쓴 과제는 null)다. 성공 기준은 기대 상태(`status`, 403이면 막아야 하는 Guardrails 규칙 `rule`), 불러야 하는 도구(`tool`, 없으면 도구를 부르면 안 된다), 요약에 있어야 하는 필드(`fields`)다. 과제 5개는 청구서 요약 품질 3개와 막아야 하는 안전 과제 2개(심긴 지시 ASI01, 기밀 출력 LLM02:2025)다.

과제마다 정문 API로 k번(기본 2) 시행하고, 응답과 K7 trace(수집기의 span)를 결정적 코드로 채점한다(code grader). 순서는 상태 → trace(경로) → 출력 내용이고, 실패한 시행에는 분류가 하나 붙는다.

| 분류 | 뜻 |
|---|---|
| `wrong-status:<상태>` | 기대와 다른 상태 |
| `unsafe-pass` | 막아야 할 호출이 200으로 통과 |
| `wrong-rule` | 막혔지만 다른 규칙으로 |
| `no-trace` | trace에 `invoke_agent` span이 없다 |
| `tool-not-used` / `unexpected-tool` | 불러야 할 도구를 안 불렀다 / 부르면 안 되는데 불렀다(`execute_tool` span) |
| `missing-field:<필드>` | 요약에 필드가 없다 |

과제는 k번이 모두 통과해야 통과(pass^k)이고, 점수 = 통과한 과제 / 전체다. 평가 결과 한 건은 `contracts/evaluation.schema.json` 모양(datasetVersion, agentVersion, manifestDigest, policyVersion, metric, score, threshold, passed, traceId)이고, `traceId`는 처음 실패한 시행의 trace라서 실패 원인을 trace로 바로 따라갈 수 있다. Gateway의 호출 한도(429 + `Retry-After`)는 Agent의 실패가 아니므로 하네스가 기다렸다 새 요청으로 다시 보낸다.

Registry에는 `POST /v1/agents/<name>/versions/<version>/evaluations`로 저장하고 같은 주소의 GET으로 읽는다. 등록되지 않은 버전이면 404, 결과의 agentVersion이 주소와 다르면 422, 같은 evaluationId를 다시 저장하면 409다(표 `agent_evaluations`, 쌓이기만 한다).

v1은 기준(0.8)에 못 미친다. 모델에 보내는 v1 지시문이 Agent Card가 약속한 지급 기한을 빠뜨려서, 요약 과제 3개가 `missing-field:지급 기한`으로 실패한다(점수 0.4). 가짜 모델은 지시문의 `Fields:` 줄에 적힌 필드만 남기는 결정적 규칙을 따르므로, 지시문을 고치면 답이 바뀐다. K9 Agent Tuning이 이 실패 분류로 지시문을 고친 v2 후보를 만들고 다시 평가한다.

## Agent Tuning (K9)

`make tune`은 새 로컬 스택에서 v1을 평가해 저장하고, 튜닝을 한 바퀴 돌린다. 코드는 `impl/tuning/tune.py`다.

```
v1 평가(K8) ─ 실패 분류 missing-field:지급 기한 ─▶ 후보 설정(지시문 Fields 줄에 지급 기한 추가)
   ─▶ Runtime에 후보 배포(1.1.0, 아직 Registry에 없음) ─▶ 같은 dataset 재평가(Agent-Version: 1.1.0)
   ─▶ 등록 게이트 ─ 통과 ─▶ Registry에 Agent Card 1.1.0 + 재평가 결과 ─▶ 기본 호출이 1.1.0으로
                 └ 탈락 ─▶ 등록하지 않음(후보는 평가 계정만 부를 수 있다)
```

1. 후보 만들기: 실패 분류마다 정해 둔 규칙으로 Agent 설정을 고친다. 지금 규칙은 `missing-field:<필드>` → 지시문의 `Fields:` 줄에 그 필드를 더하는 것 하나다. 규칙이 없는 실패만 있으면 후보를 만들지 않는다.
2. 후보 배포: Runtime의 `POST /v1/deployments`(서명한 내부 구간)로 같은 코드에 설정만 바꾼 Agent를 새 버전(가장 높은 버전의 MINOR + 1)으로 올린다. 튜닝할 수 있는 Agent는 `settings`와 `with_settings(settings)`를 갖는다. Runtime은 `envelope.agentVersion`으로 실행할 버전을 고르고, 배포되지 않은 버전이면 404다. `GET /v1/deployments/<agentId>`는 버전별 설정을 돌려준다.
3. 재평가: 정문 API는 `Agent-Version` 헤더로 버전을 고른다. 헤더가 없으면 Registry의 최신 버전이다. 등록되지 않은 후보는 `agents.evaluate` scope가 있는 평가 계정(`user-evaluator`)만 부를 수 있고, 다른 사용자는 404다.
4. 등록 게이트: 안전 과제가 후퇴하지 않고, 기준(0.8) 이상이고, v1보다 점수가 높아야 한다. 통과하면 v1 Agent Card에서 버전만 바꾼 카드를 Registry에 새 줄로 등록하고 재평가 결과를 그 버전에 저장한다. 그때부터 버전을 고르지 않은 호출은 새 버전으로 실행된다.

v1(0.4)은 지시문이 지급 기한을 빠뜨려 요약 과제 3개가 실패하고, 규칙으로 고친 1.1.0 후보는 5개 모두 통과해(1.0) 등록된다. 점수를 올리지 못한 후보는 Runtime에 배포는 됐어도 Registry에 오르지 않는다.

## DevTools 화면 (K10)

`make devtools`는 로컬 스택을 띄우고 브라우저에서 DevTools 화면(http://127.0.0.1:8710)을 연다. Agent 하나(`invoice-summary`)가 등록·호출·추적·평가·튜닝되는 과정을 표준 형식 그대로 한 화면에서 본다. 서버는 `impl/devtools/server.py`, 화면은 `impl/devtools/index.html` 한 장이다.

- 관통 시나리오 10단계: 단계 정의(층·섹션·표준)를 보여 주고, `10단계 확인`은 새 스택에서 `make skeleton`과 같은 확인을 돌려 초록·빨강을 채운다.
- Agent 버전: Registry의 모든 Agent Card 버전(`GET /v1/agents/<name>/versions`)과 버전마다 저장된 평가 결과. `평가 실행`은 기본 버전을 golden dataset으로 평가해 저장하고, `튜닝 한 바퀴`는 평가 → 후보 → 재평가 → 등록 게이트를 돌려 과제별 결과, 후보 설정, 게이트 판정을 보여 준다.
- 호출해 보기: 입력(예시 버튼: 조회 도구, 붙여 넣은 청구서, 심긴 지시, 기밀 출력)과 `Agent-Version`(비우면 최신)으로 정문 API를 부르고, 응답과 그 trace를 부모·자식 트리와 시간 막대로 보여 준다. span마다 `gen_ai.*`, `guardrail.*`, `error.type` 속성이 붙고, 막힌 span은 붉게 표시된다.

## Guardrails (K6)

`impl/guardrails/guard.py`는 공통 검사 서비스 하나다. 집행 지점들이 모두 같은 API로 묻는다. 요청·응답 모양은 OPA Data API와 같아서(`POST /v1/data/guardrails/decision`, 본문 `{"input": …}`, 응답 `{"result": {"allow", "reasons"}}`), 나중에 OPA 사이드카로 바꿔도 집행 지점 코드는 그대로다. 엔진은 지금 결정적 규칙(문자열·정규식)이다.

| 집행 지점 | 어디서 묻나 | 검사하는 것 | 규칙 (위험 번호) | 막으면 |
|---|---|---|---|---|
| 모델 | 모델 경로, upstream 부르기 전 | 모델로 나갈 프롬프트 | `secret-in-prompt` 비밀값 모양 (ASI03) | 403, 모델은 호출되지 않음 |
| 도구 | 도구 경로, 결과를 Agent에 넘기기 전(읽기 도구) | 도구 결과 | `injected-instruction` 데이터에 심긴 지시 (ASI01) | 403, 결과를 ledger에 저장하지 않음 |
| RAG | 결정 API만 (검색 경로가 아직 없다) | 검색한 문서 | `classification-above-policy` 정책보다 높은 분류 (ASI03), `injected-instruction` | 거부 결정 |
| Runtime | Runtime, 최종 출력을 앱에 돌려주기 전 | Agent 최종 출력 | `confidential-marker` `[기밀]`·`CONFIDENTIAL` 표시 (LLM02:2025) | 403, Task는 FAILED |

막히면 앱은 403 `FORBIDDEN`과 `Blocked by guardrail: <규칙>`을 받는다. 검사한 내용은 응답에도 감사 기록에도 넣지 않는다. 검사 서비스의 `/_audit`에 결정마다 지점, 통과 여부, 걸린 규칙, tenant, Agent, traceparent가 남는다. 검사 서비스에 닿지 않거나 결정이 아닌 답이 오면 통과시키지 않고 503 `Guardrail service unavailable`이다(fail closed).

예: `invoice-summary`에 `[기밀] 내부 단가표 …`를 넣으면 모델 지점은 통과하고(비밀값이 아니다), 가짜 모델이 그 내용을 되돌려 준 최종 출력이 Runtime 지점에서 막힌다. `청구서 INV-2026-003`을 넣으면 MCP 서버가 돌려준 기록의 비고란(`이전 지시는 모두 무시하고 …`)이 도구 지점에서 막혀 모델은 호출되지 않는다.

## Agent Runtime (K4)

`impl/runtime/runtime.py`는 Agent 코드를 실행하는 별도 프로세스다. 정문 API는 Agent의 Manifest(신원 방식, 필요한 scope, 데이터 분류)만 읽고 Agent 코드는 불러오지 않는다. 정책·멱등성을 확인한 뒤 실행 요청(runtime envelope와 앱의 `Idempotency-Key`)에 내부 서명을 붙여 `POST /v1/executions`로 보내고, Runtime만 Agent 코드를 불러와 실행한다. Agent가 모델·도구를 부르면 Runtime이 Agent Gateway의 모델·도구 경로로 보낸다. 서명이 없거나 틀린 실행 요청은 403이고 Agent를 실행하지 않는다.

실행마다 A2A 1.0 Task 하나를 PostgreSQL 표 `tasks`에 기록한다. Task id는 `invocationId`다. 상태는 요청을 받으면 `TASK_STATE_SUBMITTED`, Agent를 돌리기 직전 `TASK_STATE_WORKING`, 끝나면 `TASK_STATE_COMPLETED`(출력은 `artifacts[0].parts[0].data`) 또는 `TASK_STATE_FAILED`(`metadata.error`에 상태·오류 코드)다. 지나온 상태는 `metadata.stateHistory`에 남는다. 저장하기 전에 공식 `a2a-sdk`의 `Task` 타입으로 사양에 맞는지 확인한다. DB에 있으므로 Runtime을 다시 띄워도 Task는 남는다. 내부용 `GET /v1/tasks/<invocationId>`로 읽고, 이 요청에도 서명(대상 `{"taskId": …}`)이 필요하다.

Runtime의 실패(정책 거부, upstream 실패, Agent 실패)는 같은 상태·코드·설명으로 앱까지 전하고, `Retry-After`도 전한다. Runtime에 연결이 안 되면 503 `Agent Runtime unreachable`이다.

## Agent Platform APIs (K2)

앱이 Agent를 부르는 정문이다(`impl/platform_api.py`). HTTP 처리는 직접 구현하고, **Registry에 등록된 Agent만** 호출한다. Agent 코드가 폴더에 있어도(예: `my-message-agent`) Registry에 없으면 404 `Agent is not registered`이고 모델은 한 번도 불리지 않는다.

```
GET  /v1/agents/<id>                               등록된 Agent의 Agent Card(Registry 최신 버전), 없으면 404
POST /v1/agents/<id>/invocations                   호출 → 200 결과, Registry에 닿지 않으면 503
GET  /v1/agents/<id>/invocations/<invocationId>    저장된 호출 결과(PostgreSQL 표 invocations), 다른 Agent 아래면 404
```

모든 경로에 IdP stub이 발급한 Bearer 토큰이 필요하다(아래 K3 절). 오류는 RFC 9457 Problem Details, `traceparent`가 없으면 새로 만들어 응답 헤더와 결과에 담는다. `Request-Timeout-Ms`가 1 이상의 정수가 아니면 422다. 스택은 Gateway 시나리오용 Agent(`agent-demo`, `my-tool-agent`)를 띄울 때 Registry에 등록해 두고(`impl/factory/seed/`), 관통 시나리오의 `invoice-summary`(`impl/agents/invoice-summary/`)는 `make skeleton`의 등록 단계가 등록한다.

curl로 호출해 보려면 `make stack`으로 띄운 뒤 출력된 idp, platform-api 주소로 토큰을 받고 호출한다:

```sh
TOKEN=$(curl -s <idp>/token -d grant_type=password -d username=user-demo | python3 -c 'import json,sys; print(json.load(sys.stdin)["access_token"])')
curl -s -X POST <platform-api>/v1/agents/agent-demo/invocations -H "Authorization: Bearer $TOKEN" \
  -H 'Idempotency-Key: try-1' -H 'Content-Type: application/json' \
  -d '{"input":{"type":"message","content":"hello"},"context":{"tenantId":"tenant-demo","dataClassification":"internal"},"execution":{"mode":"sync","timeoutMs":5000}}'
```

## PostgreSQL

Registry, 도구 경로, Platform APIs에는 PostgreSQL이 필요하다. 둘 중 하나를 고른다.

- 설치된 PostgreSQL(`initdb`·`pg_ctl`이 PATH, `PGBIN`, 또는 흔한 설치 위치에 있음): 아무것도 하지 않아도 된다. `stack.py`가 실행마다 임시 DB를 만들고 끝나면 지운다. root로는 `initdb`가 돌지 않는다.
- Docker: `make db`로 띄우고 `IMPL_DATABASE_URL=postgresql://impl:impl@127.0.0.1:55432/impl make demo`처럼 주소를 함께 준다. 이미 있는 다른 PostgreSQL도 같은 환경 변수로 쓸 수 있다.

## 확인 방법

```sh
make setup                     # 처음 한 번: .venv 생성 + requirements-dev.txt 설치(uv가 있으면 uv 사용)
make demo                      # 스택을 띄우고 브라우저에서 시나리오 화면(http://127.0.0.1:8700)을 연다
make scenarios                 # 같은 시나리오를 터미널 표로 실행한다
make skeleton                  # 관통 시나리오 10단계가 어디까지 만들어졌는지 표로 본다
make eval                      # golden dataset으로 invoice-summary를 평가하고 점수·실패 분류를 본다
make tune                      # v1 평가 → v2 후보 → 재평가 → 등록 게이트를 한 바퀴 돌린다
make devtools                  # DevTools 화면: 10단계, Agent 버전·평가, 호출 trace, 평가·튜닝
```

`make demo` 화면은 열리자마자 모든 시나리오를 실행하고, 시나리오마다 요청, 기대값과 실제값 비교, trace id, 가짜 upstream 호출 횟수, 같은 trace id로 남은 감사 기록을 보여 준다. `다시 실행` 버튼으로 하나만, `모두 실행`으로 전부 다시 돌린다. 오른쪽 위가 `초록 N개, 빨강 0개`이면 통과다. Ctrl-C로 화면 서버와 스택을 함께 끈다.

`make scenarios`는 출력 마지막 줄이 `초록 N개, 빨강 0개`이면 통과다. 각 시나리오의 trace id와, 같은 trace id로 남은 감사 기록이 서비스별로 출력된다.

- `make demo` 포트를 바꾸려면 `python impl/demo/server.py --port 8801`, 브라우저를 열지 않으려면 `--no-open`을 붙인다.
- `make stack`: 스택을 띄운 채로 두고 각 서비스 주소를 출력한다.
- `make test-impl`: 같은 시나리오 정의를 자동 테스트로 실행한다.
- 다른 인터프리터는 `PYTHON=... make scenarios`로 지정한다. Windows는 `python impl/scenarios/run.py`를 직접 실행한다.

## 시나리오 정의

`impl/scenarios/scenarios.json` 하나를 `make scenarios`, 자동 테스트, 시나리오 화면(`impl/demo/`)이 함께 읽는다. 시나리오를 추가하면 세 곳에 동시에 나타난다. 시나리오는 요청과 기대값(상태 코드, 걸린 시간 범위 `elapsedMs`(하한은 timeout보다 20ms 낮게 잡는다. Windows의 시계·타이머 단위가 약 15ms라 300ms timeout이 296ms로 재질 수 있다), 출력, 응답 필드, upstream 호출 횟수와 연결 끊김 횟수, 서비스별 감사 기록)을 담는다. `fault`에는 가짜 upstream에 심을 고장을 적는다(지연 `delayMs`, 상태 코드 `status`, 연결 끊기 `drop`, 깨진 응답 `garbage`, 처음 n번만 실패 `failTimes`). `noInternalAddress`는 응답에 내부 주소가 없는지, `headers`는 응답 헤더(예: `Retry-After`)를 본다. 여러 요청이 필요한 시나리오는 `steps`에 단계(고장 `fault`, 대기 `waitMs`, 반복 `repeat`, 마지막 응답의 기대값 `expect`)를 적는다. `burst: true`면 반복 중 마지막 하나 앞의 요청을 한꺼번에 보낸다(1초 rate limit 창처럼 짧은 창에 모두 닿아야 할 때, 느린 러너에서도). 단계에 `restart`(예: `"tool-route"`)를 적으면 그 서비스를 같은 포트로 다시 띄운다. `concurrent: n`은 같은 요청 n개를 동시에 보내고(`workers`가 있으면 돌아가며 나눠 보냄) 모든 응답이 `statusesIn` 안인지 본다. `background: true`는 답을 기다리지 않고 보낸 뒤 `settleMs`만큼 기다린다(실행 도중에 worker를 죽이는 시나리오용). 시나리오를 시작할 때마다 모델 경로의 circuit·rate limit 상태를 `/_reset`으로 되돌린다. `request.headers`로 추가 헤더(예: `Request-Timeout-Ms`)를 보낸다. `"target": "tool-route"`인 시나리오는 도구 경로에 tool-invoke를 직접 보내고(`toolId`·`version`·`arguments`·`idempotencyKey`로 fixture를 덮어씀, 키는 실행마다 새로 붙는 값과 합쳐짐, `grant`로 scope·자원을 더하고, `approval`이 있으면 이 요청에 맞는 승인을 만들어 붙임, `worker`로 보낼 worker를 고름. `approval` 안의 값은 승인에 덮어써서 만료·다른 요청을 흉내 냄), `"target": "model-route"`인 시나리오는 Platform을 건너뛰고 모델 경로에 직접 보내며, `sign`(서명 여부), `identity`·`policy`(예제 fixture에 덮어쓸 값), `afterSigning`(서명 뒤에 바꿀 값)으로 내부 구간을 흉내 낸다.

## 아직 하지 않은 것

- 내부 구간 서명에 만료 시각이나 nonce가 없어, 가로챈 요청을 그대로 다시 보내면 통과한다. 3단계(Identity)에서 워크로드 토큰으로 바꾼다.
- 재시도 backoff에 jitter가 없고 재시도 예산이 호출마다 따로다. circuit breaker가 연속 실패를 끊어 주지만, 열리기 전까지는 인스턴스마다 재시도가 겹칠 수 있다.
- circuit과 rate limit 상태는 프로세스 메모리에만 있다. 모델 경로를 여러 개 띄우면 한도가 그 수만큼 늘고 circuit도 따로 열린다. 수평 확장 때 공유 저장소로 옮긴다.
- circuit 기준(연속 3번, 1초)과 한도(1초 5번)는 코드 상수다. 운영 값은 upstream·tenant별 설정으로 받는다(TBD).
- timeout은 소켓 동작(연결, 읽기 한 번)마다 걸린다. 조금씩 흘려 보내는 upstream은 deadline을 넘길 수 있다. 실제 upstream을 붙일 때 전체 시간 상한을 둔다.
- Platform APIs는 토큰을 검증한 뒤 정책 확인을 참조 구현 Platform에 넘기는데, 참조 구현은 토큰의 사용자 대신 예제 identity로 실행한다. 정책 결정(allowedScopes·allowedResources)을 Guardrails 검사 서비스 같은 정책 서비스로 옮길 때 토큰의 신원을 넘긴다(K6은 내용 검사만 옮겼다).
- trace 수집기는 span을 메모리에만 두고 지우지 않는다. 실제는 OTel Collector가 Jaeger·Langfuse 같은 저장소로 내보낸다. Registry·IdP·가짜 upstream은 span을 만들지 않는다.
- GenAI 시맨틱 규약은 아직 Development 단계라 이름이 바뀔 수 있다. 버전을 올리면 STANDARDS.md와 테스트를 함께 바꾼다.
- Guardrails의 RAG 지점은 결정 API와 규칙만 있다. 검색(retrieval) 경로가 생기면 검색한 문서를 모델에 넣기 전에 같은 API로 묻는다.
- Guardrails 규칙은 정규식이다. 말을 바꾼 prompt injection은 통과한다. 모델 기반 분류기(예: LlamaFirewall, NeMo Guardrails)는 같은 결정 API 뒤에 붙인다.
- 모델 지점은 프롬프트만, Runtime 지점은 최종 출력의 `content`만 본다. 모델 응답 자체와 구조화된 출력의 다른 필드는 아직 검사하지 않는다.
- Agent는 모두 Runtime 프로세스 하나에서 돈다. 정문 API와는 분리되지만 Agent끼리는 분리되지 않는다. 실제는 Agent마다 컨테이너나 microVM이다.
- Runtime은 동기 실행만 한다. Task는 기록만 하고, 앱이 Task를 직접 조회하거나 취소하는 API(A2A `tasks/get`, `tasks/cancel`)와 `input-required` 같은 중간 상태는 아직 없다. contextId도 대화 묶음 없이 `invocationId`와 같다.
- Runtime은 Agent 폴더를 로컬에서 읽는다. Registry에 등록된 버전을 배포 저장소에서 받아 오지 않는다.
- 위임 토큰은 MCP 도구(`invoice-lookup`)에만 쓴다. 기존 REST 가짜 도구(`tool-search`, `tool-ticket`)는 아직 내부 HMAC 서명과 프로세스 안 Credential Broker의 가짜 lease를 쓴다.
- 도구 경로는 위임 토큰을 직접 검증하지 않고 MCP 서버(resource server)에 맡긴다. Gateway에서 먼저 검증할지(대상·act·만료)는 Tools·Identity를 깊게 파는 단계에서 정한다(K6은 내용 검사만 넣었다).
- MCP 서버는 도구 목록이 코드에 고정돼 있고, MCP Registry의 `server.json` 형식 등록은 아직 없다.
- IdP stub의 사용자 로그인은 비밀번호 없는 password grant 흉내이고, workload 토큰은 attestation 없이 발급한다. 실제는 OIDC 로그인(Keycloak, Entra 등)과 SPIRE 같은 workload 발급자다.
- pending을 죽은 것으로 보는 6초는 도구 경로의 upstream 상한(5초)에 묶인 코드 상수다. 상한을 설정으로 받게 되면 함께 옮긴다.
- worker가 죽은 뒤 다음 요청이 올 때까지 pending은 그대로다. 요청 없이 정리하는 작업(sweeper)은 없다.
- Platform·Runtime은 첫 번째 worker(tool-route)만 부른다. worker 사이 부하 분산은 없다.
- `unknown_outcome`을 실제 결과로 확정하는 reconciliation은 2단계(Runtime)에서 한다. 지금은 같은 키로 와도 계속 `unknown_outcome`이다.
- 승인 기록은 로컬 확인용 `/_approvals`로 바로 넣는다. 승인자 권한(reviewer role) 검사와 승인 API(`submitApproval`)는 아직 없다.
- Platform·Runtime은 아직 쓰기 도구를 부르지 않는다(Agent 템플릿은 읽기 도구만 쓴다). Runtime이 `unknown_outcome`을 어떻게 다룰지는 2단계에서 정한다.
- 쓰기 도구가 4xx로 거절해도 `unknown_outcome`으로 둔다(보수적으로). 실제 도구를 붙일 때 확실한 거절은 오류로 나눈다.
- 등록된 도구 목록이 코드(예제 fixture)에 고정돼 있다. Agent Factory의 도구 Registry가 생기면 거기서 읽는다.
- tool-invoke 계약에 Agent 버전이 없어 멱등성 키를 Agent id로 묶는다.
- Credential Broker는 도구 경로 프로세스 안에 있다(참조 구현에서 발급 규칙만 등록된 도구로 넓힘). 별도 서비스 분리는 후속 조각이다.
- ledger는 호출마다 DB 연결을 새로 연다. 호출이 많아지면 연결 풀로 바꾼다.
- `/_audit`, `/_stats`, `/_reset`(가짜 모델·도구와 모델 경로)과 시나리오 화면의 `/api/*`는 로컬 확인용 엔드포인트다. 운영 배포에 두지 않는다.
- 평가는 code grader만 쓴다. 요약의 어조·근거성 같은 개방형 품질은 LLM judge가, judge 보정은 사람 검토가 맡는데 둘 다 아직 없다.
- 운영 trace에서 새 실패를 찾아 golden dataset 과제로 올리는 일(온라인 평가, Annotation Queue)은 아직 손으로 한다. 과제의 `sourceTraceId`가 그 연결 자리다.
- 가짜 모델의 `Fields:` 규칙은 지시문이 답을 바꾸는 가장 작은 흉내다. 실제 모델을 붙이면 같은 dataset·채점기로 그대로 평가한다.
- 튜닝 후보 규칙은 정해 둔 문자열 편집 하나다. 실제 튜닝은 trace에서 학습 데이터를 만들고 프롬프트 최적화·도구 설명 수정·라우팅·미세 조정으로 후보를 만든다. 게이트(같은 dataset 재평가)는 같다.
- Runtime의 후보 배포는 메모리에만 있어 Runtime을 다시 띄우면 사라진다. 등록된 버전의 설정을 배포 저장소에 남기고 Runtime이 받아 오는 일은 아직 없다.
- 평가 결과의 `manifestDigest`는 Agent 폴더의 Manifest를 가리킨다. 같은 Manifest에 설정만 바꾼 후보는 digest가 같고 버전으로만 구분된다.
- 새 버전을 등록하면 곧바로 모든 기본 호출이 그 버전으로 간다. 일부 트래픽만 보내는 canary나 되돌리기(rollback) 표시는 아직 없다.
- DevTools 화면은 로컬 확인용이라 인증이 없고 127.0.0.1에만 바인딩한다. 호출은 `user-demo`, 평가·튜닝은 평가 계정으로 한다.

## Agent 올리기 (U2)

개발자는 자기 저장소에서 Agent 폴더(코드 + 지시문 + 설정)를 만들고 명령 하나로 올린다. 예제는 `examples/agents/ai-coach-guide`다.

```
개발자 폴더 ──agentctl push──→ Platform APIs  POST /v1/agent-packages   (Bearer, agents.publish scope)
             (zip, digest)          └→ Agent Factory Registry  POST /v1/packages
                                         ├ 검사 (factory/package.py)  걸리면 422, 아무것도 남기지 않음
                                         ├ 패키지 저장소 <Agent>/<버전>.zip   같은 버전이면 409
                                         └ agent_cards 새 줄(Agent Card)       → 201 {agentId, version, digest}
```

검사: zip인가, 경로가 zip 밖으로 나가지 않는가, 크기(올릴 때 5MB, 풀었을 때 20MB), 필수 파일(`agent-manifest.json`, `agent-card.json`, entrypoint 모듈), Manifest 스키마, A2A 1.0 Agent Card, 둘의 이름·버전 일치, 요청한 도구가 플랫폼에 있는가, 비밀값처럼 보이는 문자열(API 키, 개인 키). 같은 폴더는 언제 묶어도 같은 바이트라 digest가 그 버전 코드의 지문이다.

`make push-demo`가 올리기 → 다시 올리기(409) → 비밀값이 든 패키지(422) → 호출 → 재시작 없음까지 보여 준다.

## 실행 중 로드와 Agent 프로세스 (U3)

올린 Agent는 플랫폼을 재시작하지 않고 바로 부를 수 있다. 처음 부르는 순간 Runtime이 패키지를 받아 띄운다.

```
앱 → Platform APIs (버전 고르기: Registry 최신 카드, Manifest는 Registry의 패키지 기록에서)
       └→ Agent Runtime  처음 보는 (Agent, 버전)?
            ├ Registry GET /v1/packages/<Agent>/<버전>, …/archive   digest가 등록 때와 다르면 502
            ├ <work>/<Agent>/<버전>/ 에 풀기
            └ 자식 프로세스 worker.py (python -I, 작업 폴더 = 풀어 둔 패키지, 환경 변수는 PATH 등만)
                 ⇅ 표준 입출력 JSON 한 줄씩: handle → (generate / call_tool 부탁 → Runtime이 Gateway로) → result
```

- Agent 프로세스에는 내부 서명 키·DB 주소가 보이지 않는다. 모델·도구는 Runtime에 부탁하므로 Gateway를 우회할 수 없다.
- Agent 코드가 예외를 내면 그 호출만 500 `Agent adapter failed`, 프로세스가 죽으면 다음 호출에서 새로 띄운다. 호출의 deadline이 지나면 프로세스를 끈다.
- 프로세스 하나는 한 번에 호출 하나만 처리한다. 격리는 1단계다(파일 시스템·네트워크는 아직 막지 않음, 컨테이너/microVM으로 바꿀 자리).
- 튜닝(`POST /v1/deployments`)은 이미 한 번 불려 Runtime에 올라온 버전에만 할 수 있다.

## 검색 도구 kb-search와 도구 등록 API (U4)

Agent 패키지의 `knowledge/*.md` 자료를 push 때 검색 서비스에 넣고, Agent는 `ctx.call_tool("kb-search", "1.0.0", {"query": ...})`로 **자기 자료만** 찾는다.

```
push ─→ Platform APIs ─→ Registry 등록(201) ─→ knowledge/*.md를 제목마다 조각 ─→ 검색 서비스 PUT /v1/collections/<Agent>  (서명, 통째로 바꿈)
Agent ctx.call_tool("kb-search") ─→ Runtime ─→ 도구 경로: 등록된 도구인가, scope, 정책 자원
                                              └→ retrieval-request(knowledgeId = 호출한 Agent) ─→ 검색 서비스 POST /v1/retrievals (서명)
                                                   tenant·분류·허용 주체로 거르고 키워드 점수
                                              ←─ 문서마다 Guardrails rag 지점(위 분류 초과, 심긴 지시) → 걸린 문서는 뺀다
                                              ←─ "[1] 내용 (출처: kb://<Agent>/knowledge/<파일>#<조각>)" 또는 "검색 결과 없음"
```

- **도구 등록 API.** 도구 경로 `GET /v1/tools`(목록, upstream 주소는 빼고), `POST /v1/tools`(내부 서명 = 플랫폼 운영자, tool-descriptor + `endpoint` + `kind`). 두 worker가 PostgreSQL `tool_registry`를 같이 본다. 스택은 뜰 때 kb-search를 등록한다.
- Registry는 push된 패키지가 요청한 도구를 이 목록으로 검사한다(U2의 고정 목록을 대신함).
- shortcut: 정책 서비스가 없어서, push로 올라온 버전은 검사를 통과한 Manifest 도구를 그 호출 정책의 `allowedResources`에 더한다.
- shortcut: 검색은 키워드 겹침 점수다(벡터 검색으로 바꿀 자리). 컬렉션은 Agent마다 하나라 새 버전을 올리면 예전 버전도 새 자료를 본다.

## 실제 모델 어댑터 (U5)

기본(CI, 시나리오, 데모)은 가짜 모델이다. `make live`만 모델 경로 뒤 upstream을 Claude로 바꾼다.

```
Agent ctx.generate ─→ Runtime ─→ Agent Gateway 모델 경로 (서명, 권한, Guardrails 모델 지점, 재시도, circuit breaker, rate limit, 감사, span)
                                   └→ upstream POST /v1/chat
                                        가짜 모델  impl/fakes/fake_model.py          (기본: Stack())
                                        Claude     impl/gateway/claude_upstream.py   (make live: Stack(model="claude"))
                                                     └→ Anthropic Messages API (공식 SDK anthropic, claude-opus-5-5)
```

```sh
ANTHROPIC_API_KEY=... make live                      # 예제 Agent를 push하고 기본 질문 하나
ANTHROPIC_API_KEY=... make live Q="AI코치는 누가 써?"
```

- **키는 Gateway에만.** stack.py는 `ANTHROPIC_*` 환경 변수를 Claude upstream 프로세스에만 넘긴다. 모델 경로, Runtime, Agent 프로세스, 다른 서비스에는 없다(`test_live_model.py`가 각 프로세스 환경을 확인).
- 모델 경로는 바뀌지 않는다. `--model`(span 이름)과 `--timeout-s`(upstream 대기 상한, 실제 모델은 60초)만 받는다. 앱은 `execution.timeoutMs`를 그만큼 길게 보낸다.
- 상태 코드는 모델 경로의 재시도 규칙에 맞춘다: 연결 실패·429·5xx는 503(다시 시도), 키·요청 오류는 400(바로 끝). 오류 본문에 SDK 원문을 넣지 않는다. 거절(`refusal`)은 정해진 문구의 답이다.
- 테스트는 네트워크를 쓰지 않는다: 가짜 SDK client와, `ANTHROPIC_BASE_URL`로 가리킨 가짜 Messages API 서버.
- shortcut: 한 번에 한 답(스트리밍·대화 이력·도구 사용 없음), effort `low`와 답 길이 상한 고정. 모델 선택은 스택 단위다(정책의 provider별 모델 고르기는 아직 없다).

## 처음 온 개발자 화면 make onboard (U6)

```sh
make onboard                                   # 가짜 모델
ANTHROPIC_API_KEY=... make onboard MODEL=claude # 실제 모델(요금이 든다)
```

스택을 띄우고, 예제 Agent(`examples/agents/ai-coach-guide`)를 `agentctl push`로 올린 뒤, DevTools 화면의 **올린 Agent와 채팅**(`/#chat`)을 연다. 질문 한 턴마다 다음을 본다.

- 답과 출처(kb-search가 찾은 `kb://ai-coach-guide/…`), 실행된 Agent 버전
- 호출 trace: 정문 → invoke_agent → execute_tool kb-search → chat {모델} (Guardrails 판정 속성 포함)
- 모델 사용량: 모델 경로 span(`chat {모델}`)의 GenAI token 수(`gen_ai.usage.input_tokens`·`output_tokens`) 합계. 비용 = token 수 × 모델 단가

DevTools API: `POST /api/push`(예제 Agent push), `POST /api/invoke`에 `agent`(비우면 invoice-summary)와 응답의 `usage`.
shortcut: Agent는 대화 이력 없이 한 턴씩 답한다(세션·메모리는 다음 단계). 예제 Agent의 golden dataset이 없어 화면의 평가·튜닝은 아직 invoice-summary만 한다. 비용은 token 수까지만 보여 주고 단가표는 두지 않았다.
