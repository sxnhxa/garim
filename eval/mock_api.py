"""채점 스크립트 테스트용 가짜 API (정규식만, 표준 라이브러리).

선우 님의 v0 API가 나오기 전에 score.py가 끝까지 도는지 확인하는 용도입니다.
실제 v0이 아니므로 **이 점수는 보고에 쓰지 않습니다.**

    python eval/mock_api.py            # http://localhost:8000
    python eval/score.py --data <평가셋.jsonl> --name mock-A

명세 v0.2의 /health, /mask 응답 형식만 흉내 냅니다. 받은 텍스트는 로그에 남기지 않습니다.
"""

import json
import re
import sys
import time
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LABEL = {"NAME": "[이름]", "ADDRESS": "[주소]", "RRN": "[주민등록번호]",
         "PHONE": "[전화번호]", "EMAIL": "[이메일]", "ACCOUNT": "[계좌번호]"}

PATTERNS = [  # 앞에 있을수록 우선
    ("EMAIL", re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")),
    ("RRN", re.compile(r"(?<!\d)\d{6}[- ]?[1-4]\d{6}(?!\d)")),
    ("PHONE", re.compile(r"(?<!\d)(?:01[016789]|0[2-6]\d?)[-. ]?\d{3,4}[-. ]?\d{4}(?!\d)")),
    ("ACCOUNT", re.compile(r"(?<!\d)\d{2,6}(?:[- ]\d{2,7}){1,3}(?!\d)|(?<!\d)\d{10,14}(?!\d)")),
]
ACCOUNT_CONTEXT = re.compile(r"계좌|입금|이체|은행|뱅크|농협|신한|국민|우리|기업")


def detect(text):
    taken, ents = [], []
    for typ, pat in PATTERNS:
        for m in pat.finditer(text):
            s, e = m.span()
            if any(s < te and ts < e for ts, te in taken):
                continue
            if typ == "ACCOUNT" and not ACCOUNT_CONTEXT.search(text[max(0, s - 15):s]):
                continue
            taken.append((s, e))
            ents.append({"type": typ, "start": s, "end": e, "source": "regex"})
    return sorted(ents, key=lambda x: x["start"])


def mask(text, ents):
    out, last = [], 0
    for e in ents:
        out += [text[last:e["start"]], LABEL[e["type"]]]
        last = e["end"]
    return "".join(out + [text[last:]])


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):  # 기본 로그 끔 (경로만이라도 남기지 않음)
        pass

    def send(self, code, body):
        raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def fail(self, code, err, msg):
        self.send(code, {"request_id": str(uuid.uuid4()), "status": "FAILED",
                         "error": {"code": err, "message": msg}})

    def do_GET(self):
        if self.path == "/health":
            return self.send(200, {"status": "ok", "model_loaded": True,
                                   "model_version": "mock", "model_sha256": None})
        self.fail(404, "RESULT_NOT_FOUND", "로컬 모드에서는 조회 기록이 없습니다.")

    def do_POST(self):
        if self.path != "/mask":
            return self.fail(404, "INVALID_REQUEST", "지원하지 않는 경로입니다.")
        t0 = time.perf_counter()
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
            text = body["text"]
            assert isinstance(text, str)
        except Exception:
            return self.fail(422, "INVALID_REQUEST", "요청 형식이 올바르지 않습니다.")
        if not text.strip():
            return self.fail(422, "EMPTY_TEXT", "텍스트가 비어 있습니다.")
        if len(text) > 5000:
            return self.fail(422, "TEXT_TOO_LONG", "텍스트는 5,000자 이하여야 합니다.")
        ents = detect(text)
        counts = {}
        for e in ents:
            counts[e["type"]] = counts.get(e["type"], 0) + 1
        self.send(200, {
            "request_id": body.get("request_id") or str(uuid.uuid4()),
            "status": "SUCCESS", "model_version": "mock",
            "masked_text": mask(text, ents), "entities": ents, "entity_counts": counts,
            "char_count": len(text), "latency_ms": round((time.perf_counter() - t0) * 1000),
            "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        })


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8000
    print(f"mock API: http://localhost:{port}  (Ctrl+C로 종료)")
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
