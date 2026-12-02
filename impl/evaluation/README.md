# evaluation/ — Agent Evaluation

golden dataset 과제를 정문 API로 k번씩 실행하고 code grader로 채점·실패 분류한다.

## 파일

- `evaluate.py`: 하네스와 채점기. `make eval`.
- `golden.json`: 과제(입력, 성공 기준, 출처 trace).

## 의존 허용

`common`, `identity`, `stack`(`make eval` CLI에서 스택을 띄울 때만)

규칙은 [`impl/layers.json`](../layers.json)에 있고 `test_layers.py`가 코드와 이 절을 함께 검사한다. 바꿀 때는 셋을 같은 PR에서 바꾼다.

## 테스트

`python -m unittest discover -s impl/tests -p test_evaluation.py` 처럼 해당 파일만 돌리고, 끝에 `make test-impl`로 전체를 한 번 돌린다. 관련 테스트: `test_evaluation.py`

## 고칠 때 주의

- 채점은 결정적 코드로 한다. 모델 채점을 넣으면 CI에서는 stub으로 돈다.
