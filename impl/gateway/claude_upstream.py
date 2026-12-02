"""Claude upstream: Agent Gateway 모델 경로 뒤에서 가짜 모델 대신 실제 모델(Anthropic Messages API)을 부른다.

POST /v1/chat      {"messages": [...]} → {"content", "usage": {"inputTokens", "outputTokens"}}   가짜 모델과 같은 모양이다
GET  /health/ready 기동 확인

모델 경로(model_route.py)는 그대로다. stack.py가 --model claude일 때 가짜 모델 대신 이 서비스를 upstream으로 준다.
그래서 권한·Guardrails·재시도·circuit breaker·rate limit·감사 기록·span은 가짜 모델일 때와 똑같이 적용된다.

API 키: 공식 SDK(anthropic)가 환경 변수 ANTHROPIC_API_KEY(또는 ANTHROPIC_AUTH_TOKEN)에서 읽는다.
stack.py는 ANTHROPIC_* 환경 변수를 이 프로세스에만 넘긴다. Runtime·Agent·다른 서비스에는 없다.

상태 코드는 모델 경로의 재시도 규칙에 맞춘다: 다시 해 볼 만한 실패(연결 실패, 429, 5xx·529 과부하)는 503,
다시 해도 같은 실패(키 없음·틀림, 잘못된 요청)는 400. 오류 본문에는 SDK 원문을 넣지 않는다(오류 종류 이름만).
재시도는 모델 경로가 deadline 안에서 하므로 SDK 자체 재시도는 끈다(max_retries=0).
거절(stop_reason "refusal")은 오류가 아니라 답이다: 정해진 문구를 돌려준다.
shortcut: 스트리밍·도구 사용·대화 이력 없이 한 번에 한 답. 답 길이 상한(MAX_TOKENS)과 effort는 고정값이다.
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from common import JsonHandler, serve  # noqa: E402

MODEL = "claude-opus-5-5"
EFFORT = "low"  # low | medium | high | xhigh | max. 짧은 안내 답이라 low. 깊이가 필요하면 올린다(시간·비용이 는다)
MAX_TOKENS = 2048
REFUSED = "모델이 이 요청에는 답하지 않았습니다."


# 메시지들을 Claude에 보내고 (상태 코드, 본문)을 돌려준다. client는 anthropic.Anthropic(테스트에서는 가짜).
def reply(client, messages, model=MODEL):
    import anthropic
    try:
        response = client.messages.create(model=model, max_tokens=MAX_TOKENS, messages=messages,
                                          output_config={"effort": EFFORT})
    except anthropic.APIStatusError as exc:
        retry = exc.status_code == 429 or exc.status_code >= 500
        return (503 if retry else 400), {"error": type(exc).__name__}
    except anthropic.APIConnectionError as exc:  # APITimeoutError도 여기에 든다
        return 503, {"error": type(exc).__name__}
    usage = {"inputTokens": response.usage.input_tokens, "outputTokens": response.usage.output_tokens}
    if response.stop_reason == "refusal":
        return 200, {"content": REFUSED, "usage": usage}
    text = "\n".join(b.text for b in response.content if b.type == "text").strip()
    return 200, {"content": text or REFUSED, "usage": usage}


def make_server(client, port=0, model=MODEL):
    class Handler(JsonHandler):
        def do_GET(self):
            if self.path == "/health/ready":
                self.send_json(200, {"status": "ok"})
            else:
                self.send_json(404, {"error": "not found"})

        def do_POST(self):
            if self.path != "/v1/chat":
                self.send_json(404, {"error": "not found"})
                return
            try:
                messages = self.read_json()["messages"]
            except (ValueError, TypeError, KeyError):
                self.send_json(400, {"error": "malformed request"})
                return
            self.send_json(*reply(client, messages, model))

    return serve(Handler, port)


# 단독 실행: 첫 줄에 포트 번호를 출력한다. stack.py가 이 줄을 읽어 주소를 안다.
if __name__ == "__main__":
    import anthropic
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--model", default=MODEL)
    parser.add_argument("--timeout-s", type=float, default=120.0)
    args = parser.parse_args()
    if not (os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN")):
        sys.exit("ANTHROPIC_API_KEY is required")
    server = make_server(anthropic.Anthropic(max_retries=0, timeout=args.timeout_s), args.port, args.model)
    print(server.server_address[1], flush=True)
    server.serve_forever()
