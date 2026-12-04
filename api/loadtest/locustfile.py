"""GARIM 부하 테스트 (docs/cloud-ops-plan.md 3절). Faker로 만든 가짜 문장만 보낸다. 평가셋 문장은 쓰지 않는다.

    pip install -r api/loadtest/requirements.txt
    locust -f api/loadtest/locustfile.py --host http://localhost:8000 --headless -u 20 -r 2 -t 90s --csv out/run

키가 켜진 서버(API_KEY)면 GARIM_API_KEY 환경 변수에 같은 키를 넣는다.
"""
import os
import random
import time

from faker import Faker
from locust import HttpUser, between, task

LENGTHS = (300, 1000, 5000)  # api/README 처리 시간 표와 같은 길이
fake = Faker("ko_KR")
Faker.seed(0)
rng = random.Random(0)


def make_text(n: int) -> str:
    parts, size = [], 0
    while size < n:
        part = rng.choice((
            f"계약자 {fake.name()}의 연락처는 {fake.phone_number()}입니다.",
            f"주소는 {fake.address()}입니다.",
            f"자료는 {fake.email()}로 보내 주세요.",
            fake.sentence(),
        ))
        parts.append(part)
        size += len(part) + 1
    return " ".join(parts)[:n]


TEXTS = {n: [make_text(n) for _ in range(20)] for n in LENGTHS}


class Client(HttpUser):
    wait_time = between(0.5, 1.5)

    def on_start(self):
        if os.getenv("GARIM_API_KEY"):
            self.client.headers["x-api-key"] = os.environ["GARIM_API_KEY"]

    @task
    def mask(self):
        n = rng.choice(LENGTHS)
        with self.client.post("/mask", json={"text": rng.choice(TEXTS[n])}, name=f"/mask {n}자",
                              catch_response=True) as resp:
            if resp.status_code == 503 and "SERVER_BUSY" in resp.text:
                # 거절은 오류로 따로 센다. 다시 보내서 성공한 것만 세면 태스크 1개 고정의 오류율이 0으로 보인다
                resp.failure("SERVER_BUSY")
                time.sleep(float(resp.headers.get("Retry-After", "2")))  # locust가 gevent로 바꿔 끼워 다른 사용자를 막지 않는다
            elif resp.status_code != 200:
                resp.failure(f"HTTP {resp.status_code}")
