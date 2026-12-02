"""score.py 판정 규칙 테스트 (명세 7절). 가짜 위치값만 사용.

    python -m unittest discover -s eval/tests
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from score import score_all, score_doc  # noqa: E402


def E(t, s, e):
    return {"type": t, "start": s, "end": e}


class TestRecall(unittest.TestCase):
    def test_exact_match(self):
        st, errs = score_doc([E("NAME", 4, 7)], [E("NAME", 4, 7)])
        self.assertEqual(st["NAME"]["tp_gold"], 1)
        self.assertEqual(errs, [])

    def test_wider_prediction_is_correct(self):
        # 정답 "테헤란로 123", 예측 "테헤란로 123에" → 맞음
        st, _ = score_doc([E("ADDRESS", 10, 18)], [E("ADDRESS", 10, 19)])
        self.assertEqual(st["ADDRESS"]["tp_gold"], 1)

    def test_split_predictions_combined(self):
        # 예측 두 개가 맞닿아 정답 전체를 덮으면 맞음
        st, _ = score_doc([E("ADDRESS", 0, 20)], [E("ADDRESS", 0, 12), E("ADDRESS", 12, 20)])
        self.assertEqual(st["ADDRESS"]["tp_gold"], 1)

    def test_partial_cover_is_wrong(self):
        st, errs = score_doc([E("ADDRESS", 0, 20)], [E("ADDRESS", 0, 15)])
        self.assertEqual(st["ADDRESS"]["tp_gold"], 0)
        self.assertEqual(errs[0]["kind"], "partial")

    def test_gap_between_predictions_is_wrong(self):
        st, _ = score_doc([E("ADDRESS", 0, 20)], [E("ADDRESS", 0, 10), E("ADDRESS", 11, 20)])
        self.assertEqual(st["ADDRESS"]["tp_gold"], 0)

    def test_wrong_type(self):
        # 계좌를 전화번호로 가림 → 재현율 X (type이 달라서)
        st, errs = score_doc([E("ACCOUNT", 5, 22)], [E("PHONE", 5, 22)])
        self.assertEqual(st["ACCOUNT"]["tp_gold"], 0)
        kinds = {e["kind"] for e in errs}
        self.assertIn("wrong_type", kinds)
        self.assertIn("fp_type", kinds)

    def test_miss(self):
        st, errs = score_doc([E("RRN", 0, 14)], [])
        self.assertEqual(st["RRN"]["gold"], 1)
        self.assertEqual(errs[0]["kind"], "miss")


class TestPrecision(unittest.TestCase):
    def test_false_positive(self):
        st, errs = score_doc([], [E("PHONE", 0, 9)])  # 예: 대표번호
        self.assertEqual(st["PHONE"]["fp"], 1)
        self.assertEqual(errs[0]["kind"], "false_pos")

    def test_corp_number_ignored(self):
        # 법인등록번호를 RRN으로 가려도 틀리지 않음 (정밀도 계산 제외)
        st, errs = score_doc([], [E("RRN", 10, 24)], ignore=[E("CORP", 10, 24)])
        self.assertEqual(st["RRN"]["pred"], 0)
        self.assertEqual(st["RRN"]["ignored"], 1)
        self.assertEqual(errs, [])

    def test_overlap_counts_as_correct(self):
        st, _ = score_doc([E("NAME", 4, 7)], [E("NAME", 3, 6)])
        self.assertEqual(st["NAME"]["tp_pred"], 1)


class TestSummary(unittest.TestCase):
    def test_scores_and_targets(self):
        docs = [
            {"id": "x1", "entities": [E("PHONE", 0, 13), E("NAME", 20, 23)], "ignore": []},
            {"id": "x2", "entities": [E("PHONE", 0, 13)], "ignore": []},
        ]
        preds = {"x1": [E("PHONE", 0, 13), E("NAME", 20, 23)], "x2": [E("EMAIL", 30, 40)]}
        r = score_all(docs, preds)
        self.assertEqual(r["scores"]["PHONE"]["recall"], 0.5)
        self.assertFalse(r["scores"]["PHONE"]["pass"])
        self.assertTrue(r["scores"]["NAME"]["pass"])
        self.assertEqual(r["scores"]["EMAIL"]["precision"], 0.0)
        self.assertIsNone(r["scores"]["RRN"]["recall"])
        self.assertEqual(r["error_counts"]["PHONE"], {"miss": 1})


class TestRobustness(unittest.TestCase):
    def test_missing_prediction_reported(self):
        docs = [{"id": "x1", "text": "가" * 10, "entities": [E("NAME", 0, 3)], "ignore": []}]
        r = score_all(docs, {})
        self.assertEqual(r["missing_pred"], ["x1"])
        self.assertEqual(r["scores"]["NAME"]["recall"], 0.0)

    def test_invalid_prediction_excluded(self):
        docs = [{"id": "x1", "text": "가" * 10, "entities": [], "ignore": []}]
        bad = [E("PHONE", 8, 4), E("PHONE", 5, 99), E("CAR", 0, 2), {"type": "NAME"}]
        r = score_all(docs, {"x1": bad})
        self.assertEqual(len(r["invalid_pred"]), 4)
        self.assertEqual(r["scores"]["ALL"]["pred"], 0)

    def test_connection_error_does_not_crash(self):
        from score import predict
        preds, _, _, failed = predict("http://127.0.0.1:9", [{"id": "x1", "text": "가나다"}], retries=1, wait=0)
        self.assertEqual(preds, {"x1": []})
        self.assertEqual(failed[0]["code"], "CONNECTION_ERROR")

    def test_retries_busy_and_non_json_then_succeeds(self):
        # 명세 v0.3: 503 SERVER_BUSY(+Retry-After), ALB 502(본문 JSON 아님)는 다시 보내고 빈 예측으로 세지 않음
        import score
        ok = {"status": "SUCCESS", "model_version": "v1", "latency_ms": 3, "entities": [E("NAME", 0, 2)]}
        replies = iter([(503, {"error": {"code": "SERVER_BUSY"}}, 0), (502, {}, None), (200, ok, None)])
        orig = score.http_json
        score.http_json = lambda *a, **k: next(replies)
        try:
            preds, versions, _, failed = score.predict("http://x", [{"id": "x1", "text": "가나다"}], wait=0)
        finally:
            score.http_json = orig
        self.assertEqual(failed, [])
        self.assertEqual(preds["x1"], [E("NAME", 0, 2)])
        self.assertEqual(versions["v1"], 1)

    def test_input_error_not_retried(self):
        import score
        calls = []
        orig = score.http_json
        score.http_json = lambda *a, **k: calls.append(1) or (422, {"error": {"code": "EMPTY_TEXT"}}, None)
        try:
            preds, _, _, failed = score.predict("http://x", [{"id": "x1", "text": ""}], wait=0)
        finally:
            score.http_json = orig
        self.assertEqual(len(calls), 1)
        self.assertEqual(failed[0]["code"], "EMPTY_TEXT")


if __name__ == "__main__":
    unittest.main()
