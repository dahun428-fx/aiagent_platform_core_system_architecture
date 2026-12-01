"""K1 Agent Factory Registry: 등록 레코드는 A2A 1.0 Agent Card 그대로이고, 버전은 SemVer이며, 새 버전은 새 행이다.

HTTP로 등록·조회하는 흐름은 scenarios.json의 registry-* 시나리오가 실제 스택에서 확인한다.
여기서는 스택 없이 카드 검사와 최신 버전 고르기만 빠르게 본다.
"""
import copy
import json
import sys
import unittest
from pathlib import Path

IMPL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(IMPL))

from common import load_ref  # noqa: E402

CARD = json.loads((IMPL / "factory" / "invoice-summary.card.json").read_text(encoding="utf-8"))
# A2A 1.0 사양에서 Agent Card의 필수 필드
REQUIRED = ["name", "description", "supportedInterfaces", "version", "capabilities", "defaultInputModes",
            "defaultOutputModes", "skills"]


class CardValidationTests(unittest.TestCase):
    # 검사에 걸린 오류는 422 VALIDATION_ERROR이고 detail이 이유를 말한다.
    def assertRejected(self, card, detail):
        from factory import registry
        with self.assertRaises(load_ref().Fault) as caught:
            registry.validate_card(card)
        self.assertEqual((caught.exception.status, caught.exception.code, caught.exception.detail),
                         (422, "VALIDATION_ERROR", detail))

    # 관통 시나리오의 invoice-summary 카드는 A2A 1.0 Agent Card로 맞고, 검사를 거쳐도 내용이 그대로다.
    def test_example_card_is_valid_and_unchanged(self):
        from factory import registry
        self.assertEqual(registry.validate_card(copy.deepcopy(CARD)), CARD)

    # 저장하는 카드는 A2A 1.0의 JSON 표기다. proto 필드 이름(snake_case)으로 보내도 camelCase로 맞춰 저장한다.
    def test_card_is_stored_in_a2a_json_form(self):
        from factory import registry
        card = {("default_input_modes" if k == "defaultInputModes" else k): v for k, v in CARD.items()}
        self.assertEqual(registry.validate_card(card), CARD)

    # 필수 필드가 하나라도 없으면 거부하고, 어느 필드인지 알려 준다.
    def test_each_required_field_is_enforced(self):
        for field in REQUIRED:
            with self.subTest(field):
                card = {k: v for k, v in CARD.items() if k != field}
                self.assertRejected(card, "Agent Card is missing required field: " + field)

    # 안쪽 메시지의 필수 필드도 본다(스킬의 tags, 인터페이스의 url). 위치를 경로로 알려 준다.
    def test_nested_required_fields_are_enforced(self):
        card = copy.deepcopy(CARD)
        del card["skills"][0]["tags"]
        self.assertRejected(card, "Agent Card is missing required field: skills[0].tags")
        card = copy.deepcopy(CARD)
        del card["supportedInterfaces"][0]["url"]
        self.assertRejected(card, "Agent Card is missing required field: supportedInterfaces[0].url")

    # A2A 1.0에 없는 필드는 받지 않는다. 플랫폼 자체 정보는 카드가 아니라 Registry의 별도 열에 둔다.
    def test_unknown_field_is_rejected(self):
        self.assertRejected({**CARD, "owner": "team-a"}, "Agent Card does not match A2A 1.0")

    # 버전은 SemVer의 MAJOR.MINOR.PATCH다. 앞자리 0, 접두사 v, 두 자리 버전은 거부한다.
    def test_version_must_be_semver(self):
        for version in ("1.0", "v1.0.0", "01.0.0", "1.0.0.0", ""):
            with self.subTest(version):
                expected = ("Agent Card is missing required field: version" if version == ""
                            else "Agent Card version must be SemVer MAJOR.MINOR.PATCH")
                self.assertRejected({**CARD, "version": version}, expected)

    # Agent 이름은 조회 주소(/v1/agents/<name>)에 그대로 들어가므로 소문자·숫자·점·하이픈만 받는다.
    def test_name_must_be_path_safe(self):
        for name in ("Invoice Summary", "invoice/summary", "-invoice"):
            with self.subTest(name):
                self.assertRejected({**CARD, "name": name}, "Agent name must match ^[a-z][a-z0-9.-]{1,63}$")


class LatestVersionTests(unittest.TestCase):
    # 최신 버전은 문자열 순서가 아니라 SemVer 순서다(1.10.0 > 1.9.0).
    def test_latest_uses_semver_order(self):
        from factory import registry
        self.assertEqual(registry.latest(["1.9.0", "1.10.0", "1.2.0"]), "1.10.0")
        self.assertEqual(registry.latest(["2.0.0", "10.0.0"]), "10.0.0")
        self.assertEqual(registry.latest(["1.0.9", "1.0.10"]), "1.0.10")


if __name__ == "__main__":
    unittest.main()
