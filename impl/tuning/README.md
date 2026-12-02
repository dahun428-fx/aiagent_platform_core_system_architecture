# tuning/ — Agent Tuning

평가 실패 분류로 v2 후보를 만들고 같은 dataset으로 재평가해 나을 때만 새 버전으로 등록한다.

## 파일

- `tune.py`: 제안 → 후보 배포 → 재평가 → 등록 게이트. `make tune`.

## 의존 허용

`common`, `evaluation`, `stack`(`make tune` CLI에서 스택을 띄울 때만)

규칙은 [`impl/layers.json`](../layers.json)에 있고 `test_layers.py`가 코드와 이 절을 함께 검사한다. 바꿀 때는 셋을 같은 PR에서 바꾼다.

## 테스트

`python -m unittest discover -s impl/tests -p test_tuning.py` 처럼 해당 파일만 돌리고, 끝에 `make test-impl`로 전체를 한 번 돌린다. 관련 테스트: `test_tuning.py`

## 고칠 때 주의

- 게이트는 기준선보다 엄격히 나아야 통과한다(같은 점수는 실패).
