"""make push-demo: 개발자가 자기 저장소의 Agent를 플랫폼에 올리는 흐름을 로컬 스택에서 한 번에 보여 준다.

예제 Agent(examples/agents/ai-coach-guide)를 그대로 쓴다. 단계마다 무엇을 했고 플랫폼이 어떻게 답했는지 한 줄씩 출력한다.
  1. 개발자 토큰 받기(agents.publish scope)
  2. agentctl push → 201, digest
  3. Registry에 그 버전의 Agent Card가 생겼는지
  4. 같은 버전 다시 push → 409 (덮어쓰기 금지)
  5. 비밀값이 든 복사본 push → 422 (검사에 걸림, 등록 안 됨)
  6. 정문 API로 호출: Runtime이 패키지 저장소에서 받아 별도 프로세스로 띄워 답한다
  7. 그동안 플랫폼 서비스는 하나도 재시작하지 않았다
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

IMPL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(IMPL))
from common import call_json, load_ref  # noqa: E402
from identity import client  # noqa: E402
from stack import Stack  # noqa: E402

EXAMPLE = IMPL.parent / "examples" / "agents" / "ai-coach-guide"


def push(stack, agent_dir, token):
    cmd = [sys.executable, str(IMPL / "factory" / "agentctl.py"), "push", str(agent_dir),
           "--platform", stack.urls["platform-api"], "--token", token]
    return json.loads(subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", timeout=30).stdout)


def invoke(stack, token, question):
    body = {**load_ref().load("invocation"), "input": {"type": "message", "content": question}}
    url = stack.urls["platform-api"] + "/v1/agents/ai-coach-guide/invocations"
    return call_json("POST", url, body, {"Authorization": "Bearer " + token, "Idempotency-Key": uuid.uuid4().hex}, timeout=15)


def show(step, what, status, detail):
    detail = " ".join(str(detail).split())  # 여러 줄이면 한 줄로
    print(f"{step}. {what:<34} {status}  {detail[:140]}")


def main():
    with Stack() as stack, tempfile.TemporaryDirectory() as tmp:
        pids = {name: proc.pid for name, proc in stack.procs.items()}
        token = client.user_token(stack.urls["idp"], "user-developer")
        show(1, "개발자 토큰(agents.publish)", "OK ", "user-developer")
        out = push(stack, EXAMPLE, token)
        show(2, "agentctl push", out["status"], json.dumps(out["body"], ensure_ascii=False))
        status, _, card = call_json("GET", stack.urls["agent-registry"] + "/v1/agents/ai-coach-guide/versions/1.0.0")
        show(3, "Registry에 Agent Card", status, card.get("description", "") if status == 200 else card)
        out = push(stack, EXAMPLE, token)
        show(4, "같은 버전 다시 push", out["status"], out["body"].get("detail"))
        leaky = Path(tmp) / "ai-coach-guide"
        shutil.copytree(EXAMPLE, leaky)
        (leaky / "config.py").write_text('API_KEY = "sk-ant-api03-' + "x" * 40 + '"\n', encoding="utf-8")
        for f in ("agent-manifest.json", "agent-card.json"):
            (leaky / f).write_text((leaky / f).read_text(encoding="utf-8").replace('"1.0.0"', '"1.0.1"'), encoding="utf-8")
        out = push(stack, leaky, token)
        show(5, "비밀값이 든 1.0.1 push", out["status"], out["body"].get("detail"))
        status, _, body = invoke(stack, client.user_token(stack.urls["idp"], "user-demo"), "AI코치는 뭐 하는 서비스야?")
        show(6, "정문 API로 호출", status, (body.get("output") or {}).get("content") or body.get("detail"))
        same = pids == {name: proc.pid for name, proc in stack.procs.items()}
        show(7, "플랫폼 재시작 없음", "OK " if same else "NO ", f"서비스 {len(pids)}개 프로세스 id 그대로" if same else "재시작됨")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
