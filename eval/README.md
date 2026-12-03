# eval

평가셋 채점 스크립트 (담당: 윤경화). 기준: [docs/api-spec.md](../docs/api-spec.md) 7절.

- 평가셋 데이터는 git에 올리지 않음 → S3 `eval/v1/`(A), `eval-hand/v1/`(B)
- 항목별 재현율(1순위)·정밀도로 v0 / 기준선 / v1 비교
- 표준 라이브러리만 사용 (설치할 것 없음)

## 파일

| 파일 | 하는 일 |
| --- | --- |
| `score.py` | 평가셋 문서를 `/mask`로 보내 `entities`를 정답과 비교, 항목별 재현율·정밀도 계산 |
| `compare.py` | `score.py` 결과 여러 개를 점수표 하나로 묶음 (이슈 #13) |
| `mock_api.py` | 테스트용 가짜 API (정규식만). v0 전에 채점이 도는지 확인용, **점수 보고에 쓰지 않음** |
| `tests/` | 판정 규칙 테스트 (가짜 위치값만) |

## 채점 방법

1. **로컬 모드**로 API를 띄웁니다 (`.env`의 `S3_BUCKET` 비움). 배포 서버로 채점하면 평가셋 문장이 S3 `masked/`에 저장되므로 `score.py`는 localhost가 아니면 멈춥니다.
2. 평가셋은 레포 **밖** 폴더에 받습니다 (`garim-eval-uploader` 키 필요).
3. 채점합니다.

```bash
python eval/score.py --data ~/eval/eval_A_v1.jsonl --name v0-A --out ~/eval/results/v0-A.json
python eval/compare.py ~/eval/results/v0-A.json ~/eval/results/v0-B.json
```

| 옵션 | 설명 |
| --- | --- |
| `--api` | API 주소 (기본 `GARIM_API_URL` 또는 `http://localhost:8000`) |
| `--save-pred` / `--pred` | 예측(id·위치만)을 저장 / 저장한 예측으로 API 없이 다시 채점 |
| `--allow-remote` | localhost가 아닌 API 허용 (평가셋 문장이 저장될 수 있음) |
| 환경 변수 `GARIM_API_KEY` | 키 검사를 켠 서버면 `X-API-Key`로 보냄 (로컬 모드는 보통 비움) |

- v1·기준선은 모델 적재가 끝나 `/health`가 200이 될 때까지 최대 120초 기다린 뒤 보냅니다. 요청 timeout은 60초입니다.
- 연결 실패·429·500·502·503·504는 `Retry-After`(없으면 2초)만큼 기다렸다 최대 5번 다시 보냅니다. 본문이 JSON이 아니어도(ALB·WAF 응답, 명세 v0.3 5절) 상태 코드로 처리합니다. 422처럼 입력 문제인 응답은 다시 보내지 않습니다.
- v1 채점에 필요한 모델 파일은 `garim-eval-uploader` 키로 받습니다 (`models/pii-ner/*` 읽기, #28).
- 기준선(`MODEL_VERSION=baseline`)은 키가 필요 없습니다. 첫 실행 때 서버가 Hugging Face에서 공개 모델을 받습니다(인터넷 필요, 약 57MB, [api/README.md](../api/README.md) "기준선"). 채점 전에 `/health`의 `model_sha256`이 `c7613112988b`인지 확인합니다.

## 판정 규칙 (명세 7절)

- **재현율**: type이 같은 예측 구간(여러 개면 합친 것)이 정답 구간을 빠짐없이 덮으면 맞음. 정답보다 넓어도 맞음
- **정밀도**: 예측 구간이 같은 type 정답과 겹치면 맞음
- **법인등록번호**: 평가셋 `ignore` 구간과 겹치는 예측은 정밀도 계산에서 제외 (맞음도 틀림도 아님)
- 목표: 정규식 항목(RRN·PHONE·EMAIL·ACCOUNT) 재현율 ≥ 0.98, NAME·ADDRESS ≥ 0.85

결과에는 평가셋 파일의 **sha256**이 기록됩니다. 확정본(eval-v1)의 sha256과 같아야 그 점수를 보고에 씁니다.
`/mask` 실패, 예측 누락, 모양이 잘못된 예측(위치가 글자 수를 넘는 등)이 있으면 경고를 내고 **종료 코드 1**로 끝납니다. 이때 점수는 그대로 믿지 않습니다.

오류 유형: `miss`(못 찾음), `partial`(일부만 덮음), `wrong_type`(다른 종류로 가림), `false_pos`(정답 아닌 곳을 가림), `fp_type`(다른 종류 정답 자리를 이 종류로 가림).

## 공유 규칙

- 결과 JSON에는 문서 id·type·위치·숫자만 들어가고 **문장 원문은 없습니다.** 그래도 결과 파일은 git에 올리지 않습니다 (`eval/results/` 무시됨).
- 강선우에게는 **점수표와 오류 유형 개수만** 전달합니다.
