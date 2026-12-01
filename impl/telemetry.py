"""OpenTelemetry 설정과 span 도우미. 서비스마다 OTel SDK로 span을 만들어 OTLP/HTTP로 로컬 수집기(impl/observability/collector.py)에 보낸다.

환경 변수 IMPL_OTLP_ENDPOINT(수집기 주소)가 있을 때만 내보낸다. 없으면 OTel API의 기본(아무것도 하지 않는) tracer라서
테스트 안에서 서비스를 바로 띄워도 그대로 돈다.

span 부모는 받은 요청의 traceparent 헤더(W3C Trace Context)다. 다른 서비스를 부를 때는 지금 span을 traceparent 헤더로 넘긴다
(outgoing_traceparent). 본문의 traceparent(계약 필드, 감사 기록·Task에 남는 값)는 바꾸지 않는다. 같은 trace id라서
서비스마다 감사 기록을 trace id로 모으는 방식도 그대로다.

이름과 속성은 OpenTelemetry GenAI 시맨틱 규약(시맨틱 규약 1.44.0, opentelemetry-semantic-conventions 0.66b2)을 따른다:
invoke_agent {Agent}, execute_tool {도구}, chat {모델}, 속성 gen_ai.operation.name·gen_ai.provider.name·gen_ai.agent.name 등.
"""
from __future__ import annotations

import os
from contextlib import contextmanager

from opentelemetry import trace
from opentelemetry.semconv._incubating.attributes import gen_ai_attributes as gen_ai
from opentelemetry.trace import SpanKind, StatusCode
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

OTLP_ENV = "IMPL_OTLP_ENDPOINT"  # 로컬 수집기 주소(예: http://127.0.0.1:5xxxx). stack.py가 서비스마다 넘긴다
PROPAGATOR = TraceContextTextMapPropagator()
GEN_AI = gen_ai  # 속성 이름 상수(gen_ai.operation.name 등)를 서비스 코드에서 같은 이름으로 쓰게 다시 내보낸다
tracer = trace.get_tracer("agent-platform-impl")


# 서비스 시작 때 한 번: service.name을 붙인 TracerProvider를 만들고, 끝난 span을 모아(배치) 수집기로 보낸다.
# 배치로 보내서 요청 응답 시간에 내보내기 시간이 더해지지 않는다. 수집기 주소가 없으면 아무것도 하지 않는다.
def setup(service_name):
    endpoint = os.environ.get(OTLP_ENV)
    if not endpoint:
        return
    import requests
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor
    session = requests.Session()
    session.trust_env = False  # 수집기는 내부 주소다. 프록시 환경 변수를 쓰지 않는다
    provider = TracerProvider(resource=Resource.create({"service.name": service_name}))
    exporter = OTLPSpanExporter(endpoint=endpoint.rstrip("/") + "/v1/traces", timeout=2, session=session)
    provider.add_span_processor(BatchSpanProcessor(exporter, schedule_delay_millis=100))
    trace.set_tracer_provider(provider)


# 받은 traceparent로 부모 context를 만든다. 형식이 틀리거나 없으면 None(새 trace의 root가 된다).
def parent_of(traceparent):
    return PROPAGATOR.extract({"traceparent": traceparent}) if traceparent else None


# 지금 span을 가리키는 traceparent. 활성 span이 없으면 받은 값(fallback)을 그대로 돌려준다.
def outgoing_traceparent(fallback=None):
    carrier = {}
    PROPAGATOR.inject(carrier)
    return carrier.get("traceparent", fallback)


# 지금 span에 오류를 표시한다: error.type = 오류 코드, 상태 ERROR. 예외를 잡아 응답으로 바꾸는 곳(예: 정문 API의 fail)에서 부른다.
def mark_error(code):
    current = trace.get_current_span()
    current.set_attribute("error.type", code)
    current.set_status(StatusCode.ERROR)


# span 하나를 열고 그 안을 지금 span으로 둔다. 안에서 Fault(status, code)가 나면 error.type에 오류 코드를 남기고
# span 상태를 ERROR로 한 뒤 다시 던진다. 오류 설명(detail)이나 요청 내용은 span에 넣지 않는다.
@contextmanager
def span(name, traceparent=None, kind=SpanKind.INTERNAL, attributes=None):
    with tracer.start_as_current_span(name, context=parent_of(traceparent), kind=kind, attributes=attributes,
                                      record_exception=False, set_status_on_exception=False) as current:
        try:
            yield current
        except Exception as exc:
            current.set_attribute("error.type", getattr(exc, "code", type(exc).__qualname__))
            current.set_status(StatusCode.ERROR)
            raise
