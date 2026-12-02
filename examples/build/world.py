"""플랫폼 바깥의 ERP와 모델을 흉내 낸 가짜 구현(fake). 모든 단계가 같은 world를 씁니다."""
ERP_PASSWORD = "erp-s3cret"
INVOICES = {"INV-2026-001": {"vendor": "한빛상사", "amount": 1250000, "due": "2026-12-31"}}
model_calls = 0


def erp_read(password, invoice_id):
    if password != ERP_PASSWORD:
        raise PermissionError("ERP 로그인 실패")
    return INVOICES[invoice_id]


def model(prompt):
    global model_calls
    model_calls += 1
    return "요약: " + prompt
