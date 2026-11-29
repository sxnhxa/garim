# 이 파일이 있어야 api 폴더에서 그냥 pytest로 돌려도 app 패키지를 찾는다
import os

# 셸에 MODEL_VERSION=v1이 남아 있어도 테스트는 v0으로 import한다(v1 테스트는 안에서 바꿔 끼운다)
os.environ["MODEL_VERSION"] = "v0"
