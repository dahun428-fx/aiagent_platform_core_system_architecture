"""청구서 요약 Agent(invoice-summary): 관통 시나리오의 Agent. 받은 청구서 내용을 모델로 요약한다.

내용에 청구서 번호(INV-YYYY-NNN)가 있으면 먼저 청구서 조회 도구(invoice-lookup, MCP 서버)로 지급 상태까지 담긴 기록을 받아
그 기록을 요약한다. 도구는 플랫폼(Runtime → Agent Gateway 도구 경로)을 거쳐 부르고, 위임 토큰은 Runtime이 대신 받는다.
"""
import re

INVOICE_ID = re.compile(r"INV-\d{4}-\d{3}")


class InvoiceSummary:
    # 청구서 번호가 있으면 도구로 기록을 조회하고, 그 기록(없으면 받은 내용)을 모델 경로로 보내 요약을 받아 돌려준다.
    def handle(self, ctx, message):
        content = message["content"]
        match = INVOICE_ID.search(content)
        if match:
            content = ctx.call_tool("invoice-lookup", "1.0.0", {"query": match[0]})
        summary = ctx.generate("Summarize invoice: " + content)
        return {"type": "message", "content": summary}


def create():
    return InvoiceSummary()
