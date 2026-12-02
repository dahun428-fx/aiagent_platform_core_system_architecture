"""U3 실행 중 로드: push로 올라온 Agent를 Runtime이 재시작 없이 패키지 저장소에서 불러와 별도 프로세스로 실행한다.

Agent 프로세스는 Runtime과 환경을 나누지 않는다: 내부 서명 키·DB 주소가 보이지 않고, 패키지마다 작업 폴더가 따로다.
"""
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
import uuid
from pathlib import Path

IMPL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(IMPL))

from common import call_json, load_ref  # noqa: E402

EXAMPLE = IMPL.parent / "examples" / "agents" / "ai-coach-guide"
PROBE = '''import os


class Probe:
    def handle(self, ctx, message):
        print("Agent가 표준 출력에 찍어도 Runtime과의 통신은 깨지지 않는다")
        if message["content"] == "crash":
            raise RuntimeError("boom")
        seen = {"key": bool(os.environ.get("IMPL_INTERNAL_KEY")), "db": bool(os.environ.get("IMPL_DATABASE_URL")),
                "pid": os.getpid(), "cwd": os.path.basename(os.getcwd()), "model": ctx.generate("ping")}
        return {"type": "message", "content": repr(seen)}


def create():
    return Probe()
'''


def make_agent(tmp, name, version, code=None):
    agent = Path(tmp) / name
    shutil.copytree(EXAMPLE, agent)
    for f in ("agent-manifest.json", "agent-card.json"):
        text = (agent / f).read_text(encoding="utf-8").replace('"1.0.0"', f'"{version}"').replace('"ai-coach-guide"', f'"{name}"')
        (agent / f).write_text(text, encoding="utf-8")
    if code:
        (agent / "agent.py").write_text(code, encoding="utf-8")
    return agent


class HotLoadTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from stack import Stack
        from identity import client
        cls.stack = Stack().__enter__()
        cls.developer = client.user_token(cls.stack.urls["idp"], "user-developer")
        cls.user = client.user_token(cls.stack.urls["idp"], "user-demo")
        cls.pids = {name: proc.pid for name, proc in cls.stack.procs.items()}

    @classmethod
    def tearDownClass(cls):
        cls.stack.close()

    def push(self, agent_dir):
        cmd = [sys.executable, str(IMPL / "factory" / "agentctl.py"), "push", str(agent_dir),
               "--platform", self.stack.urls["platform-api"], "--token", self.developer]
        out = json.loads(subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", timeout=30).stdout)
        self.assertEqual(out["status"], 201, out)

    def invoke(self, name, content, version=None):
        body = {**load_ref().load("invocation"), "input": {"type": "message", "content": content}}
        headers = {"Authorization": "Bearer " + self.user, "Idempotency-Key": uuid.uuid4().hex, **({"Agent-Version": version} if version else {})}
        return call_json("POST", self.stack.urls["platform-api"] + f"/v1/agents/{name}/invocations", body, headers, timeout=20)

    # 올린 Agent를 바로 부를 수 있다. 플랫폼 서비스는 하나도 재시작하지 않았다(프로세스 id가 그대로).
    def test_pushed_agent_answers_without_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.push(make_agent(tmp, "coach-hot", "1.0.0"))
        status, _, body = self.invoke("coach-hot", "AI코치는 뭐 하는 서비스야?")
        self.assertEqual((status, body["agentVersion"]), (200, "1.0.0"), body)
        self.assertTrue(body["output"]["content"].startswith("mock:"))
        self.assertEqual({n: p.pid for n, p in self.stack.procs.items()}, self.pids)

    # 새 버전을 올리면 기본 호출이 새 버전으로 가고, 예전 버전은 Agent-Version으로 계속 부를 수 있다. 없는 버전은 404.
    def test_new_version_becomes_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.push(make_agent(tmp, "coach-ver", "1.0.0"))
        with tempfile.TemporaryDirectory() as tmp:
            self.push(make_agent(tmp, "coach-ver", "1.1.0"))
        self.assertEqual(self.invoke("coach-ver", "hi")[2]["agentVersion"], "1.1.0")
        self.assertEqual(self.invoke("coach-ver", "hi", "1.0.0")[2]["agentVersion"], "1.0.0")
        self.assertEqual(self.invoke("coach-ver", "hi", "9.9.9")[0], 404)

    # Agent는 Runtime과 다른 프로세스에서 돌고, 내부 서명 키·DB 주소를 볼 수 없고, 패키지마다 작업 폴더가 따로다.
    # 모델은 여전히 ctx로만(Gateway를 거쳐) 부른다.
    def test_agent_process_is_isolated(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.push(make_agent(tmp, "env-probe", "1.0.0", PROBE))
        status, _, body = self.invoke("env-probe", "look")
        self.assertEqual(status, 200, body)
        seen = eval(body["output"]["content"], {})  # noqa: S307 - 테스트가 만든 repr
        self.assertEqual((seen["key"], seen["db"], seen["cwd"]), (False, False, "1.0.0"))
        self.assertNotIn(seen["pid"], self.pids.values())
        self.assertTrue(seen["model"].startswith("mock:"))

    # 패키지 저장소의 zip이 등록 뒤에 바뀌면(digest가 다르면) Runtime은 그 코드를 띄우지 않는다.
    def test_tampered_package_is_not_loaded(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.push(make_agent(tmp, "tamper-probe", "1.0.0"))
            from factory import package
            other = package.build(make_agent(Path(tmp) / "x", "tamper-probe", "1.0.0", PROBE))
        (Path(self.stack.packages) / "tamper-probe" / "1.0.0.zip").write_bytes(other)
        status, _, body = self.invoke("tamper-probe", "look")
        self.assertEqual((status, body["detail"]), (502, "Agent package does not match its digest"))

    # Agent 코드가 죽으면 그 호출만 500이고, 다음 호출은 새 프로세스로 다시 돈다.
    def test_crash_is_contained(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.push(make_agent(tmp, "crash-probe", "1.0.0", PROBE))
        status, _, body = self.invoke("crash-probe", "crash")
        self.assertEqual((status, body["detail"]), (500, "Agent adapter failed"))
        self.assertEqual(self.invoke("crash-probe", "look")[0], 200)
