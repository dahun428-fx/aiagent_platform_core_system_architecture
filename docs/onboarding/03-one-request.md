# Agent Platform APIs: 요청 하나 따라가기

> 개발자 가이드 문서입니다. 규범은 [아키텍처](../architecture.md), [Agent Tools](../agent-tools.md), [Agent Identity](../identity-and-credentials.md) 기술 표준 문서가 기준입니다.

{{journey:1}}

<p class="part">본문</p>

## 개요

Agent Platform APIs는 앱과 외부 솔루션이 플랫폼 기능을 호출하는 유일한 API 계층이자 진입 경계입니다. 모든 요청이 반드시 이곳을 지나므로 플랫폼의 정문이라고 생각하면 됩니다. Agent Platform APIs는 호출자를 인증하고, 호출할 Agent를 조회하고, 테넌트 인가와 멱등성을 확인한 뒤에만 요청을 Agent Runtime에 전달합니다.

<div class="point" markdown="1">
**{{icon:bulb}} Agent Platform APIs가 없다면** Agent마다 주소와 인증 방식이 달라지고, 같은 요청이 두 번 오면 두 번 실행됩니다.
</div>

## 처리 흐름

요청 하나가 응답이 되기까지 다섯 단계를 지납니다. 이 장에서는 첫 단계인 Agent Platform APIs를 자세히 보고, 나머지 단계는 뒤의 장들에서 하나씩 다룹니다.

<ol class="flow">
<li data-say="진입 단계입니다. 토큰으로 호출자가 누구인지 확인하고(인증), 어떤 Agent를 호출하는지 찾고(Agent 조회), 그 Agent를 호출할 권한이 있는지(인가), 같은 요청이 이미 처리됐는지(멱등성)를 봅니다.">{{icon:gateway}}<b>1. 진입</b><span>Agent Platform APIs<br>인증 · Agent 조회 · 인가 · 멱등성</span></li>
<li data-say="검사를 통과한 요청만 Agent Runtime에 전달됩니다. Runtime은 등록된 Agent 코드를 adapter라는 공통 연결 방식으로 실행합니다.">{{icon:runtime}}<b>2. 실행</b><span>Agent Runtime<br>adapter 기반 Agent 실행</span></li>
<li data-say="Agent가 ERP 같은 도구를 써야 하면 Agent Gateway의 도구 경로에 요청합니다. 실제 접속 정보는 Credential Broker가 그 호출 한 번에만 쓸 수 있게 발급합니다.">{{icon:tools}}<b>3. 도구 호출</b><span>Agent Gateway 도구 경로<br>+ Credential Broker</span></li>
<li data-say="Agent가 모델에게 묻는 단계입니다. 모델 경로가 데이터 분류를 보고 갈 수 있는 모델만 고릅니다. 기밀 데이터는 외부 모델로 보내지 않습니다.">{{icon:model}}<b>4. 모델 호출</b><span>Agent Gateway 모델 경로<br>분류 기반 라우팅</span></li>
<li data-say="처음부터 끝까지 같은 추적 번호로 기록이 남고, 결과가 호출자에게 돌아갑니다. 문제가 생기면 이 기록으로 원인을 찾습니다.">{{icon:trace}}<b>5. 기록</b><span>Agent Observability<br>E2E 실행 추적</span></li>
</ol>

Agent Platform APIs가 하는 일은 넷입니다.

<div class="cards">
<div class="card">{{icon:lock}}<b>인증</b><p>토큰의 발급자, 대상(audience), 서명, 만료를 확인해 호출자를 정합니다.</p></div>
<div class="card">{{icon:manifest}}<b>Agent 조회</b><p>Registry에서 요청 경로의 Agent ID로 실행할 고정 버전을 찾습니다.</p></div>
<div class="card">{{icon:user}}<b>테넌트 인가</b><p>호출자가 그 테넌트의 이 Agent를 호출할 권한이 있는지 확인합니다.</p></div>
<div class="card">{{icon:check}}<b>멱등성 처리</b><p>같은 <code>Idempotency-Key</code>로 같은 내용이 또 오면 저장해 둔 결과를 돌려주고, 다른 내용이 오면 거부합니다.</p></div>
</div>

나머지 네 단계는 각 장에서 자세히 봅니다. 실행은 [Agent Runtime과 Memory](11-runtime-memory.md), 도구 호출은 [Agent Tools](15-agent-tools.md)와 [Agent Identity](16-agent-identity.md), 모델 호출은 [Agent Gateway](17-agent-gateway.md), 기록은 [Agent Observability](12-observability-evaluation.md)입니다. 도구 호출의 구간별 순서는 아래 그림과 같습니다.

![Tool 호출과 Credential 발급 순서](../../diagrams/tool-credential.svg)

## 요청과 응답 형식

호출 주소는 `POST /v1/agents/{agentId}/invocations` 하나입니다. 계약은 `contracts/agent-gateway.openapi.json`에 있습니다.

| 위치 | 필드 | 의미 |
|---|---|---|
| 헤더 | `Authorization` | 회사 IdP가 발급한 access token입니다. 호출자의 Identity와 테넌트는 이 값에서만 정합니다. 본문에 `"role": "admin"`을 적어도 권한이 생기지 않습니다 |
| 헤더 | `Idempotency-Key` | 앱이 요청마다 붙이는 키입니다. 재전송할 때 같은 키를 쓰면 한 번으로 처리합니다. 없으면 422입니다 |
| 헤더 | `traceparent` | W3C Trace Context입니다. 없으면 Agent Platform APIs가 만들어 뒤의 모든 구간에 전파합니다 |
| 본문 | `input` | Agent에 전달할 입력입니다 |
| 본문 | `context.tenantId` | 토큰의 테넌트와 **비교하는 데만** 씁니다. 다르면 403입니다 |
| 본문 | `context.dataClassification` | 데이터 분류입니다. 플랫폼은 호출자가 낮춰 적은 분류를 받아들이지 않습니다 |
| 본문 | `execution.mode`, `execution.timeoutMs` | `sync` 또는 `durable`, 그리고 앱이 기다릴 수 있는 시간입니다. 뒤의 모든 구간이 이 시간 안에서 동작합니다 |
| 응답 | `invocationId` | 이 호출의 ID입니다. 기록을 찾을 때 쓰며, 앱은 사용자에게 보여 줍니다 |
| 응답 | `agentVersion` | 실제로 실행된 Agent 버전입니다 |
| 응답 | `routeDecisionId` | 모델 경로가 어느 모델로 보냈는지 기록한 값입니다 |
| 응답 | `usage` | 입력·출력 토큰 수입니다 |

## 오류와 실패 동작

오류는 RFC 9457 Problem Details(`application/problem+json`) 형식으로 돌려줍니다. 진입 단계에서 거절된 요청은 Agent 코드를 한 줄도 실행하지 않습니다.

| 조건 | 응답 | 동작 |
|---|---|---|
| 토큰이 없거나 검증에 실패함 | 401 | 호출자를 알 수 없어 Agent Runtime에 전달하지 않습니다 |
| 본문의 `tenantId`가 토큰의 테넌트와 다름 | 403 | 테넌트는 검증된 토큰에서만 정합니다 |
| 호출자에게 Manifest의 `requiredScopes`가 모두 있지 않음 | 403 | Agent 코드는 실행되지 않습니다([Agent Identity](16-agent-identity.md)) |
| 같은 `Idempotency-Key`에 다른 내용 | 409 `CONFLICT` | 실수나 재전송 공격일 수 있어 거부합니다 |
| `Idempotency-Key`가 없음 | 422 `VALIDATION_ERROR` | 재전송해도 안전하도록 키는 필수입니다 |

오래 걸리는 호출은 `execution.mode`를 `durable`로 보내고 202를 받은 뒤, 상태 조회(`getInvocation`)와 승인 제출(`submitApproval`)로 이어 갑니다. 이 흐름은 계약만 있고 로컬 mock은 501을 돌려줍니다([AI Platform Applications](20-applications.md)).

## 개발자가 할 일

1. 호출 코드를 씁니다. 주소는 `POST /v1/agents/{agentId}/invocations` 하나입니다.
2. 요청마다 `Idempotency-Key`를 붙이고, 재전송할 때는 같은 키를 씁니다.
3. 응답의 `invocationId`를 사용자에게 보여 주고 기록에 남깁니다.
4. 오류 응답은 상태 코드와 `code`로 처리합니다.

<div class="scope" markdown="1">
**제공 범위 (v0.1)**

| 항목 | 등급 | 확인하는 곳 |
|---|---|---|
| Agent 호출 API(동기), 테넌트 비교, 멱등성, Problem Details | 실행 | 스켈레톤(`make skeleton` 3단계), 로컬 mock, 적합성 C3~C6 |
| 결과 조회, Agent Card 조회 | 실행 | 스켈레톤 `GET /v1/agents/{agentId}/invocations/{invocationId}`, `GET /v1/agents/{agentId}` |
| 목록·취소·이벤트·승인 API | 계약 | `contracts/agent-gateway.openapi.json`. 로컬 mock은 501 |
| 토큰 검증(RFC 9068 JWT, JWKS) | 실행 | 스켈레톤의 IdP stub `impl/identity/idp.py`. 회사 IdP 연동은 정의 단계이고, 로컬 mock은 고정 토큰 `Bearer mock-user`만 받습니다 |
</div>

## 규칙

<div class="compare" markdown="1">
<div class="bad" markdown="1">
**{{icon:cross}} 신뢰하지 않는 값**

요청 본문의 `tenantId`, `"role": "admin"` 같은 값입니다. 요청 본문에 무엇을 적어도 권한은 생기지 않습니다.
</div>
<div class="good" markdown="1">
**{{icon:check}} 신뢰하는 값**

검증된 토큰에서 얻은 Identity와 테넌트입니다. 요청 본문의 값은 토큰 값과 **비교하는 데만** 씁니다.
</div>
</div>

- 앱과 외부 솔루션은 Agent Platform APIs로만 들어옵니다(MUST).
- Agent Platform APIs는 Agent 버전, 검증된 실행 주체 정보(identity context), 정책 컨텍스트(policy context)를 Runtime에 넘깁니다. Runtime은 이 권한을 임의로 바꿀 수 없습니다(MUST NOT).
- 같은 키·같은 내용은 저장된 결과를 돌려주고, 같은 키·다른 내용은 409로 거부합니다(MUST).
- `traceparent`는 Agent Platform APIs에서 받거나 만들어 뒤의 모든 구간에 전파합니다(MUST).

<div class="terms" markdown="1">
<span class="label">주요 용어</span> [Agent Platform APIs](09-glossary.md#term-platform-apis) [멱등성 키](09-glossary.md#term-idempotency) [identity context](09-glossary.md#term-identity-context) [routeDecisionId](09-glossary.md#term-route-decision) [traceparent](09-glossary.md#term-trace) [Problem Details](09-glossary.md#term-problem) [테넌트](09-glossary.md#term-tenant)
</div>

## 한 문장으로

모든 요청이 지나는 진입 계층이고, 누가 보냈는지와 같은 요청이 또 왔는지를 여기서 가립니다.

<div class="check" markdown="1">
**{{icon:question}} 이해 점검**

<details markdown="1"><summary>Q1. 앱이 응답을 기다리다 같은 요청을 한 번 더 보냈습니다. Agent는 몇 번 실행되고 왜 그런가요?</summary>
한 번입니다. 두 요청의 Idempotency-Key와 내용이 같으므로 Agent Platform APIs가 저장해 둔 결과를 돌려주고 다시 실행하지 않습니다.
</details>

<details markdown="1"><summary>Q2. 요청 본문에 다른 팀의 tenantId를 적으면 그 팀의 데이터에 접근할 수 있나요?</summary>
아니요, 접근할 수 없습니다. 테넌트는 검증된 토큰에서 정하고 본문의 값은 비교에만 씁니다. 두 값이 다르면 403입니다.
</details>

<details markdown="1"><summary>Q3. 토큰 없이 보낸 요청에서 Agent 코드는 어디까지 실행되나요?</summary>
한 줄도 실행되지 않습니다. Agent Platform APIs가 401로 돌려보냅니다.
</details>
</div>

<p class="part">예시: 청구서 요약 Agent</p>

## 사례 조건

`user-demo`가 업무 앱에서 청구서 `INV-2026-001`의 요약을 요청하고, 응답이 늦어 앱이 같은 요청을 재전송하는 경우입니다. 이 예시에서는 Agent Platform APIs가 호출자를 확인하고 재전송을 한 번으로 처리하는 과정을 요청·응답 원문으로 봅니다. 값은 [예시 구성](02-big-picture.md)과 같고, 응답은 모두 스켈레톤에서 실제로 받은 값입니다.

| 항목 | 값 |
|---|---|
| 호출자 | `user-demo` (`agents.invoke` `models.invoke` `tools.read`) |
| Agent | `invoice-summary` 1.0.0 |
| 테넌트 | `tenant-demo` |
| 입력 | `"청구서 INV-2026-001 요약해 줘"` |
| 데이터 분류 | `internal` |
| 상황 | 응답 지연으로 앱이 같은 `Idempotency-Key`로 한 번 더 보냅니다 |

## 요청과 응답

업무 앱이 보낸 요청입니다. 본문은 `examples/fixtures/invocation.json`에 입력만 바꾼 것입니다.

<!-- kind: example -->

```text
POST /v1/agents/invoice-summary/invocations
Authorization: Bearer <IdP가 user-demo에게 발급한 access token (RFC 9068 JWT)>
Idempotency-Key: <재전송 요청을 식별하는 키>
```

```json
{
  "input": {"type": "message", "content": "청구서 INV-2026-001 요약해 줘"},
  "context": {"tenantId": "tenant-demo", "dataClassification": "internal"},
  "execution": {"mode": "sync", "timeoutMs": 5000}
}
```

스켈레톤이 돌려준 응답입니다. 같은 키로 재전송한 두 번째 요청도 `invocationId`까지 똑같은 응답을 받았습니다.

<!-- kind: run boundary: skeleton -->

```json
{
  "invocationId": "inv-1b0e281256434f7b91ff38db2a20d18a",
  "agentVersion": "1.0.0",
  "status": "succeeded",
  "output": {"type": "message", "content": "mock:거래처 한빛상사 / 합계 1,250,000원 / 지급 상태 미지급"},
  "traceparent": "00-df833beb25709006ddcbd20c56360f6e-26616cdbba8cb338-01",
  "routeDecisionId": "route-self-hosted",
  "usage": {"inputTokens": 24, "outputTokens": 9}
}
```

- `agentVersion`: 경로에 버전을 적지 않았으므로 Registry의 최신 버전 1.0.0이 실행됐습니다.
- `output.content`: 스켈레톤의 모델은 가짜 구현(fake)이라 앞에 `mock:`이 붙습니다. 지급 기한이 빠져 있는데, 이것이 [Agent Evaluation](18-agent-evaluation.md)이 찾아내는 1.0.0의 결함입니다.
- `routeDecisionId`: 모델 경로가 고른 모델입니다. 정책에 따라 자체 호스팅 모델로 갔습니다.
- `invocationId`, `traceparent`: 실행할 때마다 달라집니다.

## 처리 단계

위 요청이 Agent Platform APIs에서 거치는 확인과, 그 확인에 쓰인 이 요청의 값입니다. 순서는 `impl/platform_api.py`의 처리 순서입니다.

| 순서 | 확인 | 이 요청의 값 | 결과 |
|---|---|---|---|
| 1 | 인증 | IdP의 JWKS로 서명·발급자·대상·만료 검증 | 호출자 `user-demo`, 테넌트 `tenant-demo` |
| 2 | 테넌트 인가 | 본문 `tenantId` `tenant-demo` = 토큰의 `tenant_id` | 통과 |
| 3 | scope 확인 | 토큰에 `agents.invoke` 있음 | 통과 |
| 4 | Agent 조회 | Registry에서 `invoice-summary` 조회 | 최신 버전 1.0.0 |
| 5 | 멱등성 | 처음 보는 `Idempotency-Key` | Agent Runtime에 전달하고 결과를 키와 함께 저장 |
| 6 | 재전송 | 같은 키, 같은 내용 | 저장된 결과를 반환. Agent는 다시 실행되지 않습니다 |

## 실패 사례

같은 요청에서 조건 하나만 바꿨을 때 스켈레톤이 돌려준 응답입니다. 모두 RFC 9457 Problem Details 형식이고, `detail`은 응답 원문 그대로입니다.

<!-- kind: run boundary: skeleton -->

| 바꾼 조건 | 응답 | `detail` | 멈춘 곳 |
|---|---|---|---|
| `Authorization`을 붙이지 않음 | 401 `UNAUTHENTICATED` | `Bearer access token is required` | 1 인증. Agent 코드는 실행되지 않습니다 |
| 본문 `tenantId`를 `tenant-other`로 적음 | 403 `FORBIDDEN` | `Token tenant does not match the request` | 2 테넌트 인가 |
| 호출자를 `user-viewer`로 바꿈 | 403 `FORBIDDEN` | `Token lacks agents.invoke scope` | 3 scope 확인 |
| 경로를 등록되지 않은 `my-message-agent`로 바꿈 | 404 `NOT_FOUND` | `Agent is not registered` | 4 Agent 조회 |
| 같은 키로 입력을 `"청구서 INV-2026-002 요약해 줘"`로 바꿈 | 409 `CONFLICT` | `Idempotency key reused for different request` | 5 멱등성 |
| `Idempotency-Key`를 빼고 보냄 | 422 `VALIDATION_ERROR` | `Idempotency-Key is required` | 요청 검증 |

본문의 테넌트가 토큰과 다를 때 받은 응답 전체입니다.

<!-- kind: run boundary: skeleton -->

```json
{"type": "about:blank", "title": "FORBIDDEN", "status": 403, "detail": "Token tenant does not match the request", "code": "FORBIDDEN", "traceId": "e4280f62f4c342ca9b85f444d897d95c"}
```

## 직접 해 보기

<div class="sim" data-sim="request"></div>

<ol class="mission">
<li>토큰을 빼고 보내 보세요. 어느 단계에서 멈추나요.</li>
<li>권한이 모자란 사용자(<code>user-viewer</code>)로 보내면 Agent 코드가 실행되나요.</li>
</ol>

<details class="more" markdown="1"><summary>더 해 보기: 같은 요청을 여러 번 보내기</summary>

<div class="sim" data-sim="idempotency"></div>

<ol class="mission">
<li>같은 키로 같은 요청을 두 번 보내면 Agent는 몇 번 실행되나요.</li>
<li>같은 키에 다른 내용을 실으면 어떻게 되나요.</li>
</ol>
</details>

**내 PC에서 해 보기** 저장소 루트에서 `make skeleton`을 실행하면 3번째 줄(Agent 호출)이 이 장의 정상 호출과 404를 확인합니다. 실패 사례 표의 응답은 `impl/tests/test_guide_examples.py`가 같은 스택에 같은 요청을 보내 확인합니다. PostgreSQL이 필요합니다([로컬 환경 구성](07-hands-on.md)).

## 코드로 보기: Agent Platform APIs를 붙인다

앞에서 설명한 Agent Platform APIs의 핵심 동작을 열 줄 남짓한 코드로 직접 짜 봅니다. [Core Systems 지도](02-big-picture.md)의 출발점 코드에 첫 조각을 붙이는 단계입니다.

{{blocks:1}}

### Agent Platform APIs가 없을 때

출발점의 Agent는 `invoke(request)`로 요청을 직접 받기 때문에, 다음 호출이 모두 그대로 실행됩니다.

```python
agent.invoke({"content": "청구서 INV-2026-001 요약해 줘"})              # 보낸 사람이 없어도 요약이 나갑니다
agent.invoke({"content": "청구서 INV-2026-001 요약해 줘", "key": "k1"})
agent.invoke({"content": "청구서 INV-2026-001 요약해 줘", "key": "k1"})  # 같은 요청인데 모델을 또 부릅니다
```

### enter()가 하는 일

진입 함수 `enter()`가 하는 일을 먼저 말로 적으면 네 갈래입니다.

```text
enter(요청):
    토큰이 없거나 모르는 토큰이면
        401로 돌려보낸다                      # Agent 코드는 한 줄도 실행되지 않는다
    처음 보는 요청 번호이면
        Agent를 실행하고, 결과를 번호와 함께 적어 둔다
    본 적 있는 번호이고 내용도 같으면
        적어 둔 결과를 그대로 돌려준다        # 다시 실행하지 않는다
    본 적 있는 번호인데 내용이 다르면
        409로 돌려보낸다
```

이것을 그대로 코드로 옮기면 이렇게 됩니다.

<!-- kind: example -->
```python
# examples/build/step1/mini_platform.py
USERS = {"token-demo": "user-demo", "token-viewer": "user-viewer"}  # 회사 IdP를 흉내 낸 가짜 사용자 목록(토큰 -> 사용자)
done = {}  # 요청 번호 -> (내용, 결과)


def enter(request, agent):
    # ① 모르는 사람은 돌려보낸다
    if request.get("token") not in USERS:
        return {"status": 401}
    # ② 처리 기록에 있는 번호인가
    if request["key"] in done:
        content, result = done[request["key"]]
        # ③ 내용이 같으면 적어 둔 결과, 다르면 409
        return result if content == request["content"] else {"status": 409}
    # ④ 처음 보는 요청만 Agent를 실행한다
    result = {"status": 200, "output": agent.handle(request["content"])}
    # ⑤ 처리 기록에 적는다
    done[request["key"]] = (request["content"], result)
    return result
```

- **①** 토큰이 `USERS`에 없으면 바로 돌려보냅니다. 이 `return`이 `agent.handle`보다 위에 있다는 점이 중요합니다. 인증에 실패한 요청은 Agent 코드까지 가지 못합니다.
- **②** `done`은 멱등성 키별 처리 기록입니다. 요청 번호가 여기 있으면 이미 처리한 요청입니다.
- **③** 처리 기록에 적어 둔 내용과 지금 온 내용을 비교해, 같으면 적어 둔 결과를 돌려주고 다르면 409를 돌려줍니다. 어느 쪽이든 Agent는 다시 실행되지 않습니다.
- **④** 여기까지 온 요청만 Agent를 실행합니다. Agent에는 요청 전체가 아니라 `content`만 넘어갑니다. 토큰과 요청 번호는 `enter()` 안에서만 쓰입니다.
- **⑤** 결과를 돌려주기 전에 처리 기록에 적습니다. 다음에 같은 번호가 오면 ②에서 걸립니다.

### 요청 네 개가 지나가는 모습

같은 `enter()`에 요청 네 개를 차례로 넣었을 때 각 요청이 어느 줄에서 끝나는지 따라가 봅니다. 맨 오른쪽 열은 그 시점까지 모델이 불린 횟수입니다.

| 순서 | 요청 | 끝나는 곳 | 돌아오는 값 | 처리 기록 `done` | 모델 호출 |
|---|---|---|---|---|---|
| 1 | 번호 `k1`, 토큰 없음 | ① | `{'status': 401}` | 비어 있음 | 0 |
| 2 | 번호 `k1`, `user-demo`의 토큰 | ④ ⑤ | `{'status': 200, 'output': '요약: 한빛상사 …'}` | `k1` | 1 |
| 3 | 2번과 똑같은 요청 | ② ③ | 2번과 같은 값 | `k1` | 1 |
| 4 | 번호 `k1`, 내용만 `INV-2026-002` | ② ③ | `{'status': 409}` | `k1` | 1 |

3번에서 모델 호출이 1에 머무는 것이 "한 번만 실행한다"의 실제 모습입니다. 4번은 번호는 같은데 내용이 다르므로, 실수이거나 누군가 번호를 가져다 쓴 것으로 보고 거절합니다. 1번이 `done`에 아무것도 남기지 않는다는 점도 눈여겨볼 만합니다. 거절된 요청이 번호를 차지하지 않으므로, 같은 번호 `k1`로 다시 보낸 2번이 정상 처리됩니다.

### Agent 코드에서 바뀌는 것

<!-- kind: example -->
```diff
 # examples/build/step0/agent.py  →  examples/build/step1/agent.py
-def invoke(request):
-    invoice_id = re.search(r"INV-\d{4}-\d{3}", request["content"]).group()
+def handle(content):
+    invoice_id = re.search(r"INV-\d{4}-\d{3}", content).group()
     invoice = world.erp_read(ERP_PASSWORD, invoice_id)
-    summary = world.model(f"{invoice['vendor']} {invoice['amount']:,}원, 납기 {invoice['due']}")
-    return {"status": 200, "output": summary}
+    return world.model(f"{invoice['vendor']} {invoice['amount']:,}원, 납기 {invoice['due']}")
```

Agent 코드는 오히려 줄었습니다. 요청을 열어 보고 응답 형식을 맞추는 일이 `enter()`로 넘어가서, Agent에는 내용을 받아 요약을 돌려주는 일만 남았습니다. 토큰 확인과 재전송 처리는 Agent 코드에 한 줄도 들어가지 않았습니다. 다른 팀이 새 Agent를 만들어도 같은 Agent Platform APIs 뒤에 두기만 하면 두 가지를 그대로 얻습니다.

### 검사 결과

같은 검사 여섯 개를 다시 돌린 결과입니다(`python examples/build/check.py step1`).

<!-- kind: run boundary: local -->
```text
응답 {'status': 200, 'output': '요약: 한빛상사 1,250,000원, 납기 2026-12-31'}
PASS 1 토큰 없는 요청은 거절한다
PASS 2 같은 요청이 두 번 와도 한 번만 실행한다
FAIL 3 Agent 코드에 ERP 비밀번호가 없다
FAIL 4 Manifest에 없는 도구는 부를 수 없다
FAIL 5 권한이 모자란 사용자(user-viewer)는 거절한다
FAIL 6 Agent 코드가 모델을 직접 부르지 않는다
2/6
```

호출자가 받는 응답은 출발점과 글자 하나 다르지 않고, 검사 1과 2만 통과로 바뀌었습니다. 두 검사가 실제로 확인하는 것은 위 표의 1번 행과 3번 행입니다.

<!-- kind: example -->
```python
def rejects_missing_token():
    return send({**ask, "key": "k0"})["status"] == 401     # 표의 1번 행


def runs_once():
    before = world.model_calls
    send({**ask, "token": "token-demo"})
    send({**ask, "token": "token-demo"})
    return world.model_calls - before == 1                  # 표의 3번 행
```

### 실제 플랫폼과의 대응

| 이 코드 | 실제 플랫폼 |
|---|---|
| `request["token"]` | `Authorization` 헤더의 사용자 토큰. 회사 IdP가 발급합니다 |
| `request["key"]` | `Idempotency-Key` 헤더. 없으면 422로 거절합니다 |
| `done` 딕셔너리 | 재시작해도 남는 저장소 |
| `enter()` | `POST /v1/agents/{agentId}/invocations` |

Agent 코드에는 아직 `ERP_PASSWORD = "erp-s3cret"`이 남아 있습니다. 이 줄은 [Agent Tools](15-agent-tools.md)의 코드로 보기에서 지웁니다.

다음 단계는 ② Agent 등록입니다. Agent Platform APIs가 조회한 `invoice-summary`가 어떻게 Registry에 등록됐는지 봅니다.

<div class="refs" markdown="1">
**{{icon:book}} 근거와 참고 자료**

- 오류 형식과 토큰 교환: [IETF·OAuth](10-references.md#ref-identity)
- 실행 추적 규격: [OpenTelemetry GenAI](10-references.md#ref-otel)
</div>
