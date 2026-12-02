# ui

Streamlit 화면 (담당: 윤경화). API 명세 v0.3의 `/mask`, `/mask/file`, `/results/{id}`, `/health`를 호출합니다.

## 실행

```bash
pip install -r ui/requirements.txt
cd ui && streamlit run app.py
```

- API 주소는 저장소 루트 `.env`의 `GARIM_API_URL` (없으면 `http://localhost:8000`)
- 배포본(ALB)에 붙일 때는 `.env`에 `GARIM_API_KEY`(키 값은 김승하가 직접 전달, git·카톡 X)를 넣으면 `X-API-Key` 헤더로 보냄. 로컬 모드는 비워도 됨
- 요청 timeout은 `GARIM_API_TIMEOUT`(기본 65초, ALB 유휴 제한 60초보다 길게)
- 배포본에는 **Faker 가짜 문장만** 넣기 (마스킹본이 S3 `masked/`에 남음). 평가셋 문장은 넣지 않기
- 테마(`ui/.streamlit/config.toml`)를 읽으려면 `ui` 폴더에서 실행
- 테스트는 가짜 개인정보로만

## 기능

- 텍스트 붙여넣기 / .txt 업로드 → [가리기] → 원문·가린 결과 비교, 결과 복사
- 탐지 위치 강조 (`entities` 위치, 코드포인트 기준)
- 접수번호(request_id) 표시와 재조회 (로컬 모드에서는 항상 "기록 없음")
- 422 등 오류 메시지 표시, 상단바에 `/health` 서버 상태
- 401 `INVALID_API_KEY`, 503 `SERVER_BUSY`(`Retry-After`초 뒤 다시 누르라고 안내), ALB·WAF가 보내는 JSON 아닌 403·502·503·504도 상태 코드로 안내 (명세 v0.3 5절). 자동 재시도는 하지 않음 (몰릴 때 부하를 더 키우지 않게)
