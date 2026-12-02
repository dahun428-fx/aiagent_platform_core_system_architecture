"""make live: 실제 모델(Claude)로 로컬 스택을 띄우고, 예제 Agent(ai-coach-guide)를 push한 뒤 질문 하나에 답을 받는다.

가짜 모델 대신 Agent Gateway 모델 경로 뒤에 Claude upstream(gateway/claude_upstream.py)이 선다. 나머지(권한, Guardrails,
kb-search, 감사 기록, trace)는 make push-demo와 같다. ANTHROPIC_API_KEY가 필요하고, 호출마다 요금이 든다. CI는 이 명령을 부르지 않는다.
  1. 개발자 토큰 → agentctl push
  2. 정문 API로 질문 → 답
"""
from __future__ import annotations

import json
import os
import sys
import uuid
from pathlib import Path

IMPL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(IMPL))
sys.path.insert(0, str(IMPL / "demo"))
from common import call_json, load_ref  # noqa: E402
from identity import client  # noqa: E402
from push_demo import EXAMPLE, push  # noqa: E402
from stack import Stack  # noqa: E402

QUESTION = "AI코치는 뭐 하는 서비스야?"
TIMEOUT_MS = 60000  # 실제 모델은 수 초에서 수십 초 걸린다


def main(question):
    if not (os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN")):
        print("ANTHROPIC_API_KEY가 없습니다. 키를 환경 변수로 주고 다시 실행하세요: ANTHROPIC_API_KEY=... make live")
        return 2
    with Stack(model="claude") as stack:
        out = push(stack, EXAMPLE, client.user_token(stack.urls["idp"], "user-developer"))
        print(f"1. agentctl push      {out['status']}  {json.dumps(out['body'], ensure_ascii=False)}")
        body = {**load_ref().load("invocation"), "input": {"type": "message", "content": question}}
        body["execution"] = {**body["execution"], "timeoutMs": TIMEOUT_MS}
        status, _, result = call_json("POST", stack.urls["platform-api"] + "/v1/agents/ai-coach-guide/invocations", body,
                                      {"Authorization": "Bearer " + client.user_token(stack.urls["idp"], "user-demo"),
                                       "Idempotency-Key": uuid.uuid4().hex}, timeout=TIMEOUT_MS / 1000 + 5)
        print(f"2. 질문               {question}")
        print(f"   답 ({status})")
        print((result.get("output") or {}).get("content") or result.get("detail"))
    return 0 if status == 200 else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1] if len(sys.argv) > 1 and sys.argv[1].strip() else QUESTION))
