# -*- coding: utf-8 -*-
"""
混合式協同過濾選課推薦引擎 (Hybrid Collaborative Filtering Course Recommender)

採用純 Python 標準庫實作（零編譯依賴，完全相容 Python 3.12~3.15），結合：
1. User-Based Collaborative Filtering（中心化餘弦相似度 + Shrinkage 懲罰）
2. Item-Based Collaborative Filtering（Adjusted Cosine 課程關聯度 + Shrinkage 懲罰）
3. 心理測驗動態權重與內容偏好匹配（Content-Based Quiz Matching）
4. 貝氏平滑課程評價口碑（Bayesian Average Rating）
5. 冷啟動自適應降級（Cold-Start & Sparse Data Fallback）
"""

from __future__ import annotations

import math
import re
import time
from collections import defaultdict
from typing import Any, Dict, List, Optional, Tuple


_DEPT_CLASS_PATTERN = re.compile(
    r"\s*\(?(?:資工|資管|資傳|電通|電子|電機|人工|半導|商設|品設|數媒|建築|都防|動漫|"
    r"企管|國企|財金|風保|會計|經金|統資|金科|新聞|廣電|廣銷|新媒|傳播|觀光|休閒|"
    r"餐旅|應中|應英|應日|華語|法律|財法|公行|心理|犯防|生技|醫管|生工)"
    r"[一二三四1234][甲乙丙丁]\)?"
)
_GRADE_CLASS_PATTERN = re.compile(r"\s*\(?(?:[一二三四1234]年級)?[甲乙丙丁]班\)?")
_CAMPUS_PATTERN = re.compile(r"\s*\(?(?:桃園|台北|基河|金門)校區?\)?")
_BRACKET_PATTERN = re.compile(r"【.*?】|\[.*?\]")

_REJECTED_EVAL_STATUSES = {"已下架", "已刪除", "拒絕", "隱藏", "rejected", "deleted"}


def normalize_course_key(name: Optional[str]) -> str:
    """將課程名稱正規化，去除班級、校區、括號標籤，確保跨集合一致對齊。"""
    if not name:
        return ""
    raw = str(name).strip()
    clean = _BRACKET_PATTERN.sub("", raw).strip()
    clean = _DEPT_CLASS_PATTERN.sub("", clean).strip()
    clean = _GRADE_CLASS_PATTERN.sub("", clean).strip()
    clean = _CAMPUS_PATTERN.sub("", clean).strip()
    return clean or raw


def _safe_float(val: Any) -> Optional[float]:
    if val is None:
        return None
    try:
        num = float(val)
        if math.isnan(num) or math.isinf(num):
            return None
        return num
    except (TypeError, ValueError):
        return None


def _rating_to_100(rating_1_to_5: float) -> float:
    """將 1.0~5.0 的評分線性映射為 0~100 分（5.0 -> 100, 4.0 -> 80, 3.0 -> 60）。"""
    clamped = max(1.0, min(5.0, rating_1_to_5))
    return round((clamped / 5.0) * 100.0, 1)


def extract_quiz_profile(answers: List[Dict[str, Any]]) -> Dict[str, Any]:
    """
    從 3 題心理測驗作答中解析學習傾向，並產出動態評價權重 (sweetness, easiness, gains)。
    """
    chosen_texts = [
        str(a.get("selected_option", "")).strip()
        for a in (answers or [])
        if isinstance(a, dict)
    ]
    full_text = " ".join(chosen_texts)

    prefer_practical = any(
        w in full_text
        for w in ["實作", "專案", "專題", "技術", "作品", "實務", "實戰", "程式", "開發", "操作"]
    )
    prefer_theory = any(
        w in full_text
        for w in ["理論", "跨領域", "跨界", "視野", "規劃", "管理", "證照", "分析", "行銷", "策略"]
    )
    prefer_challenge = any(
        w in full_text
        for w in ["高收穫", "挑戰", "深度", "GPA", "衝刺", "實力"]
    )
    prefer_balanced = any(
        w in full_text
        for w in ["甜涼", "平衡", "自主", "實習時間", "保留", "輕鬆"]
    )

    if prefer_balanced and not prefer_challenge:
        eval_weights = (0.42, 0.33, 0.25)  # 偏重甜度與涼度
    elif prefer_challenge and not prefer_balanced:
        eval_weights = (0.22, 0.13, 0.65)  # 偏重收穫度
    else:
        eval_weights = (0.30, 0.25, 0.45)  # 均衡權重

    return {
        "full_text": full_text,
        "chosen_texts": chosen_texts,
        "prefer_practical": prefer_practical,
        "prefer_theory": prefer_theory,
        "prefer_challenge": prefer_challenge,
        "prefer_balanced": prefer_balanced,
        "eval_weights": eval_weights,
    }


def _weighted_eval_rating(
    sweetness: Optional[float],
    easiness: Optional[float],
    gains: Optional[float],
    weights: Tuple[float, float, float],
) -> Optional[float]:
    w_s, w_e, w_g = weights
    weighted_sum = 0.0
    weight_total = 0.0

    for val, w in ((sweetness, w_s), (easiness, w_e), (gains, w_g)):
        if val is not None and 0.0 < val <= 5.0:
            weighted_sum += val * w
            weight_total += w

    if weight_total <= 0.0:
        return None
    return max(1.0, min(5.0, weighted_sum / weight_total))


def _academic_record_to_rating(record: Dict[str, Any]) -> float:
    """
    將修課紀錄轉為 1.0~5.0 的隱性偏好分數：
    - 通過且有分數：60~100 線性映射為 3.0~5.0
    - 通過但無分數：3.8
    - 未通過（且非退選/停修）：1.5
    """
    score = _safe_float(record.get("score"))
    is_passed = record.get("is_passed")

    if score is not None:
        if score >= 60.0:
            norm = (min(score, 100.0) - 60.0) / 40.0
            return round(3.0 + 2.0 * norm, 4)
        return 1.5

    if is_passed is False:
        return 1.5
    return 3.8


class HybridCourseRecommender:
    """
    融合 User-Based CF、Item-Based CF、貝氏評價與心理測驗內容匹配的混合推薦引擎。
    """

    def __init__(
        self,
        db: Any,
        cache_ttl_seconds: int = 60,
        shrinkage_lambda: float = 2.0,
        top_k_neighbors: int = 15,
        bayesian_m: float = 3.0,
    ) -> None:
        self.db = db
        self.cache_ttl_seconds = cache_ttl_seconds
        self.shrinkage_lambda = shrinkage_lambda
        self.top_k_neighbors = top_k_neighbors
        self.bayesian_m = bayesian_m

        self._cache_timestamp: float = 0.0
        self._cached_evals: List[Dict[str, Any]] = []
        self._cached_records: List[Dict[str, Any]] = []
        self._cached_cid_to_name: Dict[str, str] = {}

    def invalidate_cache(self) -> None:
        """在新增評價或同步成績後呼叫，強制下次推薦重讀最新互動資料。"""
        self._cache_timestamp = 0.0

    def _load_raw_data(self) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], Dict[str, str]]:
        now = time.time()
        if (
            self._cache_timestamp > 0.0
            and (now - self._cache_timestamp) < self.cache_ttl_seconds
        ):
            return self._cached_evals, self._cached_records, self._cached_cid_to_name

        cid_to_name: Dict[str, str] = {}
        try:
            for c in self.db["COURSE"].find({}, {"course_id": 1, "course_name": 1}):
                cname = normalize_course_key(c.get("course_name"))
                cid = c.get("course_id")
                if cid is not None and cname:
                    cid_to_name[str(cid).strip()] = cname
        except Exception as e:
            print(f"[CF] 讀取 COURSE 對照表失敗: {e}")

        evals: List[Dict[str, Any]] = []
        try:
            evals = list(
                self.db["COURSE_EVALUATION"].find(
                    {},
                    {
                        "user_id": 1,
                        "course_id": 1,
                        "course_name": 1,
                        "sweetness": 1,
                        "easiness": 1,
                        "gains": 1,
                        "evaluation_status": 1,
                    },
                )
            )
        except Exception as e:
            print(f"[CF] 讀取 COURSE_EVALUATION 失敗: {e}")

        records: List[Dict[str, Any]] = []
        try:
            records = list(
                self.db["STUDENT_ACADEMIC_RECORD"].find(
                    {},
                    {
                        "user_id": 1,
                        "student_id": 1,
                        "course_id": 1,
                        "course_name": 1,
                        "score": 1,
                        "is_passed": 1,
                    },
                )
            )
        except Exception as e:
            print(f"[CF] 讀取 STUDENT_ACADEMIC_RECORD 失敗: {e}")

        self._cached_evals = evals
        self._cached_records = records
        self._cached_cid_to_name = cid_to_name
        self._cache_timestamp = now
        return evals, records, cid_to_name

    def _resolve_course_key(
        self,
        doc: Dict[str, Any],
        cid_to_name: Dict[str, str],
    ) -> str:
        cname = normalize_course_key(doc.get("course_name"))
        if cname:
            return cname
        cid = doc.get("course_id")
        if cid is not None:
            mapped = cid_to_name.get(str(cid).strip())
            if mapped:
                return mapped
        return ""

    def _build_interaction_matrix(
        self,
        eval_weights: Tuple[float, float, float],
    ) -> Dict[str, Any]:
        evals, records, cid_to_name = self._load_raw_data()

        # 1. 整理顯性評價：(user_key, course_key) -> list of ratings
        user_course_evals: Dict[Tuple[str, str], List[float]] = defaultdict(list)
        course_all_evals: Dict[str, List[float]] = defaultdict(list)

        for e in evals:
            status = str(e.get("evaluation_status", "")).strip().lower()
            if status in _REJECTED_EVAL_STATUSES:
                continue

            ckey = self._resolve_course_key(e, cid_to_name)
            if not ckey:
                continue

            rating = _weighted_eval_rating(
                _safe_float(e.get("sweetness")),
                _safe_float(e.get("easiness")),
                _safe_float(e.get("gains")),
                eval_weights,
            )
            if rating is None:
                continue

            course_all_evals[ckey].append(rating)

            uid = e.get("user_id")
            if uid is not None and str(uid).strip():
                user_course_evals[(str(uid).strip(), ckey)].append(rating)

        # 2. 整理隱性修課紀錄與成績：(user_key, course_key) -> best rating
        user_course_acad: Dict[Tuple[str, str], float] = {}
        course_positive_students: Dict[str, set] = defaultdict(set)

        for r in records:
            score_str = str(r.get("score", "")).strip()
            if score_str in {"W", "停修", "退選"}:
                continue

            ckey = self._resolve_course_key(r, cid_to_name)
            if not ckey:
                continue

            raw_uid = r.get("user_id")
            if raw_uid is None or not str(raw_uid).strip():
                raw_uid = r.get("student_id")
            if raw_uid is None or not str(raw_uid).strip():
                continue

            ukey = str(raw_uid).strip()
            rating = _academic_record_to_rating(r)

            pair = (ukey, ckey)
            if pair not in user_course_acad or rating > user_course_acad[pair]:
                user_course_acad[pair] = rating

            if rating >= 3.0:
                course_positive_students[ckey].add(ukey)

        # 3. 融合為統一 User-Course 矩陣（顯性 70% + 隱性 30%）
        user_items: Dict[str, Dict[str, float]] = defaultdict(dict)
        item_users: Dict[str, Dict[str, float]] = defaultdict(dict)

        all_pairs = set(user_course_evals.keys()) | set(user_course_acad.keys())
        for ukey, ckey in all_pairs:
            e_vals = user_course_evals.get((ukey, ckey))
            a_val = user_course_acad.get((ukey, ckey))

            if e_vals and a_val is not None:
                e_avg = sum(e_vals) / len(e_vals)
                fused = 0.70 * e_avg + 0.30 * a_val
            elif e_vals:
                fused = sum(e_vals) / len(e_vals)
                if fused >= 3.0:
                    course_positive_students[ckey].add(ukey)
            else:
                fused = a_val  # type: ignore[assignment]

            user_items[ukey][ckey] = fused
            item_users[ckey][ukey] = fused

        user_means: Dict[str, float] = {
            u: (sum(items.values()) / len(items))
            for u, items in user_items.items()
            if items
        }

        all_eval_scores = [val for vals in course_all_evals.values() for val in vals]
        global_eval_mean = (
            sum(all_eval_scores) / len(all_eval_scores)
            if all_eval_scores
            else 3.8
        )

        return {
            "user_items": user_items,
            "item_users": item_users,
            "user_means": user_means,
            "course_all_evals": course_all_evals,
            "global_eval_mean": global_eval_mean,
            "course_positive_students": course_positive_students,
        }

    def _compute_user_neighbors(
        self,
        target_uid: str,
        user_items: Dict[str, Dict[str, float]],
        user_means: Dict[str, float],
    ) -> List[Tuple[str, float, int]]:
        """計算與目標學生最相似的 Top-K 鄰居（回傳 [(other_uid, similarity, overlap_count)]）。"""
        target_ratings = user_items.get(target_uid)
        if not target_ratings:
            return []

        mean_u = user_means[target_uid]
        neighbors: List[Tuple[str, float, int]] = []

        for other_uid, other_ratings in user_items.items():
            if other_uid == target_uid:
                continue

            common_courses = target_ratings.keys() & other_ratings.keys()
            overlap = len(common_courses)
            if overlap == 0:
                continue

            mean_v = user_means[other_uid]

            # 重疊 >= 2 門時優先使用 Mean-Centered Cosine (Pearson 變體)；
            # 重疊僅 1 門時 1 維中心化會退化成 +1/-1，改以實際評分接近度計算
            if overlap >= 2:
                dot_c = 0.0
                norm_u_c = 0.0
                norm_v_c = 0.0
                for c in common_courses:
                    du = target_ratings[c] - mean_u
                    dv = other_ratings[c] - mean_v
                    dot_c += du * dv
                    norm_u_c += du * du
                    norm_v_c += dv * dv

                if norm_u_c > 1e-9 and norm_v_c > 1e-9:
                    raw_sim = dot_c / (math.sqrt(norm_u_c) * math.sqrt(norm_v_c))
                else:
                    # 若其中一方評分無變異（例如皆為無分數的通過紀錄 3.8），平滑回退至未中心化餘弦
                    dot_r = sum(target_ratings[c] * other_ratings[c] for c in common_courses)
                    norm_u_r = math.sqrt(sum(target_ratings[c] ** 2 for c in common_courses))
                    norm_v_r = math.sqrt(sum(other_ratings[c] ** 2 for c in common_courses))
                    if norm_u_r <= 1e-9 or norm_v_r <= 1e-9:
                        continue
                    raw_sim = 0.85 * (dot_r / (norm_u_r * norm_v_r))
            else:
                only_course = next(iter(common_courses))
                diff = abs(target_ratings[only_course] - other_ratings[only_course])
                raw_sim = 0.80 * max(0.0, 1.0 - (diff / 4.0))

            shrinkage = overlap / (overlap + self.shrinkage_lambda)
            sim = raw_sim * shrinkage

            if sim > 0.05:
                neighbors.append((other_uid, sim, overlap))

        neighbors.sort(key=lambda x: x[1], reverse=True)
        return neighbors[: self.top_k_neighbors]

    def _predict_user_based(
        self,
        candidate_key: str,
        target_uid: str,
        neighbors: List[Tuple[str, float, int]],
        user_items: Dict[str, Dict[str, float]],
        user_means: Dict[str, float],
    ) -> Tuple[Optional[float], int]:
        """回傳 (User-Based 0~100 預測分數, 給予正向回饋之相似同學人數)。"""
        if not neighbors:
            return None, 0

        mean_u = user_means.get(target_uid, 3.8)
        weighted_diff_sum = 0.0
        weighted_raw_sum = 0.0
        sim_abs_sum = 0.0
        positive_count = 0

        for other_uid, sim, _ in neighbors:
            r_vi = user_items[other_uid].get(candidate_key)
            if r_vi is None:
                continue

            mean_v = user_means[other_uid]
            weighted_diff_sum += sim * (r_vi - mean_v)
            weighted_raw_sum += sim * r_vi
            sim_abs_sum += abs(sim)
            if r_vi >= 3.0:
                positive_count += 1

        if sim_abs_sum <= 1e-9:
            return None, 0

        centered_pred = mean_u + (weighted_diff_sum / sim_abs_sum)
        raw_pred = weighted_raw_sum / sim_abs_sum
        # 結合中心化預測與絕對水準，避免目標學生平均分偏高/低導致預測過度失真
        pred = 0.65 * centered_pred + 0.35 * raw_pred
        return _rating_to_100(pred), positive_count

    def _predict_item_based(
        self,
        candidate_key: str,
        target_uid: str,
        target_ratings: Dict[str, float],
        item_users: Dict[str, Dict[str, float]],
        user_means: Dict[str, float],
    ) -> Tuple[Optional[float], List[str]]:
        """回傳 (Item-Based 0~100 預測分數, 最相關已修課程名稱列表)。"""
        users_i = item_users.get(candidate_key)
        if not users_i or not target_ratings:
            return None, []

        # 僅從目標學生已通過或正向評價 (>= 3.0) 的課程出發尋找相似選修
        positive_taken = {k: v for k, v in target_ratings.items() if v >= 3.0}
        if not positive_taken:
            return None, []

        item_sims: List[Tuple[str, float, float]] = []

        for taken_key, r_uj in positive_taken.items():
            if taken_key == candidate_key:
                continue
            users_j = item_users.get(taken_key)
            if not users_j:
                continue

            common_users = (users_i.keys() & users_j.keys()) - {target_uid}
            overlap = len(common_users)
            if overlap == 0:
                continue

            # Adjusted Cosine Similarity（重疊 >= 2 位共同修課同學時啟用）
            if overlap >= 2:
                dot_a = 0.0
                norm_i_a = 0.0
                norm_j_a = 0.0
                for w in common_users:
                    mu = user_means[w]
                    ai = users_i[w] - mu
                    aj = users_j[w] - mu
                    dot_a += ai * aj
                    norm_i_a += ai * ai
                    norm_j_a += aj * aj

                if norm_i_a > 1e-9 and norm_j_a > 1e-9:
                    raw_sim = dot_a / (math.sqrt(norm_i_a) * math.sqrt(norm_j_a))
                else:
                    # 隱性共現平滑備援（Cosine Co-occurrence）
                    denom = math.sqrt(len(users_i) * len(users_j))
                    if denom <= 1e-9:
                        continue
                    raw_sim = 0.85 * (overlap / denom)
            else:
                only_user = next(iter(common_users))
                if users_i[only_user] >= 3.0 and users_j[only_user] >= 3.0:
                    diff = abs(users_i[only_user] - users_j[only_user])
                    raw_sim = 0.80 * max(0.0, 1.0 - (diff / 4.0))
                else:
                    raw_sim = 0.0

            shrinkage = overlap / (overlap + self.shrinkage_lambda)
            sim = raw_sim * shrinkage

            if sim > 0.05:
                item_sims.append((taken_key, sim, r_uj))

        if not item_sims:
            return None, []

        item_sims.sort(key=lambda x: x[1] * x[2], reverse=True)
        top_items = item_sims[:5]

        sim_sum = sum(abs(s) for _, s, _ in top_items)
        if sim_sum <= 1e-9:
            return None, []

        pred = sum(s * r for _, s, r in top_items) / sim_sum
        related_names = [name for name, _, _ in top_items[:2]]
        return _rating_to_100(pred), related_names

    def _compute_bayesian_eval_score(
        self,
        candidate_key: str,
        candidate: Dict[str, Any],
        course_all_evals: Dict[str, List[float]],
        global_eval_mean: float,
        eval_weights: Tuple[float, float, float],
    ) -> float:
        """計算貝氏平滑後的課程口碑分數 (0~100)。"""
        ratings = course_all_evals.get(candidate_key, [])
        n = len(ratings)
        if n > 0:
            avg_r = sum(ratings) / n
        else:
            fallback_r = _weighted_eval_rating(
                _safe_float(candidate.get("eval_sweetness")),
                _safe_float(candidate.get("eval_easiness")),
                _safe_float(candidate.get("eval_gains")),
                eval_weights,
            )
            if fallback_r is not None:
                avg_r = fallback_r
                n = 1
            else:
                return _rating_to_100(global_eval_mean)

        bayes = (n * avg_r + self.bayesian_m * global_eval_mean) / (n + self.bayesian_m)
        return _rating_to_100(bayes)

    def _compute_content_score(
        self,
        candidate: Dict[str, Any],
        quiz_profile: Dict[str, Any],
    ) -> float:
        """依心理測驗作答偏好計算候選課程內容匹配分數 (40~98)。"""
        score = 60.0
        cname = str(candidate.get("course_name", ""))
        comments_joined = " ".join(candidate.get("eval_comments") or [])
        text_corpus = f"{cname} {comments_joined}"

        if quiz_profile["prefer_practical"]:
            if any(
                w in text_corpus
                for w in ["專題", "實務", "實作", "程式", "設計", "系統", "應用", "專案", "開發", "禮儀", "實習", "客運"]
            ):
                score += 22.0

        if quiz_profile["prefer_theory"]:
            if any(
                w in text_corpus
                for w in ["管理", "規劃", "分析", "心理", "法規", "行銷", "研究", "理論", "策略", "經濟", "日語", "國際"]
            ):
                score += 22.0

        if quiz_profile["prefer_challenge"]:
            if (_safe_float(candidate.get("credits")) or 0.0) >= 3.0:
                score += 8.0
            if (_safe_float(candidate.get("eval_gains")) or 0.0) >= 4.0:
                score += 8.0

        if quiz_profile["prefer_balanced"]:
            if (_safe_float(candidate.get("eval_sweetness")) or 0.0) >= 4.0:
                score += 8.0
            if (_safe_float(candidate.get("eval_easiness")) or 0.0) >= 4.0:
                score += 8.0

        return round(max(40.0, min(98.0, score)), 1)

    def rank_candidates(
        self,
        user_id: Any,
        candidates: List[Dict[str, Any]],
        answers: Optional[List[Dict[str, Any]]] = None,
        extra_user_keys: Optional[List[Any]] = None,
    ) -> Dict[str, Any]:
        """
        對所有候選選修課進行混合協同過濾排序，回傳附帶完整協同證據的排序結果。
        """
        if not candidates:
            return {
                "ranked_candidates": [],
                "engine_mode": "cold_start_fallback",
                "neighbor_count": 0,
                "user_history_count": 0,
            }

        quiz_profile = extract_quiz_profile(answers or [])
        eval_weights = quiz_profile["eval_weights"]

        matrix = self._build_interaction_matrix(eval_weights)
        user_items: Dict[str, Dict[str, float]] = matrix["user_items"]
        item_users: Dict[str, Dict[str, float]] = matrix["item_users"]
        user_means: Dict[str, float] = matrix["user_means"]
        course_all_evals: Dict[str, List[float]] = matrix["course_all_evals"]
        global_eval_mean: float = matrix["global_eval_mean"]
        course_positive_students: Dict[str, set] = matrix["course_positive_students"]

        # 尋找目標學生在矩陣中實際對應的 user_key（支援 int/str/account 別名）
        possible_keys = [str(user_id).strip()]
        if extra_user_keys:
            for k in extra_user_keys:
                if k is not None and str(k).strip():
                    ks = str(k).strip()
                    if ks not in possible_keys:
                        possible_keys.append(ks)

        target_uid = possible_keys[0]
        for k in possible_keys:
            if k in user_items and len(user_items[k]) > 0:
                target_uid = k
                break

        target_ratings = user_items.get(target_uid, {})
        neighbors = self._compute_user_neighbors(target_uid, user_items, user_means)

        # 計算候選清單中的最大群體修課人數（用於半冷啟動熱度正規化）
        pop_counts = {}
        max_pop = 0
        for c in candidates:
            ckey = normalize_course_key(c.get("course_name"))
            cnt = len(course_positive_students.get(ckey, set()))
            pop_counts[ckey] = cnt
            if cnt > max_pop:
                max_pop = cnt

        enriched: List[Dict[str, Any]] = []
        any_cf_hit = False

        for c in candidates:
            ckey = normalize_course_key(c.get("course_name"))

            ub_score, similar_count = self._predict_user_based(
                ckey, target_uid, neighbors, user_items, user_means
            )
            ib_score, related_taken = self._predict_item_based(
                ckey, target_uid, target_ratings, item_users, user_means
            )
            eval_score = self._compute_bayesian_eval_score(
                ckey, c, course_all_evals, global_eval_mean, eval_weights
            )
            content_score = self._compute_content_score(c, quiz_profile)

            pop_cnt = pop_counts.get(ckey, 0)
            pop_score = (
                round(55.0 + 40.0 * (math.log1p(pop_cnt) / math.log1p(max_pop)), 1)
                if max_pop > 0 and pop_cnt > 0
                else 55.0
            )

            cf_score: Optional[float] = None
            if ub_score is not None and ib_score is not None:
                cf_score = round(0.55 * ub_score + 0.45 * ib_score, 1)
                cf_method = "hybrid_cf"
            elif ub_score is not None:
                cf_score = round(ub_score, 1)
                cf_method = "user_based_cf"
            elif ib_score is not None:
                cf_score = round(ib_score, 1)
                cf_method = "item_based_cf"
            elif len(target_ratings) > 0:
                cf_method = "dept_popularity_hybrid"
            else:
                cf_method = "cold_start_content_eval"

            if cf_score is not None:
                any_cf_hit = True
                final_score = (
                    0.50 * cf_score
                    + 0.30 * content_score
                    + 0.20 * eval_score
                )
            elif cf_method == "dept_popularity_hybrid":
                final_score = (
                    0.25 * pop_score
                    + 0.45 * content_score
                    + 0.30 * eval_score
                )
            else:
                final_score = (
                    0.60 * content_score
                    + 0.40 * eval_score
                )

            match_score = int(round(max(65.0, min(99.0, final_score))))

            # 組合人類可讀的協同過濾依據標籤
            tag_parts: List[str] = []
            if similar_count > 0:
                tag_parts.append(f"與你修課相似的 {similar_count} 位同學也推薦此課")
            if related_taken:
                joined_rel = "》、《".join(related_taken)
                tag_parts.append(f"修過《{joined_rel}》的同學常選修")

            if tag_parts:
                cf_reason_tag = " · ".join(tag_parts)
            elif cf_method == "dept_popularity_hybrid" and pop_cnt > 0:
                cf_reason_tag = f"同系共有 {pop_cnt} 位學長姐修過並給予正向回饋"
            elif cf_method == "cold_start_content_eval":
                cf_reason_tag = "尚無個人修課紀錄，已啟用測驗偏好＋課程口碑冷啟動推薦"
            else:
                cf_reason_tag = "依測驗偏好與學長姐貝氏口碑綜合推薦"

            item_copy = dict(c)
            item_copy["cf_score"] = cf_score
            item_copy["cf_method"] = cf_method
            item_copy["similar_students_count"] = similar_count
            item_copy["related_taken_courses"] = related_taken
            item_copy["cf_reason_tag"] = cf_reason_tag
            item_copy["score_breakdown"] = {
                "collaborative": cf_score if cf_score is not None else pop_score,
                "quiz_content": content_score,
                "evaluation": eval_score,
            }
            item_copy["hybrid_final_score"] = round(final_score, 2)
            item_copy["match_score"] = match_score
            enriched.append(item_copy)

        enriched.sort(
            key=lambda x: (
                x["hybrid_final_score"],
                x["similar_students_count"],
                len(x["related_taken_courses"]),
            ),
            reverse=True,
        )

        if any_cf_hit:
            engine_mode = "hybrid_cf"
        elif len(target_ratings) > 0:
            engine_mode = "dept_popularity_hybrid"
        else:
            engine_mode = "cold_start_fallback"

        return {
            "ranked_candidates": enriched,
            "engine_mode": engine_mode,
            "neighbor_count": len(neighbors),
            "user_history_count": len(target_ratings),
        }
