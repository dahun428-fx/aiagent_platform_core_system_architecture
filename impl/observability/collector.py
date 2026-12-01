"""로컬 trace 수집기: 서비스들이 OTel SDK로 보낸 span을 OTLP/HTTP로 받아 메모리에 모으고, trace id로 돌려준다.

POST /v1/traces           OTLP/HTTP (application/x-protobuf, ExportTraceServiceRequest). OTel Collector의 OTLP 수신기와 같은 경로·형식
GET  /v1/traces/<traceId> {"traceId", "spans": [{spanId, parentSpanId, name, kind, service, attributes, status, start, end}]}
                          시작 시각 순. 없으면 404
GET  /health/ready        기동 확인

받는 쪽이 OTLP 표준이라 서비스 코드는 그대로 두고 이 수집기를 OTel Collector + Jaeger·Langfuse 같은 백엔드로 바꿀 수 있다.
shortcut: span을 메모리에만 두고 지우지 않는다(로컬 확인용). 실제는 Collector가 저장소로 내보낸다.
"""
from __future__ import annotations

import argparse
import re
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from google.protobuf.message import DecodeError  # noqa: E402
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (ExportTraceServiceRequest,  # noqa: E402
                                                                        ExportTraceServiceResponse)

from common import MAX_BODY, JsonHandler, load_ref, serve  # noqa: E402

ref = load_ref()
TRACE_PATH = re.compile(r"/v1/traces/([0-9a-f]{32})")
MAX_OTLP_BODY = 16 * MAX_BODY  # span 묶음은 일반 요청보다 클 수 있다(1MB)
KINDS = {0: "UNSPECIFIED", 1: "INTERNAL", 2: "SERVER", 3: "CLIENT", 4: "PRODUCER", 5: "CONSUMER"}
STATUSES = {0: "UNSET", 1: "OK", 2: "ERROR"}


# OTLP AnyValue를 파이썬 값으로 바꾼다(문자열, 불, 정수, 실수, 배열).
def any_value(value):
    kind = value.WhichOneof("value")
    if kind == "array_value":
        return [any_value(v) for v in value.array_value.values]
    return getattr(value, kind) if kind else None


# ExportTraceServiceRequest 하나를 span 사전 목록으로 푼다. service는 resource의 service.name이다.
def flatten(request):
    spans = []
    for resource_spans in request.resource_spans:
        resource = {a.key: any_value(a.value) for a in resource_spans.resource.attributes}
        for scope_spans in resource_spans.scope_spans:
            for s in scope_spans.spans:
                spans.append({"traceId": s.trace_id.hex(), "spanId": s.span_id.hex(),
                              "parentSpanId": s.parent_span_id.hex() or None, "name": s.name,
                              "kind": KINDS.get(s.kind, "UNSPECIFIED"), "service": resource.get("service.name"),
                              "scope": scope_spans.scope.name,
                              "attributes": {a.key: any_value(a.value) for a in s.attributes},
                              "status": STATUSES.get(s.status.code, "UNSET"),
                              "start": s.start_time_unix_nano, "end": s.end_time_unix_nano})
    return spans


# HTTP 서버를 만든다. port 0이면 OS가 빈 포트를 골라 준다.
def make_server(port=0):
    traces, lock = {}, threading.Lock()  # trace id → span 목록

    class Handler(JsonHandler):
        # GET: 기동 확인, trace 하나 조회
        def do_GET(self):
            if self.path == "/health/ready":
                self.send_json(200, {"status": "ok"})
            elif match := TRACE_PATH.fullmatch(self.path):
                with lock:
                    spans = sorted(traces.get(match[1], []), key=lambda s: s["start"])
                if spans:
                    self.send_json(200, {"traceId": match[1], "spans": spans})
                else:
                    self.send_json(404, ref.Fault(404, "NOT_FOUND", "Trace not found").problem(), "application/problem+json")
            else:
                self.send_json(404, ref.Fault(404, "NOT_FOUND", "Unknown path").problem(), "application/problem+json")

        # POST /v1/traces: OTLP protobuf를 풀어 trace별로 모으고, 빈 ExportTraceServiceResponse로 답한다.
        def do_POST(self):
            if self.path != "/v1/traces":
                self.send_json(404, ref.Fault(404, "NOT_FOUND", "Unknown path").problem(), "application/problem+json")
                return
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if size <= 0 or size > MAX_OTLP_BODY:
                    raise ValueError("invalid body size")
                request = ExportTraceServiceRequest()
                request.ParseFromString(self.rfile.read(size))
                spans = flatten(request)
            except (ValueError, DecodeError):
                self.send_json(400, ref.Fault(400, "VALIDATION_ERROR", "Body is not an OTLP trace export").problem(),
                               "application/problem+json")
                return
            with lock:
                for s in spans:
                    traces.setdefault(s["traceId"], []).append(s)
            raw = ExportTraceServiceResponse().SerializeToString()
            self.send_response(200)
            self.send_header("Content-Type", "application/x-protobuf")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    return serve(Handler, port)


# 단독 실행: 첫 줄에 포트 번호를 출력한다. stack.py가 이 줄을 읽어 주소를 안다.
if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=0)
    args = parser.parse_args()
    server = make_server(args.port)
    print(server.server_address[1], flush=True)
    server.serve_forever()
