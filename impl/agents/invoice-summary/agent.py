"""청구서 요약 Agent(invoice-summary): 관통 시나리오의 Agent. 받은 청구서 내용을 모델로 요약한다.

스켈레톤 단계라 도구 없이 모델 한 번만 부른다. K5에서 청구서 조회 도구(MCP)를 붙인다.
"""


class InvoiceSummary:
    # 청구서 내용을 모델 경로로 보내 요약을 받아 돌려준다.
    def handle(self, ctx, message):
        summary = ctx.generate("Summarize invoice: " + message["content"])
        return {"type": "message", "content": summary}


def create():
    return InvoiceSummary()
