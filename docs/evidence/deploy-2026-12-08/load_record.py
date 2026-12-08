"""api/loadtest/locustfile.py를 그대로 쓰고, 요청마다 (시각, 이름, 상태, 응답 시간)을 CSV로 남긴다.
성공 요청만의 p50/p95를 따로 내려고 쓴다 (locust 집계는 바로 거절된 503까지 섞여 있음).
    LOAD_OUT=<csv 경로> locust -f load_record.py ...
"""
import csv
import os
import sys
import time

sys.path.insert(0, os.path.join(os.environ["GARIM_ROOT"], "api", "loadtest"))
from locust import events  # noqa: E402
from locustfile import Client  # noqa: E402,F401  locust가 이 모듈의 User 클래스를 찾는다

_f = open(os.environ["LOAD_OUT"], "w", newline="")
_w = csv.writer(_f)
_w.writerow(["t", "name", "status", "ms"])


@events.request.add_listener
def _on_request(request_type, name, response_time, response_length, response=None, exception=None, **kw):
    status = getattr(response, "status_code", 0) if response is not None else 0
    _w.writerow([round(time.time(), 3), name, status, round(response_time)])


@events.quitting.add_listener
def _close(**kw):
    _f.close()
