# releases

배포한(또는 배포하려는) 버전마다 `scripts/release_manifest.py`가 만든 manifest(`<태그>.json`)를 둡니다. 계정 ID·ARN·ECR 레지스트리 주소·버킷 이름은 들어가지 않습니다.

- 태그 규칙: `v1-<Git 커밋 앞 7자리>` (예: `v1-33e6153`). 같은 태그로 다시 push하지 않습니다.
- `verify_release.py --write`로 검증 결과(`verification`)까지 기록한 파일을 커밋합니다. 발표 증빙으로 씁니다.
