"""v1 NER: 자체 학습한 klue/roberta-small 토큰 분류로 NAME·ADDRESS 위치를 찾는다.

학습: garim-train `notebooks/train_v1.ipynb` (라벨 O, B/I-NAME, B/I-ADDRESS, max_len 160).
토큰 라벨 → 글자 구간 변환은 노트북 `to_spans`와 같다. 그래야 valid 지표가 API에서도 같은 뜻이다.
기준선(공개 NER)도 같은 클래스로 돌린다. 다른 점은 창 크기뿐이다(app/main.py BASELINE_*).
torch·transformers는 v1·기준선일 때만 import한다(v0만 띄우는 사람은 안 깔아도 된다).
"""
import functools
import hashlib
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from app.regex_detect import _NORMALIZE

# 학습 max_len([CLS]·[SEP] 포함). 모델은 이보다 긴 입력으로 학습하지 않았다. 5,000자는 이 창 여러 개로 나눠 넣는다
WINDOW = 160
# 이웃 창과 겹치는 토큰 수. 창 끝 토큰은 한쪽 문맥이 잘려 있어서, 겹친 토큰은 창 가운데에 더 가까운 쪽 예측을 쓴다
STRIDE = 48
# 띄어쓰기 없이 붙여 쓴 낱말이 이 글자 수를 넘으면 토크나이저가 통째로 [UNK] 하나로 바꾼다(기본 100).
# 토큰화 시간이 낱말 길이 제곱으로 늘어서 더 올리지 않는다(5,000자 전부 1,000자 낱말일 때 0.4초)
MAX_WORD_CHARS = 1000


def verify(model_dir: Path, sums_file: Path) -> str:
    """레포에 고정한 SHA256SUMS와 모델 폴더를 대조한다. 파일이 다르거나, 빠지거나, 목록에 없는 파일이 끼면 멈춘다
    (added_tokens.json 같은 게 끼면 토크나이저가 그걸 읽어 토큰이 바뀐다). 가중치 sha256을 돌려준다."""
    want = {}
    for line in sums_file.read_text(encoding="utf-8").splitlines():
        h, name = line.split("  ", 1)
        want[name] = h
    extra = {p.name for p in model_dir.iterdir()} - set(want) - {"SHA256SUMS"}
    if extra:
        raise ValueError(f"목록에 없는 파일: {sorted(extra)}")
    for name, h in want.items():
        with open(model_dir / name, "rb") as f:
            if hashlib.file_digest(f, "sha256").hexdigest() != h:
                raise ValueError(f"sha256 불일치: {name}")
    return want["model.safetensors"]


# 전각 숫자·대시 → ASCII(정규식과 같은 표). 이름 사이 가운뎃점 ㆍ(호환 자모)는 뒤 이름 성과 붙어 한 토큰이 돼서 · 로
_MODEL_MAP = {**_NORMALIZE, ord("ㆍ"): "·"}


def model_input(text: str, single: set[str], alone) -> str:
    """모델에 넣을 사본. 한 낱말에 어휘에 없는 글자가 하나라도 끼면 낱말 전체가 [UNK] 토큰 하나가 돼서
    그 안의 이름을 모델이 못 본다("김민수님😊" → [UNK]). 그런 글자만 1:1로 바꾼다. 글자 수가 같아 위치는 원문 그대로다.
    alone(c): 토크나이저가 c를 지우거나 따로 떼는가. 그러면 [UNK]가 돼도 그 글자 하나뿐이라 그대로 둔다."""
    out = []
    for c in text.translate(_MODEL_MAP):
        if c in single or c.isspace():
            out.append(c)
        elif "가" <= c <= "힣":
            # 어휘에 없는 음절(윰·똠 등)은 받침을 뗀 음절로. 공백으로 바꾸면 이름이 쪼개져 덮음이 떨어진다
            # (지어낸 이름 300개 실측: 그대로 0.93, 공백 0.57, 받침 떼기 0.97)
            o = ord(c) - 0xAC00
            base = chr(0xAC00 + o - o % 28)
            out.append(base if base in single else "가")
        elif alone(c) or "\u1100" <= c <= "\u11ff":
            # 문장부호·한자는 토크나이저가 따로 떼고(李瑞妍 → 글자마다 토큰), 제어·제로폭 문자는 지운다.
            # 풀어 쓴(NFD) 자모는 공백으로 바꾸면 글 전체가 사라져서 그대로 둔다(README 한계)
            out.append(c)
        else:
            # 어휘에 없는 이모지·기호·호환 자모(ㅔ·ㅐ)·가나·원 문자(⑧) 등. 이름·주소 글자가 아니다
            out.append(" ")
    return "".join(out)


def _blank(gap: str) -> bool:
    # 공백, 또는 토크나이저가 지우는 제어·제로폭 문자(\u200b 등)뿐인가. 그 사이로 이름이 쪼개지면 다시 붙인다
    return all(c.isspace() or unicodedata.category(c) in ("Cc", "Cf") for c in gap)


def pick_labels(windows: list[list[tuple[int, int, str]]]) -> list[tuple[int, int, str]]:
    """창마다의 [(start, end, label)] → 토큰마다 label 하나. 여러 창에 든 토큰은 창 가장자리에서 가장 먼 창의 예측을 쓴다."""
    best = {}
    for toks in windows:
        for i, (s, e, label) in enumerate(toks):
            margin = min(i, len(toks) - 1 - i)
            if (s, e) not in best or margin > best[(s, e)][0]:
                best[(s, e)] = (margin, label)
    return [(s, e, label) for (s, e), (_, label) in sorted(best.items())]


def to_spans(text: str, tokens: list[tuple[int, int, str]]) -> list[dict]:
    """토큰 라벨 → 글자 구간. 같은 type 토큰이 공백만 사이에 두고 이어지면 한 구간으로 합친다(B/I는 구분하지 않음)."""
    spans = []
    for s, e, label in tokens:
        if label == "O":
            continue
        typ = label[2:]
        if spans and spans[-1]["type"] == typ and _blank(text[spans[-1]["end"]:s]):
            spans[-1]["end"] = e
        else:
            spans.append({"type": typ, "start": s, "end": e, "source": "ner"})
    return spans


class NerModel:
    def __init__(self, model_dir: Path, sums_file: Path, window: int = WINDOW, stride: int = STRIDE):
        self.sha256 = verify(model_dir, sums_file)
        self.window, self.stride = window, stride
        import torch
        from transformers import AutoModelForTokenClassification, AutoTokenizer
        from transformers.utils import logging as hf_logging

        hf_logging.disable_progress_bar()  # "Loading weights" 진행바가 JSON 아닌 줄로 로그에 섞인다
        self._torch = torch
        self.tok = AutoTokenizer.from_pretrained(model_dir)
        self.tok.backend_tokenizer.model.max_input_chars_per_word = MAX_WORD_CHARS
        self._single = {t for t in self.tok.get_vocab() if len(t) == 1}
        backend = self.tok.backend_tokenizer

        # 파이썬 unicodedata(3.12는 유니코드 15)로 판단하면 토크나이저와 어긋난다(이모지 U+1FAE9: 파이썬은 미할당,
        # 토크나이저는 기호로 보고 낱말 전체를 [UNK]로). 그래서 토크나이저에 직접 넣어 본다. 추론 스레드 하나만 부른다
        @functools.lru_cache(maxsize=65536)
        def alone(c: str) -> bool:
            words = [w for w, _ in backend.pre_tokenizer.pre_tokenize_str(backend.normalizer.normalize_str("a" + c + "a"))]
            return words in (["aa"], ["a", c, "a"])

        self._alone = alone
        self.model = AutoModelForTokenClassification.from_pretrained(model_dir).eval()
        self.id2label = self.model.config.id2label
        # 추론은 전용 스레드 하나에서만, 한 번에 하나씩 돌린다.
        # - 5,000자 한 건이 메모리를 약 0.4GB 더 쓴다. 동시에 여러 건 돌면 Fargate 2GB를 넘는다
        # - 요청 스레드(스레드풀 40개)에서 번갈아 돌리면 glibc가 스레드마다 메모리 영역을 따로 키워서, 순서대로 돌려도
        #   동시 요청이 몰릴 때 메모리가 계속 늘어 OOMKilled가 났다(gatekeeper 2라운드 실측: 8건×3번에 2GB)
        # - 1 vCPU라 동시에 돌려도 빨라지지 않는다
        self._worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ner")

    def predict(self, text: str) -> list[dict]:
        return self._worker.submit(self._predict, text).result()

    def _predict(self, text: str) -> list[dict]:
        enc = self.tok(model_input(text, self._single, self._alone), max_length=self.window, stride=self.stride, truncation=True, padding=True,
                       return_overflowing_tokens=True, return_offsets_mapping=True, return_tensors="pt")
        with self._torch.inference_mode():
            # 학습 때 모델에 넣은 것과 같은 두 칸만 넣는다
            logits = self.model(input_ids=enc["input_ids"], attention_mask=enc["attention_mask"]).logits
        preds = logits.argmax(-1).tolist()
        # 위치는 원문 글자(코드포인트) 기준. [CLS]·[SEP]·패딩은 (0, 0)이라 s < e에서 빠진다
        windows = [[(s, e, self.id2label[p]) for (s, e), p in zip(offs, row) if s < e]
                   for offs, row in zip(enc["offset_mapping"].tolist(), preds)]
        return to_spans(text, pick_labels(windows))
