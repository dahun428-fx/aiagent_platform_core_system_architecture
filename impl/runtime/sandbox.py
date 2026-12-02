"""올라온 Agent를 Runtime 프로세스 밖에서 돌린다: 패키지 저장소에서 받아 풀고(PackageLoader), 자식 프로세스 하나로 띄운다(ProcessAgent).

격리 1단계: 별도 프로세스 + 패키지마다 작업 폴더 + 비운 환경 변수(내부 서명 키·DB 주소를 넘기지 않음) + python -I.
shortcut: 같은 컴퓨터·같은 사용자로 돈다. 파일 시스템과 네트워크(egress)는 막지 않는다. 컨테이너/microVM으로 바꿀 자리다.
"""
from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

from common import call_bytes_get, call_json, current, load_ref
from factory.package import digest, unpack

ref = load_ref()
WORKER = Path(__file__).resolve().parent / "worker.py"
PASS_ENV = ("PATH", "SYSTEMROOT", "TEMP", "TMP")  # 파이썬이 뜨는 데 필요한 것만 넘긴다(Windows는 SYSTEMROOT가 없으면 소켓·난수가 안 된다)
START_WAIT_S = 10.0  # Agent 프로세스가 불러오기를 끝낼 때까지 기다리는 상한


class AgentProcessError(Exception):
    """Agent 프로세스가 실패했다(코드 오류, 죽음, 시간 초과). Runtime은 500 Agent adapter failed로 바꾼다."""


class ProcessAgent:
    """Agent 하나를 자식 프로세스로 돌리는 adapter. Runtime에는 보통 Agent처럼 보인다(handle, settings, with_settings).
    프로세스 하나는 한 번에 호출 하나만 처리한다(lock). 죽으면 다음 호출에서 새로 띄운다."""

    def __init__(self, workdir):
        self.workdir = Path(workdir)
        self.shared = {"proc": None, "lock": threading.Lock(), "settings": None}
        self.override = None  # with_settings로 만든 후보의 설정
        with self.shared["lock"]:
            self.ensure()

    @property
    def settings(self):
        return self.override if self.override is not None else self.shared["settings"]

    def with_settings(self, settings):
        view = copy.copy(self)  # 프로세스는 같이 쓰고 설정만 다르다
        view.override = dict(settings)
        return view

    def ensure(self):
        proc = self.shared["proc"]
        if proc and proc.poll() is None:
            return proc
        env = {k: os.environ[k] for k in PASS_ENV if k in os.environ}
        # -I는 PYTHON* 환경 변수를 무시하므로 바이트코드 끄기는 -B로, 입출력 인코딩은 worker가 직접 UTF-8로 맞춘다.
        proc = subprocess.Popen([sys.executable, "-I", "-B", str(WORKER)], cwd=self.workdir, env=env, stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, encoding="utf-8")
        self.shared["proc"] = proc
        timer = threading.Timer(START_WAIT_S, proc.kill)
        timer.start()
        try:
            ready = self.read(proc)
        finally:
            timer.cancel()
        if ready.get("op") != "ready":
            raise AgentProcessError("Agent did not start")
        self.shared["settings"] = ready.get("settings")
        return proc

    def read(self, proc):
        line = proc.stdout.readline()
        if not line:
            proc.kill()
            self.shared["proc"] = None
            raise AgentProcessError("Agent process exited")
        return json.loads(line)

    @staticmethod
    def write(proc, message):
        proc.stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
        proc.stdin.flush()

    # 호출 하나: 메시지를 보내고, 프로세스가 ctx로 부탁하는 모델·도구 호출을 진짜 ctx(Gateway 경유)로 대신 해 주고, 결과를 받는다.
    # ctx 호출이 거절되면(정책 거부, upstream 실패) 그 오류를 기억했다가 Agent가 실패하면 그대로 다시 던진다(상태 코드 유지).
    # 호출의 deadline이 지나면 프로세스를 끈다.
    def handle(self, ctx, message):
        with self.shared["lock"]:
            proc = self.ensure()
            deadline = getattr(current, "deadline", None)
            timer = threading.Timer(max(deadline - time.monotonic(), 0), proc.kill) if deadline else None
            if timer:
                timer.start()
            refused = None
            try:
                self.write(proc, {"op": "handle", "message": message, "settings": self.override})
                while True:
                    msg = self.read(proc)
                    if msg["op"] == "result":
                        return msg["value"]
                    if msg["op"] == "error":
                        raise refused or AgentProcessError("Agent failed")
                    if msg["op"] == "log":
                        ctx.log(msg.get("event", ""), msg.get("fields") or {})
                        continue
                    try:
                        if msg["op"] == "generate":
                            value = ctx.generate(msg["prompt"])
                        else:
                            value = ctx.call_tool(msg["tool"], msg["version"], msg["arguments"])
                        self.write(proc, {"op": "reply", "value": value})
                    except Exception as exc:  # 정책 거부·upstream 실패(ContextError)
                        refused = exc
                        self.write(proc, {"op": "fault"})
            except (OSError, ValueError, KeyError):
                proc.kill()
                self.shared["proc"] = None
                raise refused or AgentProcessError("Agent process broke the protocol") from None
            finally:
                if timer:
                    timer.cancel()

    def close(self):
        proc = self.shared["proc"]
        if proc:
            proc.kill()
            proc.wait(timeout=5)
            for stream in (proc.stdin, proc.stdout):
                stream.close()


class PackageLoader:
    """Registry에서 올라온 패키지를 받아 <work>/<Agent>/<버전>/ 에 풀고 ProcessAgent로 띄운다. 없는 버전이면 None."""

    def __init__(self, registry_url, work_dir):
        self.registry_url, self.work_dir = registry_url.rstrip("/"), Path(work_dir)

    def load(self, agent_id, version):
        base = f"{self.registry_url}/v1/packages/{agent_id}/{version}"
        try:
            status, _, record = call_json("GET", base, timeout=5)
            if status != 200:
                return None
            status, data = call_bytes_get(base + "/archive", timeout=10)
        except (TimeoutError, ConnectionError):
            raise ref.Fault(503, "UPSTREAM_UNAVAILABLE", "Agent Registry unreachable") from None
        if status != 200 or digest(data) != record["digest"]:  # 받은 코드가 등록한 코드인지 지문으로 확인한다
            raise ref.Fault(502, "UPSTREAM_ERROR", "Agent package does not match its digest")
        target = self.work_dir / agent_id / version
        for name, raw in unpack(data).items():
            path = target / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(raw)
        manifest = record["manifest"]
        try:
            adapter = ProcessAgent(target)
        except AgentProcessError:
            raise ref.Fault(500, "UPSTREAM_UNAVAILABLE", "Agent adapter failed") from None
        return {"id": agent_id, "version": version, "manifest": manifest, "adapter": adapter,
                "classification": manifest["governance"]["classification"],
                "tools": set(manifest["capabilities"]["tools"]), "dir": target}
