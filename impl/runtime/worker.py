"""Agent 프로세스: Runtime이 올라온 Agent 하나(버전 하나)마다 띄우는 자식 프로세스. 작업 폴더 = 풀어 둔 패키지.

Runtime과는 표준 입출력의 JSON 한 줄씩으로만 이야기한다. Agent 코드가 print 해도 통신이 깨지지 않게, Agent에게는 표준 출력 대신
표준 오류를 보여 준다. 모델·도구는 ctx로 부르면 이 프로세스가 Runtime에 부탁하고(Runtime이 Gateway를 거쳐 부른다) 답을 받는다.
그래서 이 프로세스에는 내부 서명 키도, DB 주소도, 모델 API 키도 필요 없다(Runtime이 환경 변수를 넘기지 않는다).

Runtime → 이 프로세스   {"op": "handle", "message": {...}, "settings": {...} 또는 null}
                        {"op": "reply", "value": ...} / {"op": "fault"}            (ctx 부탁에 대한 답)
이 프로세스 → Runtime   {"op": "ready", "settings": {...} 또는 null}              (불러오기 끝)
                        {"op": "generate", "prompt": "..."}
                        {"op": "call_tool", "tool": "...", "version": "...", "arguments": {...}}
                        {"op": "log", "event": "...", "fields": {...}}             (답 없음)
                        {"op": "result", "value": {...}} / {"op": "error"}
"""
import json
import sys
from pathlib import Path

# -I는 PYTHON* 환경 변수(PYTHONIOENCODING 포함)를 무시한다. Windows 파이프의 기본 인코딩은 로캘(cp1252 등)이라
# 한국어가 든 메시지에서 깨지므로, 통신 스트림을 직접 UTF-8로 맞춘다(Runtime 쪽도 UTF-8로 읽고 쓴다).
for stream in (sys.stdin, sys.stdout, sys.stderr):
    stream.reconfigure(encoding="utf-8")
PROTOCOL_OUT, PROTOCOL_IN = sys.stdout, sys.stdin
sys.stdout = sys.stderr  # Agent의 print는 표준 오류로

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # -I로 실행되므로 impl/을 직접 더한다
from common import load_ref  # noqa: E402


class ContextFault(Exception):
    """Runtime이 ctx 부탁을 거절했다(정책 거부, upstream 실패). 상태·이유는 Runtime이 갖고 있다."""


def send(message):
    PROTOCOL_OUT.write(json.dumps(message, ensure_ascii=False) + "\n")
    PROTOCOL_OUT.flush()


def ask(message):
    send(message)
    reply = json.loads(PROTOCOL_IN.readline())
    if reply["op"] != "reply":
        raise ContextFault()
    return reply["value"]


class Context:
    def generate(self, prompt):
        return ask({"op": "generate", "prompt": prompt})

    def call_tool(self, tool, version, arguments):
        return ask({"op": "call_tool", "tool": tool, "version": version, "arguments": arguments})

    def log(self, event, fields):
        send({"op": "log", "event": event, "fields": fields})


def main():
    adapter = load_ref().load_agent(Path.cwd())["adapter"]
    send({"op": "ready", "settings": getattr(adapter, "settings", None)})
    for line in PROTOCOL_IN:
        request = json.loads(line)
        agent = adapter
        if request.get("settings") is not None and hasattr(adapter, "with_settings"):
            agent = adapter.with_settings(request["settings"])
        try:
            send({"op": "result", "value": agent.handle(Context(), request["message"])})
        except Exception:  # Agent 코드의 실패. 내용은 Runtime에 넘기지 않는다
            send({"op": "error"})


if __name__ == "__main__":
    main()
