"""청구서 요약 Agent(invoice-summary): 관통 시나리오의 Agent. 받은 청구서 내용을 모델로 요약한다.

내용에 청구서 번호(INV-YYYY-NNN)가 있으면 먼저 청구서 조회 도구(invoice-lookup, MCP 서버)로 지급 상태까지 담긴 기록을 받아
그 기록을 요약한다. 도구는 플랫폼(Runtime → Agent Gateway 도구 경로)을 거쳐 부르고, 위임 토큰은 Runtime이 대신 받는다.

모델에 보내는 지시문(instruction)이 요약에 담을 필드를 정한다. v1 지시문은 Agent Card가 약속한 지급 기한을 빠뜨렸다.
K8 평가가 이 빠짐을 실패로 분류하고, K9 튜닝이 지시문을 고친 v2 후보를 만든다.

튜닝할 수 있는 Agent의 약속: settings(지금 설정, 문자열 값 사전)와 with_settings(설정을 바꾼 새 Agent)를 갖는다.
Runtime은 이 둘로 같은 코드의 다른 버전(후보)을 배포한다.
"""
import re

INVOICE_ID = re.compile(r"INV-\d{4}-\d{3}")
INSTRUCTION = "Summarize the invoice.\nFields: 거래처, 합계, 지급 상태"  # v1 지시문


class InvoiceSummary:
    def __init__(self, instruction=INSTRUCTION):
        self.instruction = instruction

    # 지금 설정. 튜닝이 바꿀 수 있는 것은 지시문 하나다.
    @property
    def settings(self):
        return {"instruction": self.instruction}

    # 설정을 바꾼 새 Agent(자기 자신은 그대로 둔다. 같은 Runtime에서 v1과 후보가 함께 돈다).
    def with_settings(self, settings):
        return InvoiceSummary(settings["instruction"])

    # 청구서 번호가 있으면 도구로 기록을 조회하고, 그 기록(없으면 받은 내용)을 모델 경로로 보내 요약을 받아 돌려준다.
    def handle(self, ctx, message):
        content = message["content"]
        match = INVOICE_ID.search(content)
        if match:
            content = ctx.call_tool("invoice-lookup", "1.0.0", {"query": match[0]})
        summary = ctx.generate(self.instruction + "\n" + content)
        return {"type": "message", "content": summary}


def create():
    return InvoiceSummary()
