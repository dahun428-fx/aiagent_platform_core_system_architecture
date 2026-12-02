# ai-coach-guide — AI코치 가이드 Agent

사내 프로젝트 AI코치에 대한 질문에 답하는 Agent다. 개발자 저장소에서 만들고 `agentctl push`로 플랫폼에 올리는 흐름의 예제이며, 그대로 팀 저장소(`ai-coach-guide-agent`)로 옮겨 쓸 수 있다.

| 파일 | 내용 |
|---|---|
| `agent.py` | `create()` → `handle(ctx, message)`. 모델·도구는 `ctx`로만 부른다 |
| `instructions.md` | 지시문 |
| `agent-manifest.json` | 이름, 버전, 필요한 도구, scope (Agent Manifest) |
| `agent-card.json` | A2A 1.0 Agent Card (다른 Agent·앱이 보는 명함) |
| `knowledge/` | AI코치 자료(Markdown). push 때 제목마다 조각내 검색 서비스에 들어가고, `kb-search` 도구로 이 Agent만 찾는다 |

## 올리기

```sh
python impl/factory/agentctl.py push examples/agents/ai-coach-guide --platform <정문 API 주소> --token <agents.publish 토큰>
```

플랫폼은 패키지를 검사(파일 구성, Manifest·Agent Card 형식, 이름·버전 일치, 요청한 도구, 비밀값)한 뒤 패키지 저장소에 넣고 Registry에 새 버전으로 등록한다. 같은 버전은 다시 올릴 수 없으므로 고치면 두 파일의 `version`을 함께 올린다.

로컬에서 한 번에 보기: `make onboard`(올린 뒤 화면에서 채팅), `make push-demo`(가짜 모델, 단계별 출력). 실제 모델로 답 받기: `ANTHROPIC_API_KEY=... make live Q="질문"`.

## 지킬 것

- API 키, 비밀번호, 토큰을 어떤 파일에도 넣지 않는다. 비밀값이 보이면 push가 거부된다.
