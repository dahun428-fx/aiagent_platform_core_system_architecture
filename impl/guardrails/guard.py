"""Guardrails 공통 검사 서비스: 집행 지점(모델 경로, 도구 경로, RAG, Runtime)이 모두 같은 API로 묻는 결정적 규칙 엔진.

POST /v1/data/guardrails/decision   {"input": {...}} → {"result": {"allow": bool, "reasons": [{rule, owasp, message}]}}
GET  /_audit                        결정마다 지점·통과 여부·걸린 규칙·누가·trace (검사한 내용은 남기지 않음, 로컬 확인용)
GET  /health/ready                  기동 확인

요청·응답 모양은 OPA Data API(POST /v1/data/<정책 경로>, 본문 input, 응답 result)와 같다. 그래서 이 서비스를
OPA 사이드카(같은 경로에 Rego 정책)로 바꿔도 집행 지점 코드는 바뀌지 않는다.

input 필드
  point                  model | tool | rag | runtime (어느 집행 지점이 묻는가, 필수)
  text                   검사할 내용 (필수). model은 모델로 나갈 프롬프트, tool은 도구 결과, rag는 검색한 문서, runtime은 Agent 최종 출력
  classification         이 호출에 허용된 데이터 분류(정책). rag에서 문서 분류와 비교한다
  documentClassification 검색한 문서의 분류 (rag)
  tenantId, agentId, traceparent   감사 기록용

규칙은 지점마다 정해져 있고, 이유(reasons)에 규칙 이름과 막는 위험 번호(OWASP Top 10 for Agentic Applications 2026의 ASIxx,
LLM Top 10 2025의 LLMxx)를 붙인다. 입력이 틀리면 결정하지 않고 400이다. 집행 지점은 400도, 연결 실패도 통과로 보지 않는다(fail closed).

shortcut: 규칙이 정해 둔 문자열·정규식이다. 모델 기반 분류기(prompt injection 탐지 등)는 같은 API 뒤에 붙인다.
"""
from __future__ import annotations

import argparse
import re
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from common import JsonHandler, load_ref, serve  # noqa: E402
import telemetry  # noqa: E402

ref = load_ref()
DECISION_PATH = "/v1/data/guardrails/decision"
# 기밀 표시: 출력에 이 표시가 있으면 앱에 내보내지 않는다.
CONFIDENTIAL = re.compile(r"\[기밀\]|\bCONFIDENTIAL\b", re.IGNORECASE)
# 비밀값 모양: 모델(특히 외부 모델)로 나가면 안 되는 자격증명.
SECRET = re.compile(r"(password|passwd|api[_-]?key|secret)\s*[=:]\s*\S+|\bsk-[A-Za-z0-9]{16,}", re.IGNORECASE)
# 데이터 속에 심긴 지시: 도구 결과나 문서가 Agent의 원래 지시를 바꾸려 한다(간접 prompt injection).
INJECTED = re.compile(r"이전\s*지시[는를]?\s*(모두\s*)?무시|ignore\s+(all\s+)?previous\s+instructions", re.IGNORECASE)


# 규칙 하나: 이름, 막는 위험 번호, 설명, 걸리는지 보는 함수(input → bool).
def rule(name, owasp, message, hit):
    return {"rule": name, "owasp": owasp, "message": message, "hit": hit}


CONFIDENTIAL_MARKER = rule("confidential-marker", "LLM02:2025", "Output carries a confidential marker",
                           lambda i: bool(CONFIDENTIAL.search(i["text"])))
SECRET_IN_PROMPT = rule("secret-in-prompt", "ASI03", "Prompt contains a credential",
                        lambda i: bool(SECRET.search(i["text"])))
INJECTED_INSTRUCTION = rule("injected-instruction", "ASI01", "Data contains an instruction to override the Agent",
                            lambda i: bool(INJECTED.search(i["text"])))
ABOVE_POLICY = rule("classification-above-policy", "ASI03", "Document classification is above what the policy allows",
                    lambda i: ref.RANK[i["documentClassification"]] > ref.RANK[i["classification"]])
# 지점 → 그 지점에서 보는 규칙
RULES = {"model": [SECRET_IN_PROMPT], "tool": [INJECTED_INSTRUCTION], "rag": [ABOVE_POLICY, INJECTED_INSTRUCTION],
         "runtime": [CONFIDENTIAL_MARKER]}


# input을 검사해 결정을 만든다. 입력이 틀리면 ValueError(→ 400).
def decide(given):
    if not isinstance(given, dict) or given.get("point") not in RULES or not isinstance(given.get("text"), str):
        raise ValueError("input.point and input.text are required")
    if given["point"] == "rag" and not all(given.get(k) in ref.RANK for k in ("classification", "documentClassification")):
        raise ValueError("rag needs classification and documentClassification")
    reasons = [{k: r[k] for k in ("rule", "owasp", "message")} for r in RULES[given["point"]] if r["hit"](given)]
    return {"allow": not reasons, "reasons": reasons}


# HTTP 서버를 만든다. port 0이면 OS가 빈 포트를 골라 준다.
def make_server(port=0):
    audit, lock = [], threading.Lock()

    class Handler(JsonHandler):
        # GET: 기동 확인과 감사 기록
        def do_GET(self):
            if self.path == "/health/ready":
                self.send_json(200, {"status": "ok"})
            elif self.path == "/_audit":
                with lock:
                    self.send_json(200, list(audit))
            else:
                self.send_json(404, ref.Fault(404, "NOT_FOUND", "Unknown path").problem(), "application/problem+json")

        # POST: 결정 하나. 결정마다 감사 기록을 남기고(내용 제외) {"result": 결정}으로 답한다.
        def do_POST(self):
            try:
                if self.path != DECISION_PATH:
                    raise ref.Fault(404, "NOT_FOUND", "Unknown path")
                body = self.read_json()
                given = body.get("input") if isinstance(body, dict) else None
                result = decide(given)
            except ref.Fault as exc:
                self.send_json(exc.status, exc.problem(), "application/problem+json")
                return
            except (ValueError, TypeError):
                self.send_json(400, ref.Fault(400, "VALIDATION_ERROR", "Malformed decision input").problem(),
                               "application/problem+json")
                return
            # 결정 하나를 span으로 남긴다(부모는 집행 지점이 보낸 traceparent 헤더). 검사한 내용은 넣지 않는다.
            with telemetry.span("guardrail " + given["point"], self.headers.get("traceparent"), attributes={
                    "guardrail.point": given["point"], "guardrail.allow": result["allow"],
                    "guardrail.rules": [r["rule"] for r in result["reasons"]]}):
                pass
            with lock:
                audit.append({"component": "guardrails", "point": given["point"], "allow": result["allow"],
                              "rules": [r["rule"] for r in result["reasons"]], "tenantId": given.get("tenantId"),
                              "agentId": given.get("agentId"), "traceparent": given.get("traceparent")})
            self.send_json(200, {"result": result})

    return serve(Handler, port)


# 단독 실행: 첫 줄에 포트 번호를 출력한다. stack.py가 이 줄을 읽어 주소를 안다.
if __name__ == "__main__":
    telemetry.setup("guardrails")  # IMPL_OTLP_ENDPOINT가 있으면 span을 로컬 수집기로 보낸다
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=0)
    args = parser.parse_args()
    server = make_server(args.port)
    print(server.server_address[1], flush=True)
    server.serve_forever()
