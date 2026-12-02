"""v1(NER + 정규식) 테스트. 위쪽은 가짜 NER로 API 동작만, 아래쪽은 실제 모델 파일이 있을 때만 돈다."""
import hashlib
import json
import os
import subprocess
import sys
import uuid

import pytest
from fastapi.testclient import TestClient

import app.main as main
from app.main import app
from app.ner import model_input, pick_labels, to_spans, verify

client = TestClient(app)
SECRET = "010-1234-5678"
SPEC_TEXT = "계약자 김민수(010-1234-5678)는 서울특별시 강남구 테헤란로 123에 거주한다."


class FakeNer:
    sha256 = "4276eab495b5" + "0" * 52

    def __init__(self, spans):
        self.spans = spans

    def predict(self, text):
        return [dict(s, source="ner") for s in self.spans]


@pytest.fixture
def v1(monkeypatch):
    monkeypatch.setattr(main, "MODEL_VERSION", "v1")

    def use(spans):
        monkeypatch.setattr(main, "ner", None if spans is None else FakeNer(spans))
    return use


def last_log(capsys):
    out = capsys.readouterr()
    assert SECRET not in out.out + out.err
    return json.loads(out.out.strip().splitlines()[-1])


def test_health_v1(v1):
    v1(None)
    resp = client.get("/health")
    assert resp.status_code == 503
    assert resp.json() == {"status": "loading", "model_loaded": False, "model_version": "v1", "model_sha256": None}
    v1([])
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok", "model_loaded": True, "model_version": "v1", "model_sha256": "4276eab495b5"}


def test_mask_before_model_ready(v1, capsys):
    v1(None)
    rid = str(uuid.uuid4())
    for send in (lambda: client.post("/mask", json={"text": SECRET, "request_id": rid}),
                 lambda: client.post("/mask/file", files={"file": ("a.txt", SECRET.encode())}, data={"request_id": rid})):
        resp = send()
        assert resp.status_code == 503
        assert resp.json() == {"request_id": rid, "status": "FAILED", "error": {
            "code": "MODEL_NOT_READY", "message": "모델을 불러오는 중입니다. 잠시 후 다시 시도해 주세요."}}
        log = last_log(capsys)
        assert (log["http_status"], log["error_code"], log["model_version"]) == (503, "MODEL_NOT_READY", "v1")


def test_spec_example_v1(v1):
    # 명세 1절 예시 응답 그대로(NER이 이름·주소를 명세 위치로 찾았다고 치고)
    v1([{"type": "NAME", "start": 4, "end": 7}, {"type": "ADDRESS", "start": 24, "end": 42}])
    body = client.post("/mask", json={"text": SPEC_TEXT}).json()
    assert body["model_version"] == "v1"
    assert body["masked_text"] == "계약자 [이름]([전화번호])는 [주소]에 거주한다."
    assert body["entities"] == [{"type": "NAME", "start": 4, "end": 7, "source": "ner"},
                                {"type": "PHONE", "start": 8, "end": 21, "source": "regex"},
                                {"type": "ADDRESS", "start": 24, "end": 42, "source": "ner"}]
    assert body["entity_counts"] == {"NAME": 1, "PHONE": 1, "ADDRESS": 1}


def test_v1_does_not_use_address_regex(v1):
    v1([])
    body = client.post("/mask", json={"text": SPEC_TEXT}).json()
    assert [e["type"] for e in body["entities"]] == ["PHONE"]


def test_cut_regex_overlaps_spec_rule1():
    # 명세 규칙 1 예: NER ADDRESS 10~30, 정규식 PHONE 20~25 → ADDRESS 10~20, PHONE 20~25, ADDRESS 25~30
    text = "가" * 10 + "서울시강남구테헤란" + "로" + "01012" + "가나다라마" + "끝"
    regex = [{"type": "PHONE", "start": 20, "end": 25, "source": "regex"}]
    got = main.cut_regex_overlaps(text, [{"type": "ADDRESS", "start": 10, "end": 30, "source": "ner"}], regex)
    assert got == [{"type": "ADDRESS", "start": 10, "end": 20, "source": "ner"},
                   {"type": "ADDRESS", "start": 25, "end": 30, "source": "ner"}]


def test_cut_regex_overlaps_trims_and_drops():
    text = "주소 테헤란로 1 " + SECRET + " ) 끝"
    phone = text.index(SECRET)
    regex = [{"type": "PHONE", "start": phone, "end": phone + len(SECRET), "source": "regex"}]
    ner = [{"type": "ADDRESS", "start": 3, "end": phone + len(SECRET) + 3, "source": "ner"},  # "테헤란로 1 …… )"
           {"type": "NAME", "start": phone, "end": phone + 4, "source": "ner"}]  # 정규식 안에 통째로 든 구간
    got = main.cut_regex_overlaps(text, ner, regex)
    # 앞 조각 "테헤란로 1 "은 끝 공백을 떼고, 뒤 조각 " )"는 글자가 없어 버린다. 정규식 안에 든 NER은 사라진다
    assert got == [{"type": "ADDRESS", "start": 3, "end": phone - 1, "source": "ner"}]
    body = main.apply_masks(text, main.merge_same_type(text, regex + got))
    assert body == "주소 [주소] [전화번호] ) 끝"


def test_rule1_on_api_path(v1):
    # 가짜 NER이 전화번호까지 이름으로 잡아도 응답 구간은 겹치지 않고, 전화 부분은 정규식이 가져간다
    v1([{"type": "NAME", "start": 4, "end": 21}, {"type": "ADDRESS", "start": 24, "end": 42}])
    body = client.post("/mask", json={"text": SPEC_TEXT}).json()
    ents = body["entities"]
    assert all(a["end"] <= b["start"] for a, b in zip(ents, ents[1:]))
    assert [(e["type"], e["start"], e["end"], e["source"]) for e in ents] == [
        ("NAME", 4, 8, "ner"), ("PHONE", 8, 21, "regex"), ("ADDRESS", 24, 42, "ner")]
    assert body["masked_text"] == "계약자 [이름][전화번호])는 [주소]에 거주한다."


def test_mask_file_runs_model_off_event_loop(v1):
    # async 핸들러가 추론을 이벤트 루프에서 돌리면 그동안 헬스 체크까지 모든 요청이 멈춘다
    import asyncio

    class LoopCheck(FakeNer):
        def predict(self, text):
            with pytest.raises(RuntimeError):
                asyncio.get_running_loop()
            return []

    v1([])
    main.ner = LoopCheck([])
    assert client.post("/mask/file", files={"file": ("a.txt", "안녕".encode())}).status_code == 200
    assert client.post("/mask", json={"text": "안녕"}).status_code == 200


def test_ner_error_hides_input(v1, capsys):
    class Boom:
        def predict(self, text):
            raise RuntimeError("bad: " + text)

    v1([])
    main.ner = Boom()
    resp = client.post("/mask", json={"text": SECRET})
    assert resp.status_code == 500 and SECRET not in resp.text
    assert last_log(capsys)["exception"] == "RuntimeError"


def test_load_failure_exits(monkeypatch, tmp_path, capsys):
    class Exited(Exception):
        pass

    def fake_exit(code):
        raise Exited(code)

    monkeypatch.setattr(main.os, "_exit", fake_exit)
    monkeypatch.setattr(main, "MODEL_VERSION", "v1")
    monkeypatch.setattr(main, "MODEL_DIR", tmp_path)  # 모델 파일 없음
    monkeypatch.setattr(main, "ner", None)
    with pytest.raises(Exited, match="1"):
        main.load_ner()
    assert main.ner is None
    log = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert (log["event"], log["exception"]) == ("MODEL_LOAD_FAILED", "FileNotFoundError")


def test_verify(tmp_path):
    d = tmp_path / "model"
    d.mkdir()
    (d / "model.safetensors").write_bytes(b"w")
    (d / "config.json").write_bytes(b"c")
    (d / "SHA256SUMS").write_text("S3에서 같이 받는 목록 파일은 있어도 된다")
    good = hashlib.sha256(b"w").hexdigest()
    sums = tmp_path / "SUMS"
    sums.write_text(f"{good}  model.safetensors\n{hashlib.sha256(b'c').hexdigest()}  config.json\n")
    assert verify(d, sums) == good
    (d / "added_tokens.json").write_text("{}")  # 목록에 없는 파일: 토크나이저가 읽어 토큰이 바뀐다
    with pytest.raises(ValueError, match="added_tokens.json"):
        verify(d, sums)
    (d / "added_tokens.json").unlink()
    (d / "config.json").write_bytes(b"x")
    with pytest.raises(ValueError, match="config.json"):
        verify(d, sums)
    (d / "config.json").unlink()
    with pytest.raises(FileNotFoundError):
        verify(d, sums)


ALONE = set("!·\u200b").__contains__  # 토크나이저가 지우거나 따로 떼는 글자(실제 판정은 test_real_alone)


def test_model_input_keeps_length():
    single = set("김민수님 연락주세요가유또테헤란로123-")
    text = "김민수님😊 연락 주세요 김윰 똠 １２３－"
    got = model_input(text, single, ALONE)
    assert len(got) == len(text)
    # 이모지 → 공백, 어휘에 없는 음절은 받침을 뗀 음절(윰→유, 똠→또), 전각 숫자·대시 → ASCII
    assert got == "김민수님  연락 주세요 김유 또 123-"
    assert model_input("뷁", set(), ALONE) == "가"  # 받침을 떼도 어휘에 없으면 "가"
    # 어휘에 없고 따로 떼이지도 않는 글자(호환 자모·가나·원 문자·라틴)는 공백. 떼이거나 지워지는 글자·풀어 쓴 자모는 그대로
    assert model_input("ㅔアⓐ⑧é", set(), ALONE) == "     "
    assert model_input("!·\u200b\u1100\u1161", set(), ALONE) == "!·\u200b\u1100\u1161"
    assert model_input("김민수ㆍ이영희", set("김민수이영희ㆍ"), ALONE) == "김민수·이영희"  # 어휘에 있어도 ㆍ → ·


def test_pick_labels_prefers_window_center():
    # 토큰 (6,7)은 창 1에서 끝(여유 0), 창 2에서 가운데(여유 1) → 창 2 예측. (4,5)는 창 1에서 여유 1, 창 2에서 0 → 창 1
    w1 = [(0, 1, "O"), (2, 3, "O"), (4, 5, "B-NAME"), (6, 7, "O")]
    w2 = [(4, 5, "O"), (6, 7, "I-NAME"), (8, 9, "O")]
    assert pick_labels([w1, w2]) == [(0, 1, "O"), (2, 3, "O"), (4, 5, "B-NAME"), (6, 7, "I-NAME"), (8, 9, "O")]


def test_to_spans_merges_like_notebook():
    text = "김 민수 와 이영희, 서울"
    toks = [(0, 1, "B-NAME"), (2, 4, "I-NAME"), (5, 6, "O"), (7, 10, "B-NAME"), (10, 11, "O"), (12, 14, "B-ADDRESS")]
    assert to_spans(text, toks) == [{"type": "NAME", "start": 0, "end": 4, "source": "ner"},
                                    {"type": "NAME", "start": 7, "end": 10, "source": "ner"},
                                    {"type": "ADDRESS", "start": 12, "end": 14, "source": "ner"}]


def test_to_spans_joins_across_zero_width():
    # 토크나이저는 \u200b를 지운다. 그 사이로 쪼개진 이름은 다시 붙인다(채점 정답 4~9를 한 구간으로 덮게)
    text = "계약자 김\u200b민\u200b수는"
    toks = [(4, 5, "B-NAME"), (6, 7, "I-NAME"), (8, 9, "I-NAME"), (9, 10, "O")]
    assert to_spans(text, toks) == [{"type": "NAME", "start": 4, "end": 9, "source": "ner"}]
    assert len(to_spans("김😀수", [(0, 1, "B-NAME"), (2, 3, "B-NAME")])) == 2  # 이모지는 공백이 아니다


def test_bad_model_version_refuses_to_start():
    env = dict(os.environ, MODEL_VERSION="v2")
    proc = subprocess.run([sys.executable, "-c", "import app.main"], env=env, capture_output=True, text=True,
                          cwd=main.API_DIR)
    assert proc.returncode != 0 and "MODEL_VERSION" in proc.stderr


# ---- 실제 v1 모델 (api/models/pii-ner/v1/에 받아 둔 경우만) ----

def _real_available():
    try:
        import torch, transformers  # noqa: F401
    except ImportError:
        return False
    return (main.MODEL_DIR / "model.safetensors").exists()


real = pytest.mark.skipif(not _real_available(), reason="v1 모델 파일 또는 torch·transformers 없음")


@pytest.fixture(scope="module")
def real_ner():
    from app.ner import NerModel
    return NerModel(main.MODEL_DIR, main.MODEL_SUMS)


@pytest.fixture
def real_v1(monkeypatch, real_ner):
    monkeypatch.setattr(main, "MODEL_VERSION", "v1")
    monkeypatch.setattr(main, "ner", real_ner)
    return real_ner


def covers(spans, typ, start, end):
    return any(s["type"] == typ and s["start"] <= start and s["end"] >= end for s in spans)


def assert_well_formed(text, spans):
    for s in spans:
        assert 0 <= s["start"] < s["end"] <= len(text)
        piece = text[s["start"]:s["end"]]
        assert piece == piece.strip()
    assert all(a["end"] <= b["start"] for a, b in zip(spans, spans[1:]))


@real
def test_real_sha_matches_pinned(real_ner):
    assert real_ner.sha256.startswith("4276eab495b5")


@real
def test_real_spec_example(real_v1):
    body = client.post("/mask", json={"text": SPEC_TEXT}).json()
    assert body["masked_text"] == "계약자 [이름]([전화번호])는 [주소]에 거주한다."
    assert covers(body["entities"], "NAME", 4, 7) and covers(body["entities"], "ADDRESS", 24, 42)


FILLER = "오늘 회의는 예정대로 진행되었고 다음 일정은 추후 공지한다. "


@real
@pytest.mark.parametrize("j", range(70, 95))
def test_real_found_at_every_window_offset(real_ner, j):
    # 문장을 토큰 하나씩 밀어 첫 창의 겹침 구간(창 끝 48토큰)을 지나가게 한다. "그리고"는 토큰 1개.
    # STRIDE=0(겹침 없음)이면 j=77~80에서 주소가 창 경계에서 잘려 실패한다(dev 검수 실측)
    prefix = FILLER * 4 + "그리고 " * j
    text = prefix + SPEC_TEXT + " " + FILLER * 4
    spans = real_ner.predict(text)
    assert_well_formed(text, spans)
    base = len(prefix)
    assert covers(spans, "NAME", base + 4, base + 7) and covers(spans, "ADDRESS", base + 24, base + 42)


@real
def test_real_codepoint_offsets(real_ner):
    text = "😀😀\r\n" + SPEC_TEXT
    spans = real_ner.predict(text)
    assert covers(spans, "NAME", 8, 11) and text[8:11] == "김민수"


@real
@pytest.mark.parametrize("text, typ, target", [
    # 어휘에 없는 글자가 붙어 낱말 전체가 [UNK]가 되던 꼴(gatekeeper 검수 실측: 전부 노출됐음)
    ("담당자 김민수님😊 연락 주세요.", "NAME", "김민수"),
    # 어휘에 없는 호환 자모가 붙은 오타(gatekeeper 2라운드 실측: 전부 노출됐음)
    ("담당자 김민수ㅔ 연락 부탁드려요", "NAME", "김민수"),
    ("배송지는 서울특별시 강남구 테헤란로 123ㅔ 로 보내 주세요", "ADDRESS", "서울특별시 강남구 테헤란로 123"),
    ("고객 김윰희님께서 환불을 요청하셨습니다.", "NAME", "김윰희"),
    ("계약자 김\u200b민\u200b수는 서울특별시 강남구 테헤란로 123에 거주한다.", "NAME", "김\u200b민\u200b수"),
    ("배송지는 서울특별시 마포구 월드컵북로 １２３ 입니다.", "ADDRESS", "서울특별시 마포구 월드컵북로 １２３"),
    # 어휘 밖 한자를 공백으로 바꾸던 판에서 이름이 통째로 노출됐다(dev 2라운드 실측)
    ("성명: 李瑞妍 생년월일 1990년", "NAME", "李瑞妍"),
    # 유니코드 16 이모지. 파이썬 3.12는 미할당으로 보는데 토크나이저는 기호로 봐서 낱말 전체가 [UNK]였다(dev 2라운드: 100/100 노출)
    ("담당자 박서준님\U0001fae9 연락 주세요", "NAME", "박서준"),
    # 토크나이저가 지우지도 떼지도 않는 서식 문자(U+0890)
    ("담당자 박서준님\u0890 연락 주세요", "NAME", "박서준"),
    # 띄어쓰기 없이 100자 넘게 붙여 쓴 문장(토크나이저 기본 한도 100자를 넘으면 통째로 [UNK] 하나)
    # ("고객이서준님"은 "고객이 서준님"으로도 읽혀서 쓰지 않는다)
    ("상담기록입니다오늘오전에고객박서준님께서전화하셔서택배가아직도착하지않았다고하셨고배송상태를확인해보니물류센터에서"
     "지연되고있어서내일까지는도착할예정이라고안내해드렸으며추가로문의하실내용이있으시면다시연락주시기로했습니다", "NAME", "박서준"),
])
def test_real_oov_words(real_ner, text, typ, target):
    spans = real_ner.predict(text)
    assert_well_formed(text, spans)
    start = text.index(target)
    assert covers(spans, typ, start, start + len(target)), [(s["type"], text[s["start"]:s["end"]]) for s in spans]
    # 한 구간이 문장 전체를 먹지 않는다([UNK] 하나를 통째로 이름으로 찍던 꼴)
    assert all(s["end"] - s["start"] < 40 for s in spans)


@real
def test_real_alone(real_ner):
    # 한자·문장부호는 떼고, 제로폭·대체 문자(U+FFFD)는 지우니 그대로. 새 이모지·U+0890은 낱말에 붙어 [UNK]를 만드니 공백
    keep, blank = "李!\u200b\ufffd", "\U0001fae9\u0890😊"
    assert model_input(keep + blank, real_ner._single, real_ner._alone) == keep + " " * len(blank)


@real
@pytest.mark.parametrize("unit", [FILLER, "漢", ".", "😀 ", "가나다라마바사 ", "1 "])
def test_real_5000_chars(real_v1, unit):
    # 5,000자. 漢·"."은 글자마다 토큰 하나라 창이 가장 많다(46개). 지연은 환경마다 달라 단언하지 않는다(README에 실측)
    text = (unit * (5000 // len(unit) + 1))[:5000]
    resp = client.post("/mask", json={"text": text})
    assert resp.status_code == 200
    body = resp.json()
    assert_well_formed(text, [e for e in body["entities"] if e["source"] == "ner"])
