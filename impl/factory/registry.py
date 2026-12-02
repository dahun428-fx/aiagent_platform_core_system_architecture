"""Agent Factory Registry: Agent를 A2A 1.0 Agent Card로 등록하고 조회한다.

등록 레코드는 A2A 1.0 Agent Card 그대로다. 카드 검사는 공식 A2A Python SDK(a2a-sdk)의 AgentCard 타입으로 한다:
사양에 없는 필드는 받지 않고, 사양이 필수(REQUIRED)로 표시한 필드가 비면 거부한다.
버전은 SemVer(MAJOR.MINOR.PATCH)이고, (이름, 버전) 한 쌍이 PostgreSQL 표 agent_cards의 한 줄이다.
새 버전은 새 줄로 쌓이고 이미 있는 버전은 덮어쓰지 않는다(409). 조회는 최신 버전(SemVer 순서) 또는 특정 버전이다.

POST /v1/agents                                          Agent Card 등록 → 201, 같은 이름·버전이 있으면 409
GET  /v1/agents/<name>                                   최신 버전의 Agent Card
GET  /v1/agents/<name>/versions                          모든 버전의 Agent Card(SemVer 순서)
GET  /v1/agents/<name>/versions/<version>                그 버전의 Agent Card
POST /v1/agents/<name>/versions/<version>/evaluations    그 버전의 평가 결과 저장(evaluation.schema.json) → 201
GET  /v1/agents/<name>/versions/<version>/evaluations    그 버전의 평가 결과 목록(저장한 순서)
POST /v1/packages                                        Agent 패키지(zip) 받기 → 검사(factory/package.py) → 패키지 저장소 + 카드 등록 → 201
GET  /v1/packages/<name>/<version>                       올라온 패키지 기록 {agentId, version, digest, manifest}
GET  /v1/packages/<name>/<version>/archive               패키지 zip 그대로(Runtime이 불러올 때)

평가 결과는 Agent 버전에 붙는다(K8). 등록되지 않은 버전이면 404, 결과의 agentVersion이 주소의 버전과 다르면 422,
같은 evaluationId를 다시 저장하면 409다. 평가 결과도 쌓이기만 하고 바뀌지 않는다.
"""
from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path

import psycopg
from a2a.types import AgentCard
from google.api import field_behavior_pb2
from google.protobuf.json_format import MessageToDict, ParseDict, ParseError
from psycopg.types.json import Jsonb

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from common import DATABASE_ENV, JsonHandler, TooLarge, call_json, load_ref, serve  # noqa: E402
from factory import package  # noqa: E402

ref = load_ref()
NAME = re.compile(r"[a-z][a-z0-9.-]{1,63}")  # 조회 주소에 그대로 들어가므로 소문자·숫자·점·하이픈만
SEMVER = re.compile(r"(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)")  # SemVer 2.0의 MAJOR.MINOR.PATCH(앞자리 0 금지)
PATH = re.compile(r"/v1/agents/([^/]+)(?:/versions/([^/]+))?")
VERSIONS = re.compile(r"/v1/agents/([^/]+)/versions")
PACKAGE = re.compile(r"/v1/packages/([^/]+)/([^/]+)(/archive)?")
EVALUATIONS = re.compile(r"/v1/agents/([^/]+)/versions/([^/]+)/evaluations")

SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_packages (
    name       text NOT NULL,
    version    text NOT NULL,
    digest     text NOT NULL,
    manifest   jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (name, version)
);
CREATE TABLE IF NOT EXISTS agent_cards (
    name       text NOT NULL,
    version    text NOT NULL,
    card       jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (name, version)
);
CREATE TABLE IF NOT EXISTS agent_evaluations (
    name          text NOT NULL,
    version       text NOT NULL,
    evaluation_id text NOT NULL,
    record        jsonb NOT NULL,
    created_at    timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (name, version, evaluation_id),
    FOREIGN KEY (name, version) REFERENCES agent_cards (name, version)
);
"""


# 메시지에서 비어 있는 필수 필드의 경로(예: skills[0].tags)를 찾는다. 없으면 None.
# 필수 여부는 A2A 사양의 proto 정의에 붙은 google.api.field_behavior = REQUIRED 표시를 그대로 읽는다.
def missing_required(message, prefix=""):
    for field in message.DESCRIPTOR.fields:
        path = prefix + field.json_name
        value = getattr(message, field.name)
        if field_behavior_pb2.REQUIRED in field.GetOptions().Extensions[field_behavior_pb2.field_behavior]:
            present = len(value) > 0 if field.is_repeated else (
                message.HasField(field.name) if field.has_presence else value != field.default_value)
            if not present:
                return path
        # 안쪽 메시지의 필수 필드도 본다: 목록이면 항목마다, map이면 값마다, 하나짜리면 채워져 있을 때만.
        if field.message_type is None:
            continue
        if field.message_type.GetOptions().map_entry:
            if field.message_type.fields_by_name["value"].message_type is None:  # 값이 문자열 같은 단순 값인 map
                continue
            children = [(f"{path}.{k}", v) for k, v in value.items()]
        elif field.is_repeated:
            children = [(f"{path}[{i}]", item) for i, item in enumerate(value)]
        else:
            children = [(path, value)] if message.HasField(field.name) else []
        for child_path, child in children:
            found = missing_required(child, child_path + ".")
            if found:
                return found
    return None


# Agent Card 하나를 검사하고, A2A 1.0의 JSON 표기(camelCase, 기본값 생략)로 맞춘 카드를 돌려준다.
# 맞지 않으면 422 VALIDATION_ERROR이고 detail에 이유를 적는다.
def validate_card(card):
    try:
        message = ParseDict(card, AgentCard())
    except ParseError:
        raise ref.Fault(422, "VALIDATION_ERROR", "Agent Card does not match A2A 1.0") from None
    missing = missing_required(message)
    if missing:
        raise ref.Fault(422, "VALIDATION_ERROR", "Agent Card is missing required field: " + missing)
    if not SEMVER.fullmatch(message.version):
        raise ref.Fault(422, "VALIDATION_ERROR", "Agent Card version must be SemVer MAJOR.MINOR.PATCH")
    if not NAME.fullmatch(message.name):
        raise ref.Fault(422, "VALIDATION_ERROR", "Agent name must match ^" + NAME.pattern + "$")
    return MessageToDict(message)


# 버전 목록 중 최신(SemVer 순서). 문자열 순서로 고르면 1.9.0이 1.10.0보다 뒤가 된다.
def latest(versions):
    return max(versions, key=lambda v: tuple(int(part) for part in v.split(".")))


class Registry:
    """agent_cards 표 하나에 (이름, 버전)마다 카드 한 줄. 줄은 쌓이기만 하고 바뀌지 않는다."""

    def __init__(self, url):
        self.url = url
        with self.connect() as conn:
            conn.execute(SCHEMA)

    # 호출마다 새 연결을 연다(autocommit). shortcut: 연결 풀이 없다. effect ledger와 같다.
    def connect(self):
        return psycopg.connect(self.url, autocommit=True, connect_timeout=5)

    # 검사를 통과한 카드를 새 줄로 넣는다. 같은 이름·버전이 이미 있으면 넣지 않고 False.
    # ON CONFLICT DO NOTHING 한 문장이라 동시에 같은 버전을 등록해도 하나만 들어간다.
    def register(self, card):
        with self.connect() as conn:
            return conn.execute("INSERT INTO agent_cards (name, version, card) VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
                                (card["name"], card["version"], Jsonb(card))).rowcount == 1

    # 카드 하나를 읽는다. version이 없으면 최신 버전. 없으면 None.
    def get(self, name, version=None):
        with self.connect() as conn:
            rows = dict(conn.execute("SELECT version, card FROM agent_cards WHERE name = %s", (name,)).fetchall())
        if not rows:
            return None
        return rows.get(version or latest(rows))

    # 그 Agent의 모든 버전 카드(SemVer 순서). 없으면 빈 목록.
    def versions(self, name):
        with self.connect() as conn:
            rows = conn.execute("SELECT version, card FROM agent_cards WHERE name = %s", (name,)).fetchall()
        return [card for _, card in sorted(rows, key=lambda row: tuple(int(p) for p in row[0].split(".")))]

    # 올라온 패키지의 digest와 Manifest를 기록한다(Runtime·정문 API가 읽는다).
    def add_package(self, name, version, digest, manifest):
        with self.connect() as conn:
            conn.execute("INSERT INTO agent_packages (name, version, digest, manifest) VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING",
                         (name, version, digest, Jsonb(manifest)))

    def package(self, name, version):
        with self.connect() as conn:
            row = conn.execute("SELECT digest, manifest FROM agent_packages WHERE name = %s AND version = %s",
                               (name, version)).fetchone()
        return {"agentId": name, "version": version, "digest": row[0], "manifest": row[1]} if row else None

    # 평가 결과 한 건을 그 버전에 붙여 넣는다. 같은 evaluationId가 이미 있으면 넣지 않고 False.
    def add_evaluation(self, name, version, record):
        with self.connect() as conn:
            return conn.execute("INSERT INTO agent_evaluations (name, version, evaluation_id, record) VALUES (%s, %s, %s, %s)"
                                " ON CONFLICT DO NOTHING", (name, version, record["evaluationId"], Jsonb(record))).rowcount == 1

    # 그 버전의 평가 결과 목록(저장한 순서).
    def evaluations(self, name, version):
        with self.connect() as conn:
            rows = conn.execute("SELECT record FROM agent_evaluations WHERE name = %s AND version = %s ORDER BY created_at",
                                (name, version)).fetchall()
        return [record for (record,) in rows]


# HTTP 서버를 만든다. port 0이면 OS가 빈 포트를 골라 준다.
# packages_dir가 있으면 Agent 패키지를 받는다(POST /v1/packages). 패키지가 요청해도 되는 도구는
# Agent Gateway 도구 경로의 도구 등록 목록(GET <tool_route_url>/v1/tools)이다.
def make_server(database_url, port=0, packages_dir=None, tool_route_url=None):
    registry = Registry(database_url)
    store = package.PackageStore(packages_dir) if packages_dir else None

    # 도구 경로에 지금 등록된 도구 이름들. 닿지 않으면 검사할 수 없으므로 503(받지 않는다).
    def known_tools():
        if not tool_route_url:
            return set()
        try:
            status, _, tools = call_json("GET", tool_route_url.rstrip("/") + "/v1/tools", timeout=2)
        except (TimeoutError, ConnectionError):
            status = None
        if status != 200:
            raise ref.Fault(503, "UPSTREAM_UNAVAILABLE", "Tool registry unreachable")
        return {t["toolId"] for t in tools}

    class Handler(JsonHandler):
        # 받은 traceparent를 성공 응답 헤더에 돌려주고, 오류면 Problem Details(RFC 9457)에 trace id를 담는다.
        def reply(self, status, card):
            trace = self.headers.get("traceparent")
            self.send_json(status, card, headers={"traceparent": trace} if trace else None)

        def fail(self, exc):
            self.send_json(exc.status, exc.problem(self.headers.get("traceparent")), "application/problem+json")

        # GET: 기동 확인, 최신 버전 조회, 특정 버전 조회.
        def do_GET(self):
            if self.path == "/health/ready":
                self.send_json(200, {"status": "ok"})
                return
            if match := VERSIONS.fullmatch(self.path):
                cards = registry.versions(match[1])
                if cards:
                    self.reply(200, cards)
                else:
                    self.fail(ref.Fault(404, "NOT_FOUND", "Agent not found"))
                return
            if store and (match := PACKAGE.fullmatch(self.path)):
                self.get_package(*match.groups())
                return
            if match := EVALUATIONS.fullmatch(self.path):
                if registry.get(*match.groups()) is None:
                    self.fail(ref.Fault(404, "NOT_FOUND", "Agent version not found"))
                else:
                    self.reply(200, registry.evaluations(*match.groups()))
                return
            match = PATH.fullmatch(self.path)
            card = registry.get(*match.groups()) if match else None
            if card is None:
                self.fail(ref.Fault(404, "NOT_FOUND", "Agent not found"))
            else:
                self.reply(200, card)

        # POST /v1/agents: 카드를 검사하고 새 줄로 등록한다. POST …/evaluations: 그 버전에 평가 결과를 붙인다.
        def do_POST(self):
            try:
                if match := EVALUATIONS.fullmatch(self.path):
                    self.post_evaluation(*match.groups())
                    return
                if self.path == "/v1/packages" and store:
                    self.post_package()
                    return
                if self.path != "/v1/agents":
                    raise ref.Fault(404, "NOT_FOUND", "Unknown path")
                card = validate_card(self.read_json())
                if not registry.register(card):
                    raise ref.Fault(409, "CONFLICT", "Agent version already registered")
                self.reply(201, card)
            except ref.Fault as exc:
                self.fail(exc)
            except TooLarge:
                self.fail(package.fault("Package is too large"))
            except (ValueError, TypeError):
                self.fail(ref.Fault(400, "VALIDATION_ERROR", "Malformed request"))

        # Agent 패키지 받기: 검사 → 같은 버전이 없으면 패키지 저장소에 넣고 → Agent Card를 새 줄로 등록 → 201 {agentId, version, digest}.
        # 검사에 걸리면 422이고 아무것도 남기지 않는다. 같은 버전이 이미 있으면 409(덮어쓰기 금지).
        # shortcut: 저장소와 DB를 한 트랜잭션으로 묶지 않는다. 넣은 뒤 등록이 실패하면 zip만 남고, 그 버전은 다시 올릴 수 없다.
        def post_package(self):
            data = self.read_body(package.MAX_PACKED)
            found = package.inspect(data, known_tools())
            card = found["card"]
            if registry.get(card["name"], card["version"]) is not None or not store.put(card["name"], card["version"], data):
                raise ref.Fault(409, "CONFLICT", "Agent version already registered")
            registry.add_package(card["name"], card["version"], package.digest(data), found["manifest"])
            if not registry.register(card):
                raise ref.Fault(409, "CONFLICT", "Agent version already registered")
            self.reply(201, {"agentId": card["name"], "version": card["version"], "digest": package.digest(data)})

        # 올라온 패키지: 기록({agentId, version, digest, manifest}) 또는 /archive면 zip 그대로. 없으면 404.
        def get_package(self, name, version, archive):
            record = registry.package(name, version)
            data = store.get(name, version) if record else None
            if data is None:
                self.fail(ref.Fault(404, "NOT_FOUND", "Agent package not found"))
            elif not archive:
                self.reply(200, record)
            else:
                self.send_response(200)
                self.send_header("Content-Type", "application/zip")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        # 평가 결과 저장: 버전이 등록돼 있어야 하고(404), 결과가 계약 모양이고 그 버전의 결과여야 한다(422).
        def post_evaluation(self, name, version):
            record = self.read_json()
            if registry.get(name, version) is None:
                raise ref.Fault(404, "NOT_FOUND", "Agent version not found")
            ref.validate("evaluation", record)
            if record["agentVersion"] != version:
                raise ref.Fault(422, "VALIDATION_ERROR", "Evaluation agentVersion does not match the path")
            if not registry.add_evaluation(name, version, record):
                raise ref.Fault(409, "CONFLICT", "Evaluation already stored")
            self.reply(201, record)

    return serve(Handler, port)


# 단독 실행: 첫 줄에 포트 번호를 출력한다. stack.py가 이 줄을 읽어 주소를 안다.
if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--packages", help="Agent 패키지 저장소 폴더. 주면 POST /v1/packages를 받는다")
    parser.add_argument("--tool-route", help="도구 등록 목록을 읽을 Agent Gateway 도구 경로")
    args = parser.parse_args()
    if not os.environ.get(DATABASE_ENV):
        sys.exit(f"{DATABASE_ENV} is required")
    server = make_server(os.environ[DATABASE_ENV], args.port, args.packages, args.tool_route)
    print(server.server_address[1], flush=True)
    server.serve_forever()
