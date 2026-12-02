"""AI코치 가이드 Agent(ai-coach-guide): 사내 프로젝트 AI코치에 대한 질문에 답하는 챗봇.

플랫폼 모듈을 import 하지 않는다. Runtime이 넘겨 주는 ctx로만 모델(ctx.generate)과 도구(ctx.call_tool)를 부른다.
모델 API 키는 Agent가 갖지 않는다. 모든 호출은 Agent Gateway를 거친다.

지시문은 같은 폴더의 instructions.md다. settings/with_settings를 갖춰서 Agent Tuning이 지시문만 바꾼 후보를 만들 수 있다.
"""
from pathlib import Path

INSTRUCTION = (Path(__file__).resolve().parent / "instructions.md").read_text(encoding="utf-8").strip()


class AiCoachGuide:
    def __init__(self, instruction=INSTRUCTION):
        self.instruction = instruction

    @property
    def settings(self):
        return {"instruction": self.instruction}

    def with_settings(self, settings):
        return AiCoachGuide(settings["instruction"])

    # 자료 검색(kb-search: 이 Agent의 knowledge/ 자료만 찾는다) → 찾은 자료와 질문을 모델에 보내 답을 받는다.
    def handle(self, ctx, message):
        question = message["content"]
        found = ctx.call_tool("kb-search", "1.0.0", {"query": question})
        answer = ctx.generate(f"{self.instruction}\n\n자료:\n{found}\n\n질문: {question}")
        return {"type": "message", "content": answer}


def create():
    return AiCoachGuide()
