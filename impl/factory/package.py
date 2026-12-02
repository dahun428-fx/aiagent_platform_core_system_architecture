"""Agent 패키지: 개발자 저장소의 Agent 폴더 하나를 zip 하나로 묶고(build), 플랫폼이 받을 때 검사하고(inspect), 패키지 저장소에 둔다.

패키지 = Agent 폴더 그대로(agent.py, agent-manifest.json, agent-card.json, 지시문, 자료). 같은 폴더는 언제 묶어도 같은 바이트라
digest(sha256)가 곧 이 버전 코드의 지문이다.

검사(inspect)는 등록 전에 한 번만 한다. 걸리면 422와 이유 하나:
  파일 구성      zip인가, 경로가 zip 밖으로 나가지 않는가, 풀었을 때 크기, 필수 파일(Manifest, Agent Card, entrypoint 모듈)
  형식           Manifest 스키마(계약 agent-manifest), A2A 1.0 Agent Card(Registry와 같은 검사), 둘의 이름·버전 일치
  요청한 도구    Manifest의 capabilities.tools가 플랫폼에 있는 도구인가
  비밀값         API 키·개인 키처럼 보이는 문자열. 어느 파일인지만 알려 주고 값은 응답에 넣지 않는다
shortcut: 비밀값은 정규식 몇 개로만 본다(전용 스캐너로 바꿀 수 있는 자리). 코드 실행·의존성 설치·평가는 하지 않는다.
"""
from __future__ import annotations

import hashlib
import io
import json
import re
import zipfile
from pathlib import Path, PurePosixPath

MAX_PACKED = 5 * 1024 * 1024  # 올리는 zip 크기 상한
MAX_UNPACKED = 20 * 1024 * 1024  # 풀었을 때 크기 상한(압축 폭탄 방지)
SKIP = {"__pycache__", ".git", ".venv", "node_modules", ".DS_Store"}  # 묶지 않는 부산물
FIXED_TIME = (2020, 1, 1, 0, 0, 0)  # 묶을 때 모든 파일 시각을 고정해 같은 폴더면 같은 바이트가 되게 한다
SECRETS = [re.compile(p) for p in (
    r"sk-ant-[A-Za-z0-9_-]{20,}",  # Anthropic API 키
    r"sk-[A-Za-z0-9]{32,}",  # OpenAI 형식 API 키
    r"AKIA[0-9A-Z]{16}",  # AWS 액세스 키
    r"gh[pousr]_[A-Za-z0-9]{36}",  # GitHub 토큰
    r"xox[abpr]-[A-Za-z0-9-]{10,}",  # Slack 토큰
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----",  # 개인 키
)]


def skipped(rel):
    return any(part in SKIP or part.startswith(".env") for part in rel.parts)


# 폴더를 zip으로 묶는다. 파일은 경로 순서, 시각은 고정, 부산물(__pycache__, .git, .env*)은 뺀다.
def build(agent_dir):
    base = Path(agent_dir).resolve(strict=True)
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(p for p in base.rglob("*") if p.is_file() and not p.is_symlink()):
            rel = path.relative_to(base)
            if not skipped(rel):
                zf.writestr(zipfile.ZipInfo(rel.as_posix(), FIXED_TIME), path.read_bytes())
    return out.getvalue()


def digest(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def fault(detail):
    from common import load_ref
    return load_ref().Fault(422, "VALIDATION_ERROR", detail)


# zip을 풀어 {경로: 바이트}. 경로가 zip 밖으로 나가거나(절대 경로, ..), 너무 크면 거부한다.
def unpack(data):
    if len(data) > MAX_PACKED:
        raise fault("Package is too large")
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise fault("Package is not a zip archive") from None
    with zf:
        items = [i for i in zf.infolist() if not i.is_dir()]
        for item in items:
            path = PurePosixPath(item.filename)
            if path.is_absolute() or ".." in path.parts or "\\" in item.filename or ":" in item.filename:
                raise fault("Package has an unsafe path: " + item.filename)
        if sum(i.file_size for i in items) > MAX_UNPACKED:
            raise fault("Package is too large")
        return {i.filename: zf.read(i) for i in items}


def read_json(files, name):
    if name not in files:
        raise fault("Package is missing " + name)
    try:
        return json.loads(files[name])
    except ValueError:
        raise fault(name + " is not valid JSON") from None


# 패키지를 검사하고 {"manifest", "card", "files"}를 돌려준다. known_tools는 플랫폼에 있는 도구 이름들.
def inspect(data, known_tools):
    from common import load_ref
    from factory.registry import validate_card
    ref = load_ref()
    files = unpack(data)
    manifest = read_json(files, "agent-manifest.json")
    try:
        ref.validate("agent-manifest", manifest)
    except ref.Fault:
        raise fault("Invalid Agent Manifest") from None
    card = validate_card(read_json(files, "agent-card.json"))
    module = manifest["runtime"]["entrypoint"].partition(":")[0] + ".py"
    if module not in files:
        raise fault("Package is missing " + module)
    if (manifest["metadata"]["id"], manifest["metadata"]["version"]) != (card["name"], card["version"]):
        raise fault("Agent Manifest and Agent Card must have the same name and version")
    unknown = sorted(set(manifest["capabilities"]["tools"]) - set(known_tools))
    if unknown:
        raise fault("Agent requests a tool the platform does not have: " + ", ".join(unknown))
    for name, raw in sorted(files.items()):
        text = raw.decode("utf-8", errors="ignore")
        if any(p.search(text) for p in SECRETS):
            raise fault("Package contains what looks like a secret: " + name)
    return {"manifest": manifest, "card": card, "files": files}


class PackageStore:
    """패키지 저장소: <root>/<Agent>/<버전>.zip. 한 번 넣은 버전은 바꾸지 않는다(Registry의 새 버전 = 새 줄과 같다).
    shortcut: 로컬 폴더다. 객체 저장소(S3 호환)로 바꿀 수 있는 자리."""

    def __init__(self, root):
        self.root = Path(root)

    def path(self, name, version):
        return self.root / name / f"{version}.zip"

    # 넣었으면 True, 같은 버전이 이미 있으면 False.
    def put(self, name, version, data):
        target = self.path(name, version)
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            with open(target, "xb") as f:  # x: 이미 있으면 실패(동시에 같은 버전을 올려도 하나만 들어간다)
                f.write(data)
        except FileExistsError:
            return False
        return True

    def get(self, name, version):
        target = self.path(name, version)
        return target.read_bytes() if target.is_file() else None
