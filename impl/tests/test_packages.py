"""U2 Agent 올리기: 개발자 저장소의 Agent 폴더를 패키지(zip)로 묶어 정문 API에 올리면, Agent Factory가 검사하고
패키지 저장소에 넣고 Registry에 새 버전으로 등록한다.

앞쪽은 스택 없이 묶기·검사만, 뒤쪽은 실제 스택에 agentctl push를 대고 확인한다.
"""
import io
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

IMPL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(IMPL))

from common import call_json, load_ref  # noqa: E402

EXAMPLE = IMPL.parent / "examples" / "agents" / "ai-coach-guide"
KNOWN_TOOLS = {"tool-search", "invoice-lookup", "kb-search"}


def copy_example(tmp):
    target = Path(tmp) / "ai-coach-guide"
    shutil.copytree(EXAMPLE, target)
    return target


def rewrite(data, name, content):
    """zip 안 파일 하나를 바꾼(없으면 더한) 새 zip."""
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(data)) as src, zipfile.ZipFile(out, "w") as dst:
        for item in src.infolist():
            if item.filename != name:
                dst.writestr(item, src.read(item))
        if content is not None:
            dst.writestr(name, content)
    return out.getvalue()


class PackageTests(unittest.TestCase):
    def setUp(self):
        from factory import package
        self.package = package
        self.data = package.build(EXAMPLE)

    def assertRejected(self, data, detail):
        with self.assertRaises(load_ref().Fault) as caught:
            self.package.inspect(data, KNOWN_TOOLS)
        self.assertEqual((caught.exception.status, caught.exception.detail), (422, detail))

    # 같은 폴더는 언제 묶어도 같은 바이트, 같은 digest다(파일 순서·시각을 고정). __pycache__ 같은 부산물은 넣지 않는다.
    def test_build_is_deterministic_and_skips_byproducts(self):
        with tempfile.TemporaryDirectory() as tmp:
            agent = copy_example(tmp)
            (agent / "__pycache__").mkdir()
            (agent / "__pycache__" / "agent.cpython-312.pyc").write_bytes(b"x")
            (agent / ".env").write_text("X=1", encoding="utf-8")
            self.assertEqual(self.package.build(agent), self.data)
        self.assertRegex(self.package.digest(self.data), r"^sha256:[0-9a-f]{64}$")

    # 예제 Agent는 검사를 통과하고, Manifest와 Agent Card를 돌려준다.
    def test_example_passes(self):
        found = self.package.inspect(self.data, KNOWN_TOOLS)
        self.assertEqual((found["manifest"]["metadata"]["id"], found["card"]["name"], found["card"]["version"]),
                         ("ai-coach-guide", "ai-coach-guide", "1.0.0"))

    def test_rejects_missing_file(self):
        self.assertRejected(rewrite(self.data, "agent-card.json", None), "Package is missing agent-card.json")

    def test_rejects_name_or_version_mismatch(self):
        card = json.loads(zipfile.ZipFile(io.BytesIO(self.data)).read("agent-card.json"))
        self.assertRejected(rewrite(self.data, "agent-card.json", json.dumps({**card, "version": "1.0.1"})),
                            "Agent Manifest and Agent Card must have the same name and version")

    def test_rejects_unknown_tool(self):
        manifest = json.loads(zipfile.ZipFile(io.BytesIO(self.data)).read("agent-manifest.json"))
        manifest["capabilities"]["tools"] = ["tool-search", "shell-exec"]
        self.assertRejected(rewrite(self.data, "agent-manifest.json", json.dumps(manifest)),
                            "Agent requests a tool the platform does not have: shell-exec")

    # 비밀값처럼 보이는 문자열이 어느 파일에든 있으면 거부하고, 어느 파일인지만 알려 준다(값은 응답에 넣지 않는다).
    def test_rejects_secrets(self):
        for secret in ("sk-ant-api03-" + "a" * 40, "AKIA" + "A" * 16, "-----BEGIN RSA PRIVATE KEY-----", "ghp_" + "a" * 36):
            with self.subTest(secret=secret[:8]):
                self.assertRejected(rewrite(self.data, "knowledge/notes.md", "key: " + secret),
                                    "Package contains what looks like a secret: knowledge/notes.md")

    # zip 밖으로 나가는 경로, 깨진 zip, 너무 큰 패키지는 거부한다.
    def test_rejects_unsafe_archives(self):
        self.assertRejected(rewrite(self.data, "../evil.py", "x"), "Package has an unsafe path: ../evil.py")
        self.assertRejected(b"not a zip", "Package is not a zip archive")
        self.assertRejected(rewrite(self.data, "knowledge/big.md", "a" * (self.package.MAX_UNPACKED + 1)),
                            "Package is too large")

    # 잘못된 Manifest·Agent Card는 기존 검사(Manifest 스키마, A2A 1.0 Agent Card)에 걸린다.
    def test_rejects_invalid_manifest_and_card(self):
        self.assertRejected(rewrite(self.data, "agent-manifest.json", "{}"), "Invalid Agent Manifest")
        card = json.loads(zipfile.ZipFile(io.BytesIO(self.data)).read("agent-card.json"))
        del card["skills"]
        with self.assertRaises(load_ref().Fault) as caught:
            self.package.inspect(rewrite(self.data, "agent-card.json", json.dumps(card)), KNOWN_TOOLS)
        self.assertEqual(caught.exception.status, 422)


class PushTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from stack import Stack
        cls.stack = Stack().__enter__()

    @classmethod
    def tearDownClass(cls):
        cls.stack.close()

    def token(self, username):
        from identity import client
        return client.user_token(self.stack.urls["idp"], username)

    def push(self, agent_dir, token):
        cmd = [sys.executable, str(IMPL / "factory" / "agentctl.py"), "push", str(agent_dir),
               "--platform", self.stack.urls["platform-api"], "--token", token]
        done = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", timeout=30)
        return done.returncode, json.loads(done.stdout)

    # push 하면 201과 digest를 받고, Registry에 그 버전의 Agent Card가 생긴다. 같은 버전을 다시 올리면 409.
    def test_push_registers_new_version(self):
        with tempfile.TemporaryDirectory() as tmp:
            agent = copy_example(tmp)
            for f in ("agent-manifest.json", "agent-card.json"):
                text = (agent / f).read_text(encoding="utf-8").replace('"1.0.0"', '"1.0.7"')
                (agent / f).write_text(text, encoding="utf-8")
            code, out = self.push(agent, self.token("user-developer"))
            self.assertEqual((code, out["status"], out["body"]["agentId"], out["body"]["version"]),
                             (0, 201, "ai-coach-guide", "1.0.7"))
            self.assertRegex(out["body"]["digest"], r"^sha256:[0-9a-f]{64}$")
            status, _, card = call_json("GET", self.stack.urls["agent-registry"] + "/v1/agents/ai-coach-guide/versions/1.0.7")
            self.assertEqual((status, card["version"]), (200, "1.0.7"))
            code, out = self.push(agent, self.token("user-developer"))
            self.assertEqual((code, out["status"]), (1, 409))

    # 검사에 걸린 패키지는 422이고 Registry에 아무것도 생기지 않는다.
    def test_rejected_package_is_not_registered(self):
        with tempfile.TemporaryDirectory() as tmp:
            agent = copy_example(tmp)
            for f in ("agent-manifest.json", "agent-card.json"):
                text = (agent / f).read_text(encoding="utf-8").replace('"1.0.0"', '"1.0.8"')
                (agent / f).write_text(text, encoding="utf-8")
            (agent / "config.py").write_text('KEY = "sk-ant-api03-' + "b" * 40 + '"\n', encoding="utf-8")
            code, out = self.push(agent, self.token("user-developer"))
            self.assertEqual((code, out["status"], out["body"]["detail"]),
                             (1, 422, "Package contains what looks like a secret: config.py"))
        status = call_json("GET", self.stack.urls["agent-registry"] + "/v1/agents/ai-coach-guide/versions/1.0.8")[0]
        self.assertEqual(status, 404)

    # 카드만 등록된 버전(예: 미리 등록한 my-tool-agent 0.1.0)과 같은 이름·버전의 패키지도 409이고, 패키지 저장소에 zip이 남지 않는다.
    def test_push_over_card_only_version_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            agent = copy_example(tmp)
            for f in ("agent-manifest.json", "agent-card.json"):
                text = (agent / f).read_text(encoding="utf-8").replace('"1.0.0"', '"0.1.0"').replace('"ai-coach-guide"', '"my-tool-agent"')
                (agent / f).write_text(text, encoding="utf-8")
            code, out = self.push(agent, self.token("user-developer"))
            self.assertEqual((code, out["status"]), (1, 409))
        self.assertFalse((Path(self.stack.packages) / "my-tool-agent").exists())

    # 올리려면 agents.publish scope가 있는 토큰이 필요하다(없으면 403, 토큰이 없거나 틀리면 401).
    def test_push_needs_publish_scope(self):
        self.assertEqual(self.push(EXAMPLE, self.token("user-demo"))[1]["status"], 403)
        self.assertEqual(self.push(EXAMPLE, "not-a-token")[1]["status"], 401)
