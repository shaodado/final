# -*- coding: utf-8 -*-
"""
混合式協同過濾選課推薦引擎 (recommender.py) 離線單元測試
完全使用記憶體 Mock DB，不會存取或修改正式 MongoDB Atlas 資料庫。
"""

import unittest
from typing import Any, Dict, List

from recommender import (
    HybridCourseRecommender,
    extract_quiz_profile,
    normalize_course_key,
)


class _MockCollection:
    def __init__(self, docs: List[Dict[str, Any]]) -> None:
        self._docs = docs

    def find(self, query: Dict[str, Any] = None, projection: Dict[str, Any] = None):
        return list(self._docs)


class _MockDB:
    def __init__(
        self,
        courses: List[Dict[str, Any]] = None,
        evaluations: List[Dict[str, Any]] = None,
        records: List[Dict[str, Any]] = None,
    ) -> None:
        self._cols = {
            "COURSE": _MockCollection(courses if courses is not None else []),
            "COURSE_EVALUATION": _MockCollection(evaluations if evaluations is not None else []),
            "STUDENT_ACADEMIC_RECORD": _MockCollection(records if records is not None else []),
        }

    def __getitem__(self, name: str) -> _MockCollection:
        return self._cols[name]


class TestHybridCourseRecommender(unittest.TestCase):
    def test_normalize_course_key(self) -> None:
        self.assertEqual(normalize_course_key("【必】資料結構(資工三甲)"), "資料結構")
        self.assertEqual(normalize_course_key("人工智慧導論 桃園校區"), "人工智慧導論")
        self.assertEqual(normalize_course_key("資料庫系統(三年級乙班)"), "資料庫系統")
        self.assertEqual(normalize_course_key(""), "")

    def test_quiz_profile_dynamic_weights(self) -> None:
        balanced = extract_quiz_profile(
            [{"id": 2, "selected_option": "甜涼平衡，保留更多自主專案與實習時間"}]
        )
        challenge = extract_quiz_profile(
            [{"id": 2, "selected_option": "高收穫高挑戰，衝刺學科深度與GPA"}]
        )
        # 甜涼偏好應該提高甜度與涼度權重；高收穫偏好應該提高收穫度權重
        self.assertGreater(balanced["eval_weights"][0], challenge["eval_weights"][0])
        self.assertGreater(balanced["eval_weights"][1], challenge["eval_weights"][1])
        self.assertGreater(challenge["eval_weights"][2], balanced["eval_weights"][2])

    def test_user_based_cf_prefers_similar_peer(self) -> None:
        evals = [
            # 目標學生 1001：喜歡資工核心、不喜歡會計
            {"user_id": 1001, "course_name": "資料結構", "sweetness": 5, "easiness": 4, "gains": 5},
            {"user_id": 1001, "course_name": "作業系統", "sweetness": 4, "easiness": 4, "gains": 5},
            {"user_id": 1001, "course_name": "初級會計", "sweetness": 1, "easiness": 1, "gains": 1},
            # 相似同學 1002：口味與 1001 高度一致，並力推「深度學習實務」
            {"user_id": 1002, "course_name": "資料結構", "sweetness": 5, "easiness": 4, "gains": 5},
            {"user_id": 1002, "course_name": "作業系統", "sweetness": 4, "easiness": 4, "gains": 5},
            {"user_id": 1002, "course_name": "初級會計", "sweetness": 1, "easiness": 2, "gains": 1},
            {"user_id": 1002, "course_name": "深度學習實務", "sweetness": 5, "easiness": 5, "gains": 5},
            {"user_id": 1002, "course_name": "財務報表分析", "sweetness": 1, "easiness": 1, "gains": 1},
            # 相反同學 1003：口味與 1001 相反，力推「財務報表分析」
            {"user_id": 1003, "course_name": "資料結構", "sweetness": 1, "easiness": 1, "gains": 1},
            {"user_id": 1003, "course_name": "作業系統", "sweetness": 1, "easiness": 1, "gains": 2},
            {"user_id": 1003, "course_name": "初級會計", "sweetness": 5, "easiness": 5, "gains": 5},
            {"user_id": 1003, "course_name": "財務報表分析", "sweetness": 5, "easiness": 5, "gains": 5},
        ]
        db = _MockDB(evaluations=evals)
        rec = HybridCourseRecommender(db)

        candidates = [
            {"course_id": "C1", "course_name": "財務報表分析", "credits": 3},
            {"course_id": "C2", "course_name": "深度學習實務", "credits": 3},
        ]
        res = rec.rank_candidates(user_id=1001, candidates=candidates, answers=[])
        ranked = res["ranked_candidates"]

        self.assertEqual(res["engine_mode"], "hybrid_cf")
        self.assertEqual(ranked[0]["course_name"], "深度學習實務")
        self.assertGreater(ranked[0]["match_score"], ranked[1]["match_score"])
        self.assertGreaterEqual(ranked[0]["similar_students_count"], 1)
        self.assertIsNotNone(ranked[0]["cf_score"])

    def test_item_based_cf_finds_related_taken_course(self) -> None:
        # 多位同學在「資料結構」與「雲端運算系統」都拿高分，但在「觀光導論」拿低分
        records = [
            {"user_id": 2001, "course_name": "資料結構(資工二甲)", "score": 95, "is_passed": True},
            {"user_id": 2002, "course_name": "資料結構", "score": 92, "is_passed": True},
            {"user_id": 2002, "course_name": "雲端運算系統", "score": 94, "is_passed": True},
            {"user_id": 2002, "course_name": "觀光導論", "score": 60, "is_passed": True},
            {"user_id": 2003, "course_name": "資料結構", "score": 90, "is_passed": True},
            {"user_id": 2003, "course_name": "雲端運算系統", "score": 91, "is_passed": True},
            {"user_id": 2003, "course_name": "觀光導論", "score": 61, "is_passed": True},
            {"user_id": 2004, "course_name": "資料結構", "score": 62, "is_passed": True},
            {"user_id": 2004, "course_name": "雲端運算系統", "score": 61, "is_passed": True},
            {"user_id": 2004, "course_name": "觀光導論", "score": 96, "is_passed": True},
        ]
        db = _MockDB(records=records)
        rec = HybridCourseRecommender(db)

        candidates = [
            {"course_id": "E1", "course_name": "觀光導論", "credits": 2},
            {"course_id": "E2", "course_name": "雲端運算系統", "credits": 3},
        ]
        res = rec.rank_candidates(user_id=2001, candidates=candidates, answers=[])
        ranked = res["ranked_candidates"]

        self.assertEqual(ranked[0]["course_name"], "雲端運算系統")
        self.assertIn("資料結構", ranked[0]["related_taken_courses"])
        self.assertIn("資料結構", ranked[0]["cf_reason_tag"])

    def test_shrinkage_favors_higher_overlap_neighbor(self) -> None:
        records = [
            # 目標學生 3001 修了 4 門課
            {"user_id": 3001, "course_name": "課A", "score": 95, "is_passed": True},
            {"user_id": 3001, "course_name": "課B", "score": 90, "is_passed": True},
            {"user_id": 3001, "course_name": "課C", "score": 85, "is_passed": True},
            {"user_id": 3001, "course_name": "課D", "score": 62, "is_passed": True},
            # 鄰居 3002 重疊 4 門課且走勢完全一致
            {"user_id": 3002, "course_name": "課A", "score": 94, "is_passed": True},
            {"user_id": 3002, "course_name": "課B", "score": 89, "is_passed": True},
            {"user_id": 3002, "course_name": "課C", "score": 84, "is_passed": True},
            {"user_id": 3002, "course_name": "課D", "score": 63, "is_passed": True},
            {"user_id": 3002, "course_name": "候選強推", "score": 98, "is_passed": True},
            # 鄰居 3003 只重疊 1 門課
            {"user_id": 3003, "course_name": "課A", "score": 95, "is_passed": True},
            {"user_id": 3003, "course_name": "候選弱推", "score": 98, "is_passed": True},
        ]
        db = _MockDB(records=records)
        rec = HybridCourseRecommender(db)
        matrix = rec._build_interaction_matrix((0.3, 0.25, 0.45))
        neighbors = rec._compute_user_neighbors("3001", matrix["user_items"], matrix["user_means"])

        self.assertGreaterEqual(len(neighbors), 2)
        # 3002 重疊 4 門，Shrinkage 後相似度應高於僅重疊 1 門的 3003
        self.assertEqual(neighbors[0][0], "3002")
        self.assertGreater(neighbors[0][1], neighbors[1][1])

    def test_cold_start_user_fallback(self) -> None:
        evals = [
            {"user_id": 4001, "course_name": "熱門選修A", "sweetness": 5, "easiness": 5, "gains": 5},
            {"user_id": 4002, "course_name": "熱門選修A", "sweetness": 5, "easiness": 4, "gains": 5},
            {"user_id": 4003, "course_name": "普通選修B", "sweetness": 2, "easiness": 2, "gains": 2},
        ]
        db = _MockDB(evaluations=evals)
        rec = HybridCourseRecommender(db)

        candidates = [
            {"course_id": "X1", "course_name": "普通選修B", "credits": 2, "eval_gains": 2.0, "eval_sweetness": 2.0},
            {"course_id": "X2", "course_name": "熱門選修A", "credits": 3, "eval_gains": 5.0, "eval_sweetness": 5.0},
        ]
        res = rec.rank_candidates(
            user_id=999999,
            candidates=candidates,
            answers=[{"id": 1, "selected_option": "高收穫高挑戰，衝刺學科深度與GPA"}],
        )

        self.assertEqual(res["engine_mode"], "cold_start_fallback")
        self.assertEqual(res["neighbor_count"], 0)
        self.assertEqual(res["user_history_count"], 0)
        self.assertEqual(res["ranked_candidates"][0]["course_name"], "熱門選修A")
        self.assertGreaterEqual(res["ranked_candidates"][0]["match_score"], 65)
        self.assertLessEqual(res["ranked_candidates"][0]["match_score"], 99)

    def test_cache_invalidation(self) -> None:
        evals: List[Dict[str, Any]] = []
        db = _MockDB(evaluations=evals)
        rec = HybridCourseRecommender(db, cache_ttl_seconds=300)

        # 初次載入為空
        e1, _, _ = rec._load_raw_data()
        self.assertEqual(len(e1), 0)

        # 寫入新資料，未失效前仍命中快取
        evals.append({"user_id": 1, "course_name": "測試課", "sweetness": 5, "easiness": 5, "gains": 5})
        e2, _, _ = rec._load_raw_data()
        self.assertEqual(len(e2), 0)

        # 呼叫 invalidate_cache 後立即反映最新資料
        rec.invalidate_cache()
        e3, _, _ = rec._load_raw_data()
        self.assertEqual(len(e3), 1)


if __name__ == "__main__":
    unittest.main()
