"""검색 서비스(kb-search의 upstream): Agent 자료(knowledge/)를 조각으로 저장하고, 질문에 맞는 조각을 접근 제어를 거쳐 돌려준다.

PUT  /v1/collections/<knowledgeId>   {"documents": [retrieval 문서 모양]} → 그 컬렉션을 통째로 바꾼다(서명 필요) → 200 {"count"}
POST /v1/retrievals                  계약 retrieval-request → retrieval(서명 필요). Agent Gateway 도구 경로만 부른다.
GET  /health/ready                   기동 확인

접근 제어(돌려주기 전에 거른다): 문서의 tenantId가 호출 identity의 tenant와 같고, 분류가 정책 분류 이하이고,
allowedPrincipals에 호출 주체(principalId, 없으면 workloadId)나 "everyone"이 있어야 한다.
어느 컬렉션을 찾을지(knowledgeId)는 도구 경로가 호출한 Agent로 정한다. 이 서비스는 받은 knowledgeId만 본다.

점수: 질문 낱말(끝 조사를 뗀 것)이 조각에 몇 개 들어 있는가(키워드 겹침). 0점은 돌려주지 않는다.
shortcut: 임베딩·벡터 검색이 없다(pgvector로 바꿀 자리). 컬렉션 하나를 통째로 읽어 파이썬에서 점수를 매긴다.
"""
from __future__ import annotations

import argparse
import hmac
import os
import re
import sys
from pathlib import Path
from urllib.parse import quote

import psycopg
from psycopg.types.json import Jsonb

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from common import DATABASE_ENV, KEY_ENV, SIGNATURE_HEADER, JsonHandler, load_ref, serve, sign  # noqa: E402

ref = load_ref()
EVERYONE = "everyone"  # allowedPrincipals에 있으면 같은 tenant의 누구나
KNOWLEDGE = re.compile(r"/v1/collections/([a-z][a-z0-9.-]{1,63})")
PARTICLES = ("에서는", "에서", "으로", "에게", "까지", "부터", "은", "는", "이", "가", "을", "를", "의", "에", "로", "와", "과",
             "도", "만", "야", "요")  # 낱말 끝에서 하나만 뗀다
SCHEMA = """
CREATE TABLE IF NOT EXISTS kb_documents (
    knowledge_id text NOT NULL,
    document_id  text NOT NULL,
    document     jsonb NOT NULL,
    PRIMARY KEY (knowledge_id, document_id)
)"""


def terms(text):
    words = [w.lower() for w in re.findall(r"[0-9A-Za-z가-힣]+", text)]
    stripped = []
    for w in words:
        for p in PARTICLES:
            if w.endswith(p) and len(w) > len(p) + 1:
                w = w[: -len(p)]
                break
        if len(w) >= 2:
            stripped.append(w)
    return set(stripped)


def score(query, content):
    lowered = content.lower()
    return sum(1 for t in terms(query) if t in lowered)


def slug(stem):
    s = re.sub(r"[^a-z0-9.-]+", "-", stem.lower()).strip("-.") or "doc"
    return s if s[0].isalpha() else "d" + s


# Markdown 자료 하나를 제목(#으로 시작하는 줄)마다 조각으로 나눈다. 빈 조각은 버린다.
def chunk(agent_id, path, text, tenant_id="tenant-demo", classification="internal"):
    parts, current = [], []
    for line in text.splitlines():
        if line.startswith("#") and current:
            parts.append("\n".join(current))
            current = []
        current.append(line)
    parts.append("\n".join(current))
    parts = [p.strip() for p in parts if p.strip()]
    base = slug(Path(path).stem)
    return [{"documentId": f"{base}-{i}"[:64], "content": p, "citation": f"kb://{agent_id}/{quote(path)}#{i}",
             "classification": classification, "tenantId": tenant_id, "allowedPrincipals": [EVERYONE]}
            for i, p in enumerate(parts, 1)]


def visible(doc, identity, policy):
    who = identity.get("principalId", identity["workloadId"])
    return (doc["tenantId"] == identity["tenantId"] and ref.RANK[doc["classification"]] <= ref.RANK[policy["classification"]]
            and (EVERYONE in doc["allowedPrincipals"] or who in doc["allowedPrincipals"]))


class Store:
    def __init__(self, url):
        self.url = url
        with self.connect() as conn:
            conn.execute(SCHEMA)

    def connect(self):
        return psycopg.connect(self.url, autocommit=True, connect_timeout=5)

    # 컬렉션을 통째로 바꾼다(한 트랜잭션). 같은 Agent를 다시 올리면 자료도 새 것으로.
    def replace(self, knowledge_id, documents):
        with self.connect() as conn, conn.transaction():
            conn.execute("DELETE FROM kb_documents WHERE knowledge_id = %s", (knowledge_id,))
            for d in documents:
                conn.execute("INSERT INTO kb_documents (knowledge_id, document_id, document) VALUES (%s, %s, %s)",
                             (knowledge_id, d["documentId"], Jsonb(d)))

    def documents(self, knowledge_id):
        with self.connect() as conn:
            return [d for (d,) in conn.execute("SELECT document FROM kb_documents WHERE knowledge_id = %s ORDER BY document_id",
                                               (knowledge_id,)).fetchall()]


def search(store, request):
    ref.validate("retrieval-request", request)
    docs = [d for d in store.documents(request["knowledgeId"]) if visible(d, request["identity"], request["policy"])]
    ranked = sorted(((score(request["query"], d["content"]), d) for d in docs), key=lambda x: -x[0])
    out = {"documents": [d for s, d in ranked if s > 0][: request["limit"]], "traceparent": request["traceparent"]}
    ref.validate("retrieval", out)
    return out


def make_server(key, database_url, port=0):
    store = Store(database_url)

    class Handler(JsonHandler):
        def fail(self, exc):
            self.send_json(exc.status, exc.problem(self.headers.get("traceparent")), "application/problem+json")

        def signed_body(self):
            body = self.read_json()
            signature = self.headers.get(SIGNATURE_HEADER)
            if not signature or not hmac.compare_digest(signature, sign(key, body)):
                raise ref.Fault(403, "FORBIDDEN", "Internal signature missing or invalid")
            return body

        def do_GET(self):
            if self.path == "/health/ready":
                self.send_json(200, {"status": "ok"})
            else:
                self.fail(ref.Fault(404, "NOT_FOUND", "Unknown path"))

        def do_PUT(self):
            try:
                match = KNOWLEDGE.fullmatch(self.path)
                if not match:
                    raise ref.Fault(404, "NOT_FOUND", "Unknown path")
                body = self.signed_body()
                docs = body.get("documents") if isinstance(body, dict) else None
                ref.validate("retrieval", {"documents": docs, "traceparent": "00-" + "1" * 32 + "-" + "1" * 16 + "-01"})
                store.replace(match[1], docs)
                self.send_json(200, {"count": len(docs)})
            except ref.Fault as exc:
                self.fail(exc)
            except (ValueError, TypeError):
                self.fail(ref.Fault(400, "VALIDATION_ERROR", "Malformed request"))

        def do_POST(self):
            try:
                if self.path != "/v1/retrievals":
                    raise ref.Fault(404, "NOT_FOUND", "Unknown path")
                self.send_json(200, search(store, self.signed_body()))
            except ref.Fault as exc:
                self.fail(exc)
            except (ValueError, TypeError):
                self.fail(ref.Fault(400, "VALIDATION_ERROR", "Malformed request"))

    return serve(Handler, port)


# 단독 실행: 첫 줄에 포트 번호를 출력한다. stack.py가 이 줄을 읽어 주소를 안다.
if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=0)
    args = parser.parse_args()
    for name in (KEY_ENV, DATABASE_ENV):
        if not os.environ.get(name):
            sys.exit(f"{name} is required")
    server = make_server(os.environ[KEY_ENV], os.environ[DATABASE_ENV], args.port)
    print(server.server_address[1], flush=True)
    server.serve_forever()
