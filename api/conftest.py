# 이 파일이 있어야 api 폴더에서 그냥 pytest로 돌려도 app 패키지를 찾는다
import os

# 셸에 MODEL_VERSION=v1이 남아 있어도 테스트는 v0으로 import한다(v1 테스트는 안에서 바꿔 끼운다)
os.environ["MODEL_VERSION"] = "v0"
# 저장·키 검사도 꺼진 로컬 모드로 import한다(켜는 테스트는 안에서 바꿔 끼운다). ECS 안에서 돌리는 일도 없다
for name in ("S3_BUCKET", "API_KEY", "ECS_CONTAINER_METADATA_URI_V4"):
    os.environ.pop(name, None)
