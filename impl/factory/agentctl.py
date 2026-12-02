"""agentctl: 개발자 저장소의 Agent 폴더를 플랫폼에 올리는 명령.

    python impl/factory/agentctl.py pack <Agent 폴더> [-o 파일]                  패키지(zip)를 만들고 digest를 출력한다
    python impl/factory/agentctl.py push <Agent 폴더> --platform <정문 API> --token <토큰>

push는 폴더를 묶어 정문 API의 POST /v1/agent-packages로 보낸다. 토큰은 agents.publish scope가 있어야 한다(--token 대신
환경 변수 AGENTCTL_TOKEN도 된다). 결과는 {"status", "body"} JSON 한 줄이고, 201이 아니면 종료 코드 1이다.
검사(파일 구성, Manifest·Agent Card 형식, 요청한 도구, 비밀값)는 플랫폼이 한다. 여기서는 묶어서 보내기만 한다.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from common import call_bytes  # noqa: E402
from factory.package import build, digest  # noqa: E402


def main(argv=None):
    parser = argparse.ArgumentParser(prog="agentctl", description="Agent 폴더를 패키지로 묶어 플랫폼에 올린다")
    commands = parser.add_subparsers(dest="command", required=True)
    pack = commands.add_parser("pack", help="패키지(zip)를 만들고 digest를 출력한다")
    pack.add_argument("agent_dir", type=Path)
    pack.add_argument("-o", "--output", type=Path)
    push = commands.add_parser("push", help="패키지를 플랫폼에 올린다")
    push.add_argument("agent_dir", type=Path)
    push.add_argument("--platform", required=True, help="정문 API 주소(예: http://127.0.0.1:8080)")
    push.add_argument("--token", default=os.environ.get("AGENTCTL_TOKEN"), help="agents.publish scope가 있는 Bearer 토큰")
    args = parser.parse_args(argv)
    data = build(args.agent_dir)
    if args.command == "pack":
        if args.output:
            args.output.write_bytes(data)
        print(json.dumps({"digest": digest(data), "bytes": len(data)}))
        return 0
    if not args.token:
        parser.error("--token 또는 AGENTCTL_TOKEN이 필요하다")
    status, _, body = call_bytes(args.platform.rstrip("/") + "/v1/agent-packages", data, "application/zip",
                                 {"Authorization": "Bearer " + args.token}, timeout=30)
    print(json.dumps({"status": status, "body": body}, ensure_ascii=False))
    return 0 if status == 201 else 1


if __name__ == "__main__":
    raise SystemExit(main())
