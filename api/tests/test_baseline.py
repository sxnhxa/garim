"""기준선(공개 NER의 PS + v0 정규식) 테스트. 위쪽은 가짜 NER, 아래쪽은 HF 캐시에 고정 커밋이 받아져 있을 때만 돈다."""
import json
import os
import subprocess
import sys
import threading
import uuid

import pytest
from fastapi.testclient import TestClient

import app.main as main
from app.main import app

client = TestClient(app)


class FakeNer:
    sha256 = "c7613112988b" + "0" * 52

    def __init__(self, spans):
        self.spans = spans

    def predict(self, text):
        return [dict(s, source="ner") for s in self.spans]


@pytest.fixture
def baseline(monkeypatch):
    monkeypatch.setattr(main, "MODEL_VERSION", "baseline")

    def use(spans):
        monkeypatch.setattr(main, "ner", None if spans is None else FakeNer(spans))
    return use


def mask(text):
    resp = client.post("/mask", json={"text": text})
    assert resp.status_code == 200
    body = resp.json()
    return body["masked_text"], [(e["type"], e["start"], e["end"], e["source"]) for e in body["entities"]]


def test_baseline_version_starts():
    env = dict(os.environ, MODEL_VERSION="baseline")
    proc = subprocess.run([sys.executable, "-c", "import app.main"], env=env, capture_output=True, cwd=main.API_DIR)
    assert proc.returncode == 0


def test_health_and_not_ready(baseline):
    baseline(None)
    resp = client.get("/health")
    assert resp.status_code == 503
    assert resp.json()["model_version"] == "baseline"
    rid = str(uuid.uuid4())
    resp = client.post("/mask", json={"text": "김민수", "request_id": rid})
    assert resp.status_code == 503 and resp.json()["error"]["code"] == "MODEL_NOT_READY"
    baseline([])
    assert client.get("/health").json() == {"status": "ok", "model_loaded": True, "model_version": "baseline",
                                            "model_sha256": "c7613112988b"}


def test_only_ps_becomes_name(baseline):
    # 공개 모델은 15개 태그를 낸다. PS만 NAME이 되고, 나머지(LC·QT·OG·CV)는 버린다(안 버리면 LABELS에서 KeyError → 500)
    text = "홍길동 고객님 010-1234-5678로 연락 주세요."
    baseline([{"type": "PS", "start": 0, "end": 3}, {"type": "QT", "start": 8, "end": 21},
              {"type": "LC", "start": 0, "end": 1}, {"type": "OG", "start": 4, "end": 7}, {"type": "CV", "start": 22, "end": 24}])
    assert mask(text) == ("[이름] 고객님 [전화번호]로 연락 주세요.",
                          [("NAME", 0, 3, "ner"), ("PHONE", 8, 21, "regex")])


def test_address_regex_still_runs(baseline):
    baseline([])
    masked, ents = mask("계약자 김민수(010-1234-5678)는 서울특별시 강남구 테헤란로 123에 거주한다.")
    assert [e[0] for e in ents] == ["PHONE", "ADDRESS"]


def test_name_inside_road_name_does_not_expose_address(baseline):
    # 기준선 모델은 "세종대로"의 "세종"을 PS로 잡는다. 이름을 주소보다 앞세우면 주소 후보가 버려져 "[이름]대로 175"가 된다
    baseline([{"type": "PS", "start": 0, "end": 2}])
    assert mask("세종대로 175로 보내 주세요.") == ("[주소]로 보내 주세요.", [("ADDRESS", 0, 8, "regex")])


def test_address_regex_wins_over_name(baseline):
    # 규칙 1: 주소 정규식이 '구'로 끝나는 이름까지 넓게 잡으면 이름은 주소로 가려진다(노출 없음, NAME 칸은 wrong_type)
    baseline([{"type": "PS", "start": 4, "end": 7}])
    assert mask("수령인 이민구 서울 강남구 테헤란로 123") == ("수령인 [주소]", [("ADDRESS", 4, 23, "regex")])


def test_name_cut_by_number_regex(baseline):
    baseline([{"type": "PS", "start": 0, "end": 10}])
    assert mask("김민수010-1234-5678") == ("[이름][전화번호]", [("NAME", 0, 3, "ner"), ("PHONE", 3, 16, "regex")])


def test_separators_only(baseline):
    baseline([])
    assert mask(".\n\n!") == (".\n\n!", [])


@pytest.mark.parametrize("version, starts", [("baseline", True), ("v1", True), ("v0", False)])
def test_lifespan_starts_loading(monkeypatch, version, starts):
    # 서버가 뜰 때 v1·기준선만 백그라운드 적재를 시작한다(v0은 모델이 없다)
    started = threading.Event()
    monkeypatch.setattr(main, "MODEL_VERSION", version)
    monkeypatch.setattr(main, "load_ner", started.set)
    with TestClient(app):
        pass
    assert started.wait(5) if starts else not started.is_set()


def test_baseline_load_failure_exits(monkeypatch, tmp_path, capsys):
    class Exited(Exception):
        pass

    def fake_exit(code):
        raise Exited(code)

    (tmp_path / "config.json").write_text("{}", encoding="utf-8")  # 고정한 sha256과 다른 파일
    monkeypatch.setattr(main.os, "_exit", fake_exit)
    monkeypatch.setattr(main, "MODEL_VERSION", "baseline")
    monkeypatch.setattr(main, "baseline_dir", lambda: tmp_path)
    monkeypatch.setattr(main, "ner", None)
    with pytest.raises(Exited, match="1"):
        main.load_ner()
    assert main.ner is None
    log = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert (log["event"], log["model_version"]) == ("MODEL_LOAD_FAILED", "baseline")


# ---- 실제 기준선 모델 (HF 캐시에 고정 커밋이 받아져 있을 때만) ----

def _cached_dir():
    try:
        import torch, transformers  # noqa: F401
        from huggingface_hub import snapshot_download
        files = [line.split("  ", 1)[1] for line in main.BASELINE_SUMS.read_text(encoding="utf-8").splitlines()]
        return snapshot_download(main.BASELINE_REPO, revision=main.BASELINE_REV, allow_patterns=files, local_files_only=True)
    except Exception:
        return None


real = pytest.mark.skipif(_cached_dir() is None, reason="기준선 모델 캐시 또는 torch·transformers 없음")


@pytest.fixture(scope="module")
def real_ner():
    # 서버와 같은 적재 경로(load_ner → baseline_dir)로 띄운다. 창 크기 설정이 빠지면 아래 예시가 깨진다
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(main, "MODEL_VERSION", "baseline")
        mp.setattr(main, "ner", None)
        # 적재 실패면 load_ner가 os._exit로 pytest까지 통째로 끝낸다(요약도 이유도 없이). 실패로 바꿔 보이게 한다
        mp.setattr(main.os, "_exit", lambda code: pytest.fail("기준선 모델 적재 실패(위 MODEL_LOAD_FAILED 로그)"))
        main.load_ner()
        return main.ner


@pytest.fixture
def real_baseline(monkeypatch, real_ner):
    monkeypatch.setattr(main, "MODEL_VERSION", "baseline")
    monkeypatch.setattr(main, "ner", real_ner)
    return real_ner


@real
def test_real_sha_matches_pinned(real_ner):
    assert real_ner.sha256.startswith("c7613112988b")


@real
@pytest.mark.parametrize("text, want", [
    # 160토큰 창으로 한 번에 넣으면 둘째 문장 이름을 놓치고 "과장이"의 "이"를 PS로 잡던 문장
    ("김서연 과장이 왔습니다. 박지훈 과장이 갔습니다.", "[이름] 과장이 왔습니다. [이름] 과장이 갔습니다."),
    ("홍길동 고객님 010-1234-5678로 연락 주세요. 주소는 서울특별시 종로구 세종대로 175입니다.",
     "[이름] 고객님 [전화번호]로 연락 주세요. 주소는 [주소]입니다."),
    # 마침표 없는 글
    ("이번 건은 고객이 직접 오셨어요 김민준 님이요 내일은 박서연 대리가 맡아요", "이번 건은 고객이 직접 오셨어요 [이름] 님이요 내일은 [이름] 대리가 맡아요"),
    ("  김서연님😊 왔어요.\r\n\r\n박지훈 과장이 갔습니다!! 최유나?", "  [이름]님😊 왔어요.\r\n\r\n[이름] 과장이 갔습니다!! [이름]?"),
])
def test_real_examples(real_baseline, text, want):
    assert mask(text)[0] == want


@real
@pytest.mark.parametrize("text, name", [
    # 창을 v1처럼 160토큰으로 두면 놓치는 이름(가짜 글 실측에서 고른 예)
    ("담당자 이병철 과장이 오늘 회의를 진행했습니다 이번 건은 박성수 대리가 맡기로 했고 지정수 팀장님께 보고드렸어요 작성자 김영미 "
     "검토자 한성호 김병철 님께서 문의하신 내용 답변드립니다 담당자 이아름 과장이", "지정수"),
])
def test_real_window_setting_matters(real_baseline, text, name):
    # 가짜 글 실측(api/README.md "기준선")으로 고른 8토큰 창 설정이 빠지면 깨진다
    _, ents = mask(text)
    s = text.index(name)
    assert any(t == "NAME" and a <= s and s + len(name) <= b for t, a, b, _ in ents)


@real
@pytest.mark.parametrize("unit", ["담당자 김서연 과장이 테헤란로 123에서 회의했습니다. ", "가나다라마바사 ", "a.", "😀 ", "漢"])
def test_real_5000_chars(real_baseline, unit):
    # "漢"은 글자 하나가 토큰 하나라 창이 가장 많아지는 경우
    text = (unit * (5000 // len(unit) + 1))[:5000]
    masked, ents = mask(text)
    for _, s, e, _ in ents:
        assert 0 <= s < e <= len(text)
        assert text[s:e] == text[s:e].strip()
    assert all(a[2] <= b[1] for a, b in zip(ents, ents[1:]))
