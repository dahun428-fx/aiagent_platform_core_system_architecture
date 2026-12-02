# devtools/ — DevTools

로컬 스택 위에서 등록·호출·추적·평가·튜닝을 한 화면에서 보는 개발자 화면.

## 파일

- `server.py`, `index.html`: `make devtools` → http://127.0.0.1:8710. `make onboard`는 예제 Agent(ai-coach-guide)를 `agentctl push`로 올린 뒤 채팅 화면(`#chat`)으로 연다. `MODEL=claude`면 실제 모델.

## 의존 허용

`common`, `evaluation`, `identity`, `tuning`, `skeleton`, `stack`

규칙은 [`impl/layers.json`](../layers.json)에 있고 `test_layers.py`가 코드와 이 절을 함께 검사한다. 바꿀 때는 셋을 같은 PR에서 바꾼다.

## 테스트

`python -m unittest discover -s impl/tests -p test_devtools.py` 처럼 해당 파일만 돌리고, 끝에 `make test-impl`로 전체를 한 번 돌린다. 관련 테스트: `test_devtools.py`

## 고칠 때 주의

- 화면은 여러 층을 모으는 자리라 import가 많다. 새 기능은 가능하면 정문 API(`platform_api.py`)를 HTTP로 불러서 만든다.
- push는 `factory`를 import 하지 않고 `agentctl.py`를 별도 프로세스로 부른다(개발자가 쓰는 길 그대로).
- 응답 글자는 `textContent`로만 넣는다(`el()`). Agent 답이 HTML로 해석되면 안 된다.
