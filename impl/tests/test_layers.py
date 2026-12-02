"""층 분리와 층별 문서: 각 층 코드는 layers.json이 허용한 impl 모듈만 import 하고, 층마다 README가 같은 목록을 적는다.

AI 코딩 도구(Claude·Codex)가 저장소 루트의 AGENTS.md에서 출발해 층 README로 내려가므로,
문서와 코드가 어긋나면 이 테스트가 빨개진다.
"""
import ast
import json
import re
import tempfile
import unittest
from pathlib import Path

IMPL = Path(__file__).resolve().parents[1]
ROOT = IMPL.parent
RULES = {k: v for k, v in json.loads((IMPL / "layers.json").read_text(encoding="utf-8")).items() if not k.startswith("_")}


def owner(name, layer, impl):
    """import 이름이 impl 안의 어느 층(또는 최상위 파일)에 속하는지. impl 밖 라이브러리면 None."""
    if (impl / name).is_dir():
        return name
    if (impl / layer / f"{name}.py").exists():
        return layer  # 같은 폴더 파일(예: gateway의 ledger)
    if (impl / f"{name}.py").exists():
        return name  # common, telemetry, stack, platform_api
    found = [p.parent.name for p in impl.glob(f"*/{name}.py") if p.parent.name != "tests"]
    return found[0] if len(found) == 1 else None


def imported(path):
    """파일 안의 모든 절대 import 이름(함수 안쪽 import 포함)의 첫 마디."""
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            yield from (a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            yield node.module.split(".")[0]


def violations(impl, rules):
    found = []
    for layer, allowed in rules.items():
        for path in sorted((impl / layer).rglob("*.py")):
            for name in imported(path):
                target = owner(name, layer, impl)
                if target and target != layer and target not in allowed:
                    found.append(f"{path.relative_to(impl).as_posix()} → {target}")
    return found


def documented(readme):
    """README의 '## 의존 허용' 절에 백틱으로 적힌 이름들."""
    section = re.search(r"^## 의존 허용\n(.*?)(?=^## |\Z)", readme, re.S | re.M)
    return None if section is None else set(re.findall(r"`([a-z_]+)`", section.group(1)))


class LayerImportTests(unittest.TestCase):
    # 지금 코드는 규칙을 지킨다.
    def test_code_follows_layer_rules(self):
        self.assertEqual(violations(IMPL, RULES), [])

    # 규칙 밖 import를 넣으면 잡힌다(검사 자체가 동작하는지 가짜 폴더로 확인).
    def test_forbidden_import_is_caught(self):
        with tempfile.TemporaryDirectory() as tmp:
            impl = Path(tmp)
            for d in ("gateway", "runtime", "agents"):
                (impl / d).mkdir()
            (impl / "common.py").write_text("", encoding="utf-8")
            (impl / "runtime" / "runtime.py").write_text("", encoding="utf-8")
            (impl / "gateway" / "ledger.py").write_text("", encoding="utf-8")
            (impl / "gateway" / "route.py").write_text(
                "import json\nfrom common import x\nfrom ledger import y\ndef f():\n    import runtime\n", encoding="utf-8")
            (impl / "agents" / "agent.py").write_text("from common import x\n", encoding="utf-8")
            self.assertEqual(violations(impl, {"gateway": ["common"], "agents": []}),
                             ["gateway/route.py → runtime", "agents/agent.py → common"])


class LayerDocTests(unittest.TestCase):
    # 층 폴더마다 README가 있고, '## 의존 허용' 절이 layers.json과 같은 목록을 적는다(없으면 '없음').
    def test_each_layer_readme_lists_allowed_imports(self):
        for layer, allowed in RULES.items():
            with self.subTest(layer=layer):
                readme = IMPL / layer / "README.md"
                self.assertTrue(readme.exists(), f"{layer}/README.md 없음")
                self.assertEqual(documented(readme.read_text(encoding="utf-8")), set(allowed))

    # 모든 층이 표에 있다: 새 폴더를 만들면 layers.json과 README를 같이 만들어야 한다.
    def test_every_layer_folder_has_a_rule(self):
        assembly = {"tests", "scenarios", "skeleton", "demo", "__pycache__"}
        folders = {p.name for p in IMPL.iterdir() if p.is_dir() and p.name not in assembly}
        self.assertEqual(folders, set(RULES))

    # Codex는 AGENTS.md, Claude는 CLAUDE.md를 읽는다. CLAUDE.md는 AGENTS.md를 가리켜 내용이 한 곳에만 있다.
    def test_agent_instruction_files_exist(self):
        agents = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
        self.assertIn("impl/layers.json", agents)
        self.assertIn("AGENTS.md", (ROOT / "CLAUDE.md").read_text(encoding="utf-8"))
        for layer in RULES:
            self.assertIn(f"impl/{layer}/", agents)
