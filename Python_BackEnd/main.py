import re
import os
import json
import requests
from datetime import datetime, timedelta
from typing import Optional, Dict, List, Union, Any
import random
import secrets

from bson import ObjectId
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from database import get_database
from mcu_crawler import MCUAuthError, MCUCrawlerError, crawl_mcu_transcript
from moodle_crawler import MoodleAuthError, MoodleCrawlerError, crawl_moodle_notifications
from recommender import HybridCourseRecommender, normalize_course_key

# =============================================================
# 1. Pydantic 資料格式
# =============================================================

# -------------------------
# 登入請求
# -------------------------
class LoginRequest(BaseModel):
    account: str
    password: str

class ForgotPasswordRequest(BaseModel):
    email: str

class ResetPasswordRequest(BaseModel):
    email: str
    code: str
    new_password: str


# -------------------------
# 課程評價
# -------------------------
class EvaluationCreate(BaseModel):
    course_id: Union[int, str]
    user_id: int
    sweetness: float
    easiness: float
    gains: float
    comment: str
    evaluation_status: str = "已審核"
    course_name: Optional[str] = None
    semester_term: Optional[str] = None


class AutoSyncCoursesRequest(BaseModel):
    user_id: int
    mcu_password: Optional[str] = None


# -------------------------
# 老師發布公告
# -------------------------
class AnnouncementCreate(BaseModel):
    title: str
    content: str
    expires_at: str
    course_id: Optional[int] = 101
    teacher_id: Optional[int] = 1001
    type: str = "課堂公告"


# -------------------------
# 學生歷年成績同步請求
# -------------------------
class TranscriptSyncRequest(BaseModel):
    user_id: int
    mcu_account: str
    mcu_password: str


# -------------------------
# 趣味心理測驗（Gemini AI）
# -------------------------
class QuizGenerateRequest(BaseModel):
    user_id: Optional[Union[int, str]] = 3001
    department: Optional[str] = None
    grade: Optional[str] = None


class QuizAnswerItem(BaseModel):
    id: int
    question: str
    selected_option: str


class QuizRecommendRequest(BaseModel):
    user_id: Optional[Union[int, str]] = 3001
    department: Optional[str] = None
    grade: Optional[str] = None
    answers: List[QuizAnswerItem]


# =============================================================
# 管理員資料格式
# =============================================================

# -------------------------
# 管理員發布公告
# due_date 改成字串，後端統一轉成「2026年11月30日」
# -------------------------
class ManagerAnnouncementCreate(BaseModel):
    title: str
    content: str
    due_date: Optional[str] = None
    type: str = "校級公告"


# -------------------------
# 管理員修改公告
# -------------------------
class ManagerAnnouncementUpdate(BaseModel):
    title: Optional[str] = None
    content: Optional[str] = None
    due_date: Optional[str] = None
    type: Optional[str] = None


# -------------------------
# 管理員修改帳號
# -------------------------
class ManagerAccountUpdate(BaseModel):
    name: Optional[str] = None
    password: Optional[str] = None


# -------------------------
# 管理員修改課程評價
# -------------------------
class ManagerEvaluationUpdate(BaseModel):
    evaluation_status: Optional[str] = None
    manager_update_id: Optional[int] = None
    manager_update: Optional[str] = None

# -------------------------
# 同步學生歷年成績請求
# -------------------------
class SyncTranscriptRequest(BaseModel):
    user_id: Union[int, str]
    mcu_account: str
    mcu_password: str

# -------------------------
# Moodle請求格式宣告
# -------------------------
class SyncMoodleRequest(BaseModel):
    user_id: Union[int, str]
    moodle_account: str
    moodle_password: str

class ToggleAssignmentRequest(BaseModel):
    user_id: int
    assignment_id: str


# =============================================================
# 2. 小工具
# =============================================================

def normalize_due_date(value: Optional[str]) -> Optional[str]:
    """
    把各種日期字串統一成「2026年11月30日」。
    支援 2026-11-30、2026-11-30T15:59:59Z、2026年11月30日；空值回傳 None。
    """
    if not value:
        return None

    value = value.strip()

    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", value)
    if m:
        return f"{m.group(1)}年{int(m.group(2))}月{int(m.group(3))}日"

    m = re.match(r"^(\d{4})年(\d{1,2})月(\d{1,2})日", value)
    if m:
        return f"{m.group(1)}年{int(m.group(2))}月{int(m.group(3))}日"

    return value


def to_object_id(value: str) -> ObjectId:
    """檢查公告 ID 格式，不正確就回 400（要放在 try 外面呼叫）"""
    if not ObjectId.is_valid(value):
        raise HTTPException(status_code=400, detail="公告 ID 格式不正確")
    return ObjectId(value)


def evaluation_filter(key: str) -> dict:
    """
    管理員用的評價 ID：
    - 24 位 hex 字串 → 用 MongoDB _id 查
    - 純數字 → 用 eval_id 查（相容舊寫法）
    要放在 try 外面呼叫，否則 400 會被 except 包成 500
    """
    if re.fullmatch(r"[0-9a-fA-F]{24}", key):
        return {"_id": ObjectId(key)}
    if key.isdigit():
        return {"eval_id": int(key)}
    raise HTTPException(status_code=400, detail="評價 ID 格式不正確")


def parse_semester_sort_key(term: Any) -> tuple:
    """
    解析學期字串以利時間排序（例如 113-1, 112-2, 1131, 112學年度第1學期）。
    回傳 (學年, 學期) 元組，方便比較大小。
    """
    if not term:
        return (0, 0)
    s = str(term).strip()
    digits = re.findall(r"\d+", s)
    if len(digits) >= 2:
        try:
            return (int(digits[0]), int(digits[1]))
        except ValueError:
            pass
    elif len(digits) == 1:
        d = digits[0]
        if len(d) == 4:
            try:
                return (int(d[:3]), int(d[3]))
            except ValueError:
                pass
        elif len(d) >= 1:
            try:
                return (int(d), 0)
            except ValueError:
                pass
    return (0, 0)


# =============================================================
# 3. FastAPI
# =============================================================

app = FastAPI(
    title="Campus Smart Assistant API",
    description="校園智慧助手後端 API 伺服器",
    version="1.0.0",
)


# =============================================================
# 4. CORS
# =============================================================

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


# =============================================================
# 5. MongoDB
# =============================================================

db = get_database()
course_recommender = HybridCourseRecommender(db)


# =============================================================
# 6. 首頁測試
# =============================================================

from fastapi.responses import FileResponse

@app.get("/")
def root():
    index_file = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "dist", "index.html"))
    if os.path.isfile(index_file):
        return FileResponse(index_file)
    return {
        "status": "online",
        "message": "FastAPI 後端運作正常",
    }


# =============================================================
# 6.5 銘傳大學官方科系代碼與帳號自動解析模組
# =============================================================

MCU_DEPT_CODES = {
    "通識教育中心": "00",
    "全校通識": "00",
    "外語教學中心": "01",
    "英語教學中心": "01",
    "體育室": "02",
    "數位媒體設計學系": "09",
    "數位媒體設計系": "09",
    "師資培育中心": "10",
    "企業管理學系": "11",
    "資訊管理學系": "13",
    "觀光事業學系": "14",
    "影音新聞暨社群傳播學系": "15",
    "新聞學系": "15",
    "應用統計與資料科學學系": "17",
    "休閒遊憩管理學系": "18",
    "餐旅管理學系": "19",
    "商業設計學系": "21",
    "商品設計學系": "23",
    "建築學系": "24",
    "廣告暨策略行銷學系": "26",
    "新聞與大眾傳播學士學位學程": "27",
    "強化體能健康促進學分學程": "28",
    "傳播學院全媒體大一不分系學士班": "30",
    "傳播學院全媒體學士學位學程": "30",
    "新媒體暨傳播管理學系": "31",
    "廣播電視學系": "32",
    "資訊工程學系": "36",
    "資訊傳播工程學系": "37",
    "犯罪防治學系": "38",
    "生物科技學系": "39",
    "醫療資訊與管理學系": "40",
    "法律學系": "41",
    "應用英語學系": "42",
    "應用日語學系": "44",
    "金融科技應用學士學位學程": "46",
    "旅遊與觀光學士學位學程": "48",
    "觀光學士學位學程": "48",
    "會計學系": "52",
    "資訊應用與金融保險學系": "53",
    "風險管理與保險學系": "53",
    "財務金融學系": "54",
    "國際企業學系": "57",
    "國際事務與外交學士學位學程": "59",
    "諮商臨床與工商心理學系": "60",
    "諮商臨床與工商心理學系碩士班諮商心理學組": "61",
    "諮商臨床與工商心理學系碩士班臨床心理學組": "62",
    "金融學系": "64",
    "經濟與金融學系": "64",
    "財金法律學系": "65",
    "生物醫學工程學系": "67",
    "公共事務與行政管理學系": "68",
    "高階經理碩士在職學位學程": "70",
    "金融智慧與永續未來學分學程": "72",
    "都市設計與永續發展學系": "74",
    "都市規劃與防災學系": "74",
    "人工智慧應用學系": "75",
    "半導體應用學士學位學程": "76",
    "動漫文創設計學士學位學程": "78",
    "應用中文與華語文教學系": "79",
    "應用中國文學系": "79",
    "華語文教學學系": "79",
    "工商管理學士學位學程泰國境外專班": "81",
    "電腦與通訊工程學系": "82",
    "電子工程學系": "83",
    "教育研究所": "83",
    "電機工程學系": "84",
    "金融科技應用學系": "86",
    "時尚與創新管理學士學位學程": "88",
    "資訊科技應用與管理學士學位學程": "89",
    "資訊科技應用學士學位學程": "89",
    "國際事務碩士學位學程": "90",
    "國際企業與貿易學士學位學程": "91",
    "國際企業學士學位學程": "91",
    "流行音樂與舞蹈學士學位學程": "92",
    "金融科技碩士學位學程": "96",
    "國防行政管理進修學士學位學程": "98",
    "國際班": "99",
    "金門校區(不分系所)": "KM",
}

MCU_CODE_TO_DEPT = {
    "00": "通識教育中心",
    "01": "外語教學中心",
    "02": "體育室",
    "09": "數位媒體設計學系",
    "10": "師資培育中心",
    "11": "企業管理學系",
    "13": "資訊管理學系",
    "14": "觀光事業學系",
    "15": "影音新聞暨社群傳播學系",
    "17": "應用統計與資料科學學系",
    "18": "休閒遊憩管理學系",
    "19": "餐旅管理學系",
    "21": "商業設計學系",
    "23": "商品設計學系",
    "24": "建築學系",
    "26": "廣告暨策略行銷學系",
    "27": "新聞與大眾傳播學士學位學程",
    "28": "強化體能健康促進學分學程",
    "30": "傳播學院全媒體大一不分系學士班",
    "31": "新媒體暨傳播管理學系",
    "32": "廣播電視學系",
    "36": "資訊工程學系",
    "37": "資訊傳播工程學系",
    "38": "犯罪防治學系",
    "39": "生物科技學系",
    "40": "醫療資訊與管理學系",
    "41": "法律學系",
    "42": "應用英語學系",
    "44": "應用日語學系",
    "46": "金融科技應用學士學位學程",
    "48": "旅遊與觀光學士學位學程",
    "52": "會計學系",
    "53": "資訊應用與金融保險學系",
    "54": "財務金融學系",
    "57": "國際企業學系",
    "59": "國際事務與外交學士學位學程",
    "60": "諮商臨床與工商心理學系",
    "61": "諮商臨床與工商心理學系碩士班諮商心理學組",
    "62": "諮商臨床與工商心理學系碩士班臨床心理學組",
    "64": "金融學系",
    "65": "財金法律學系",
    "67": "生物醫學工程學系",
    "68": "公共事務與行政管理學系",
    "70": "高階經理碩士在職學位學程",
    "72": "金融智慧與永續未來學分學程",
    "74": "都市設計與永續發展學系",
    "75": "人工智慧應用學系",
    "76": "半導體應用學士學位學程",
    "78": "動漫文創設計學士學位學程",
    "79": "應用中文與華語文教學系",
    "81": "工商管理學士學位學程泰國境外專班",
    "82": "電腦與通訊工程學系",
    "83": "教育研究所",
    "84": "電機工程學系",
    "86": "金融科技應用學系",
    "88": "時尚與創新管理學士學位學程",
    "89": "資訊科技應用與管理學士學位學程",
    "90": "國際事務碩士學位學程",
    "91": "國際企業與貿易學士學位學程",
    "92": "流行音樂與舞蹈學士學位學程",
    "96": "金融科技碩士學位學程",
    "98": "國防行政管理進修學士學位學程",
    "99": "國際班",
    "KM": "金門校區(不分系所)",
}


def get_dept_code(dept_name: str) -> str:
    if not dept_name or dept_name == "全部":
        return ""
    return MCU_DEPT_CODES.get(dept_name, "999")


def extract_8digit_student_id(val: Any) -> Optional[str]:
    """
    從字串、數值或信箱中擷取 8 碼學生學號字串
    """
    if val is None:
        return None
    s = str(val).strip()
    if "@" in s:
        s = s.split("@")[0].strip()
    # 7 碼因轉為整數遺失前導 0 補足為 8 碼（例如 01360001 -> 1360001 -> 01360001）
    if len(s) == 7 and s.isdigit():
        s = s.zfill(8)
    if len(s) == 8 and s.isdigit():
        return s
    match = re.search(r"\b(\d{8})\b", s)
    if match:
        return match.group(1)
    return None


def get_dept_by_account_or_id(account_val: Any) -> Optional[str]:
    """
    根據登入帳號或學號（8碼）中左邊數來第 3、第 4 碼（index 2:4）精準對應科系：
    例如：
      11360001 -> 第 3, 4 碼為 '36' -> 資訊工程學系
      11130001 -> 第 3, 4 碼為 '13' -> 資訊管理學系
      11140001 -> 第 3, 4 碼為 '14' -> 觀光事業學系
      11410001 -> 第 3, 4 碼為 '41' -> 法律學系
    """
    s8 = extract_8digit_student_id(account_val)
    if not s8:
        return None
    code = s8[2:4]

    # 1. 優先查 COURSE 資料庫該 dept_code 實際開課對應的系所全名
    try:
        match = db["COURSE"].find_one({"dept_code": code})
        if not match and code.isdigit():
            match = db["COURSE"].find_one({"dept_code": int(code)})
        if match and match.get("department"):
            return match["department"]
    except Exception:
        pass

    # 2. 查 MCU 官方代碼對照表
    return MCU_CODE_TO_DEPT.get(code)


# =============================================================
# 7. 身分驗證模組
# =============================================================

@app.post("/api/login")
def login(req: LoginRequest):
    try:
        # ---------------------------------------------------------
        # 學生登入
        # ---------------------------------------------------------
        student_query = {
            "$or": [
                {"user_id": req.account},
                {"student_name": req.account},
                {"email": req.account},
            ]
        }

        if req.account.isdigit():
            student_query["$or"].append({"user_id": int(req.account)})

        student = db["STUDENT"].find_one(student_query)

        if student and str(student.get("password")) == str(req.password):
            # 依登入帳號 8 碼中左邊數來第 3、第 4 碼自動校準科系
            dept_from_acct = (
                get_dept_by_account_or_id(req.account)
                or get_dept_by_account_or_id(student.get("user_id"))
                or get_dept_by_account_or_id(student.get("email"))
            )
            if dept_from_acct:
                code = get_dept_code(dept_from_acct)
                if student.get("department") != dept_from_acct or student.get("department_id") != code:
                    try:
                        db["STUDENT"].update_one(
                            {"_id": student["_id"]},
                            {"$set": {"department": dept_from_acct, "department_id": code}}
                        )
                        student["department"] = dept_from_acct
                        student["department_id"] = code
                    except Exception:
                        pass

            return {
                "success": True,
                "role": "student",
                "userId": student.get("user_id") or req.account,
                "name": student.get("student_name", "同學"),
                "department": student.get("department") or dept_from_acct,
                "account": req.account,
            }

        # ---------------------------------------------------------
        # 老師登入
        # ---------------------------------------------------------
        teacher_query = {
            "$or": [
                {"user_id": req.account},
                {"teacher_name": req.account},
            ]
        }

        if req.account.isdigit():
            teacher_query["$or"].append({"user_id": int(req.account)})

        teacher = db["TEACHER"].find_one(teacher_query)

        if teacher and str(teacher.get("password")) == str(req.password):
            return {
                "success": True,
                "role": "teacher",
                "userId": teacher.get("user_id"),
                "name": teacher.get("teacher_name", "老師"),
            }

        # ---------------------------------------------------------
        # 管理員登入
        # ---------------------------------------------------------
        manager_query = {
            "$or": [
                {"user_id": req.account},
                {"manager_name": req.account},
            ]
        }

        if req.account.isdigit():
            manager_query["$or"].append({"user_id": int(req.account)})

        manager = db["MANAGER"].find_one(manager_query)

        if manager and str(manager.get("password")) == str(req.password):
            return {
                "success": True,
                "role": "Manager",
                "userId": manager.get("user_id"),
                "name": manager.get("manager_name", "管理員"),
            }

        return {
            "success": False,
            "message": "帳號或密碼不正確，請再試一次。",
        }

    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/register")
def register(req: LoginRequest):
    try:
        collection = db["STUDENT"]

        # 檢查是否已註冊
        exists = collection.find_one({"email": req.account})
        if exists:
            return {
                "success": False,
                "message": "此信箱已經註冊過，請直接登入。",
            }

        email_prefix = req.account.split("@")[0]

        # 嘗試從信箱前綴擷取前 8 碼數字作為學號 (user_id)
        if req.account.endswith("@me.mcu.edu.tw") and email_prefix[:8].isdigit():
            new_id = int(email_prefix[:8])
        elif email_prefix[:8].isdigit():
            new_id = int(email_prefix[:8])
        else:
            # 取得最大 user_id + 1 作為備案
            last_student = collection.find_one(
                {"user_id": {"$type": "number"}},
                sort=[("user_id", -1)]
            )
            new_id = (last_student["user_id"] if last_student else 3000) + 1

        reg_dept = get_dept_by_account_or_id(new_id) or get_dept_by_account_or_id(req.account)
        reg_dept_code = get_dept_code(reg_dept) if reg_dept else (str(new_id)[2:4] if len(str(new_id)) == 8 else "36")

        new_student = {
            "user_id": new_id,
            "student_name": req.account.split("@")[0],
            "email": req.account,
            "password": req.password,
            "department": reg_dept or "資訊工程學系",
            "department_id": reg_dept_code,
            "grade": "大一",
        }

        collection.insert_one(new_student)

        return {
            "success": True,
            "message": "註冊成功",
        }

    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/forgot-password")
def forgot_password(req: ForgotPasswordRequest):
    try:
        # 確認該信箱是否存在於學生資料庫
        student = db["STUDENT"].find_one({"email": req.email})
        if not student:
            return {"success": False, "message": "找不到此信箱對應的帳號"}

        # 產生 6 位數安全隨機驗證碼
        code = str(secrets.randbelow(900000) + 100000)

        # 儲存到 VERIFICATION_CODE 集合 (設定 10 分鐘後過期)
        db["VERIFICATION_CODE"].delete_many({"email": req.email}) # 刪除舊的驗證碼
        db["VERIFICATION_CODE"].insert_one({
            "email": req.email,
            "code": code,
            "expires_at": datetime.now() + timedelta(minutes=10)
        })

        # 這裡由於環境沒有設定 SMTP，先將驗證碼印在後端 Console，並提示使用者。
        # 實務上請使用 smtplib 將 code 寄出
        print(f"\n=============================================")
        print(f" [模擬發送信件] 收件人: {req.email}")
        print(f" [驗證碼]: {code}")
        print(f"=============================================\n")

        return {"success": True, "message": "驗證碼已寄出（請查看後端終端機模擬的信件）"}

    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/reset-password")
def reset_password(req: ResetPasswordRequest):
    try:
        # 尋找驗證碼記錄
        record = db["VERIFICATION_CODE"].find_one({
            "email": req.email,
            "code": req.code
        })

        if not record:
            return {"success": False, "message": "驗證碼錯誤或不存在"}

        # 檢查是否過期
        if datetime.now() > record["expires_at"]:
            return {"success": False, "message": "驗證碼已過期，請重新獲取"}

        # 更新密碼
        db["STUDENT"].update_one(
            {"email": req.email},
            {"$set": {"password": req.new_password}}
        )

        # 刪除已使用的驗證碼
        db["VERIFICATION_CODE"].delete_many({"email": req.email})

        return {"success": True, "message": "密碼修改成功，請使用新密碼登入！"}

    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# =============================================================
# 8. 學生聯絡簿
# =============================================================

# Python_BackEnd/main.py 端點 8
@app.get("/api/student/feed")
def get_student_feed(user_id: int = 3001):
    try:
        # 1. 查詢學生修課紀錄
        records = list(
            db["STUDENT_ACADEMIC_RECORD"].find({"user_id": user_id})
        )
        raw_ids = [r["course_id"] for r in records if "course_id" in r]

        my_course_ids = []
        for cid in raw_ids:
            my_course_ids.append(cid)
            try:
                my_course_ids.append(int(cid))
            except (ValueError, TypeError):
                pass
            my_course_ids.append(str(cid))
        my_course_ids = list(set(my_course_ids))

        # 2. 建立課程名稱對照
        courses = list(db["COURSE"].find({}))
        course_map = {}
        for course in courses:
            cid = str(course.get("id") or course.get("course_id"))
            cname = course.get("course_name") or course.get("name") or "課堂公告"
            course_map[cid] = cname

        # 3. 🌟 關鍵修復：查詢條件同時涵蓋「課程 ID」與「學生的 user_id (Moodle 通知)」
        col = db["NOTIFY"]
        user_queries = [
            {"user_id": user_id},
            {"user_id": str(user_id)},
        ]
        if my_course_ids:
            user_queries.append({"course_id": {"$in": my_course_ids}})

        query = {"$or": user_queries}
        docs = list(col.find(query).sort("_id", -1).limit(20))

        feeds = []
        for doc in docs:
            icon_map = {
                "作業提醒": "document-text-outline",
                "小考時程": "alert-circle-outline",
                "課堂公告": "megaphone-outline",
            }
            icon = doc.get("icon") or icon_map.get(doc.get("type"), "megaphone-outline")
            raw_cid = doc.get("course_id")

            # 🌟 優先採用 Moodle 或公告本身存下的 course_name
            cname = doc.get("course_name")
            if not cname:
                if raw_cid is not None:
                    cname = course_map.get(str(raw_cid), f"課程 {raw_cid}")
                else:
                    cname = "全校公告"

            raw_title = doc.get("title", "課堂公告")
            if raw_title.startswith("【") or cname == "Moodle":
                formatted_title = raw_title
            else:
                formatted_title = f"【{cname}】{raw_title}"

            feeds.append({
                "id": str(doc["_id"]),
                "icon": icon,
                "course_name": cname,
                "course_id": raw_cid,
                "title": formatted_title,
                "raw_title": raw_title,
                "content": doc.get("content", ""),
                "time": str(
                    doc.get("time") or doc.get("published_at") or doc.get("update_time") or "最新"
                ),
                "due_date": doc.get("due_date"),
            })

        return {
            "success": True,
            "user_id": user_id,
            "data": feeds,
        }

    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# =============================================================
# 9. 課程評價
# =============================================================

@app.get("/api/evaluations")
def get_evaluations(
    course_id: Optional[int] = None,
    page: int = 1,
    limit: int = 20,
):
    try:
        collection = db["COURSE_EVALUATION"]

        query = {}

        if course_id is not None:
            query["course_id"] = course_id

        total_count = collection.count_documents(query)

        total_pages = (
            max(1, (total_count + limit - 1) // limit)
            if total_count > 0
            else 1
        )

        skip = max(0, (page - 1) * limit)

        docs = list(
            collection.find(query).sort("_id", -1).skip(skip).limit(limit)
        )

        for doc in docs:
            doc["_id"] = str(doc["_id"])

        return {
            "success": True,
            "data": docs,
            "count": len(docs),
            "total_count": total_count,
            "page": page,
            "total_pages": total_pages,
            "limit": limit,
        }

    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# =============================================================
# 10. 新增課程評價（自動產生 eval_id）
# =============================================================

@app.post("/api/evaluations")
def create_evaluation(eval_data: EvaluationCreate):
    try:
        collection = db["COURSE_EVALUATION"]

        # 取目前最大的 eval_id + 1
        last = collection.find_one(
            {"eval_id": {"$type": "number"}},
            sort=[("eval_id", -1)],
        )
        next_id = (last["eval_id"] if last else 0) + 1

        new_eval = eval_data.dict()
        new_eval["eval_id"] = next_id

        result = collection.insert_one(new_eval)
        course_recommender.invalidate_cache()

        new_eval["_id"] = str(result.inserted_id)

        return {
            "success": True,
            "message": "評價儲存成功",
            "data": new_eval,
        }

    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# =============================================================
# 11. 學生已修課程（支援僅篩選已通過課程，並依照時間由新到舊排序）
# =============================================================

@app.get("/api/student/my-courses")
def get_student_courses(
    user_id: int,
    page: int = 1,
    limit: int = 100,
    passed_only: bool = True,
    sort_order: str = "asc",
):
    try:
        query = {"user_id": user_id}
        if passed_only:
            query["is_passed"] = True

        records = list(db["STUDENT_ACADEMIC_RECORD"].find(query))

        # 依照學期時間排序（asc: 從大一到大四由上到下; desc: 從大四到大一）
        records.sort(
            key=lambda r: parse_semester_sort_key(r.get("semester_term", "")),
            reverse=(sort_order == "desc"),
        )

        total_count = len(records)
        total_pages = (
            max(1, (total_count + limit - 1) // limit) if total_count > 0 else 1
        )
        skip = max(0, (page - 1) * limit)
        paged_records = records[skip : skip + limit]

        # 嘗試從 COURSE collection 尋找教師或系所資訊做補充
        course_ids = [r.get("course_id") for r in paged_records if r.get("course_id")]
        course_name_list = [
            r.get("course_name") for r in paged_records if r.get("course_name")
        ]

        course_meta_map = {}
        if course_ids or course_name_list:
            or_conditions = []
            if course_ids:
                cid_candidates = []
                for cid in course_ids:
                    cid_candidates.append(cid)
                    if isinstance(cid, str) and cid.isdigit():
                        cid_candidates.append(int(cid))
                    elif isinstance(cid, int):
                        cid_candidates.append(str(cid))
                or_conditions.append({"course_id": {"$in": cid_candidates}})
            if course_name_list:
                or_conditions.append({"course_name": {"$in": course_name_list}})

            if or_conditions:
                matched_courses = list(
                    db["COURSE"].find({"$or": or_conditions})
                )
                for mc in matched_courses:
                    if "course_id" in mc:
                        course_meta_map[str(mc["course_id"])] = mc
                    if "course_name" in mc:
                        course_meta_map[mc["course_name"]] = mc

        result_courses = []
        for r in paged_records:
            cid = r.get("course_id")
            cname = r.get("course_name", "未知課程")
            meta = (
                course_meta_map.get(str(cid))
                or course_meta_map.get(cname)
                or {}
            )

            raw_teacher = r.get("teacher") or meta.get("teacher")
            teacher = (
                raw_teacher
                if raw_teacher and raw_teacher not in ["專任教師", "授課教師"]
                else "---"
            )

            # 🌟 去除任何班級或校區字樣，僅保留純粹課程名稱與系所名稱
            clean_cname = re.sub(r"【.*?】|\[.*?\]", "", cname).strip()
            clean_cname = re.sub(
                r"\s*\(?(?:資工|資管|資傳|電通|電子|電機|人工|半導|商設|品設|數媒|建築|都防|動漫|企管|國企|財金|風保|會計|經金|統資|金科|新聞|廣電|廣銷|新媒|傳播|觀光|休閒|餐旅|應中|應英|應日|華語|法律|財法|公行|心理|犯防|生技|醫管|生工)[一二三四1234][甲乙丙丁]\)?",
                "",
                clean_cname,
            ).strip()
            clean_cname = re.sub(r"\s*\(?(?:[一二三四1234]年級)?[甲乙丙丁]班\)?", "", clean_cname).strip()
            clean_cname = re.sub(r"\s*\(?(?:桃園|台北|基河|金門)校區?\)?", "", clean_cname).strip() or cname

            raw_dept = r.get("department") or meta.get("department") or meta.get("domain") or "全校"
            clean_dept = re.sub(r"[一二三四1234]年級.*$", "", raw_dept).strip()
            clean_dept = re.sub(r"[甲乙丙丁]班.*$", "", clean_dept).strip() or raw_dept

            item = {
                "_id": str(r["_id"]),
                "course_id": cid if cid is not None else str(r["_id"]),
                "course_name": clean_cname,
                "teacher": teacher,
                "department": clean_dept,
                "grade": r.get("grade") or meta.get("grade") or "大學部",
                "category": r.get("category") or meta.get("category") or "必修",
                "semester_term": r.get("semester_term", ""),
                "credits": float(
                    r.get("earned_credits", r.get("credits", 0.0))
                ),
                "score": r.get("score"),
                "is_passed": bool(r.get("is_passed", True)),
            }
            result_courses.append(item)

        return {
            "success": True,
            "data": result_courses,
            "count": len(result_courses),
            "total_count": total_count,
            "page": page,
            "total_pages": total_pages,
            "limit": limit,
        }

    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# =============================================================
# 11.2 學生每日個人課表（依時間由早到晚排序、含上課地點與授課老師、每日凌晨 12 點更新）
# =============================================================

MCU_PERIOD_TIMES = {
    "0": ("07:30", "08:05", 0),
    "01": ("08:10", "09:00", 1),
    "1": ("08:10", "09:00", 1),
    "02": ("09:10", "10:00", 2),
    "2": ("09:10", "10:00", 2),
    "03": ("10:10", "11:00", 3),
    "3": ("10:10", "11:00", 3),
    "04": ("11:10", "12:00", 4),
    "4": ("11:10", "12:00", 4),
    "20": ("12:10", "13:00", 5),
    "Z": ("12:10", "13:00", 5),
    "05": ("13:10", "14:00", 6),
    "5": ("13:10", "14:00", 6),
    "06": ("14:10", "15:00", 7),
    "6": ("14:10", "15:00", 7),
    "07": ("15:10", "16:00", 8),
    "7": ("15:10", "16:00", 8),
    "08": ("16:10", "17:00", 9),
    "8": ("16:10", "17:00", 9),
    "09": ("17:05", "17:55", 10),
    "9": ("17:05", "17:55", 10),
    "10": ("18:00", "18:45", 11),
    "40": ("18:00", "18:45", 11),
    "E1": ("18:00", "18:45", 11),
    "11": ("18:50", "19:35", 12),
    "50": ("18:50", "19:35", 12),
    "E2": ("18:50", "19:35", 12),
    "12": ("19:40", "20:25", 13),
    "60": ("19:40", "20:25", 13),
    "E3": ("19:40", "20:25", 13),
    "13": ("20:30", "21:15", 14),
    "70": ("20:30", "21:15", 14),
    "E4": ("20:30", "21:15", 14),
}

WEEKDAY_NAME_MAP = {
    1: "星期一",
    2: "星期二",
    3: "星期三",
    4: "星期四",
    5: "星期五",
    6: "星期六",
    7: "星期日",
}

CHINESE_NUM_TO_DAY = {
    "1": 1, "一": 1,
    "2": 2, "二": 2,
    "3": 3, "三": 3,
    "4": 4, "四": 4,
    "5": 5, "五": 5,
    "6": 6, "六": 6,
    "7": 7, "日": 7, "天": 7, "七": 7,
}

_CACHED_MCU_COURSES = None

def get_cached_mcu_courses() -> List[Dict[str, Any]]:
    """
    自本地 mcu_courses.json 快取所有課程排程資料，避免離線或無法連線 MongoDB 時查無排程
    """
    global _CACHED_MCU_COURSES
    if _CACHED_MCU_COURSES is None:
        try:
            json_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "mcu_courses.json")
            if os.path.exists(json_path):
                with open(json_path, "r", encoding="utf-8") as f:
                    _CACHED_MCU_COURSES = json.load(f)
            else:
                _CACHED_MCU_COURSES = []
        except Exception as e:
            print(f"[警告] 讀取 mcu_courses.json 快取失敗: {e}")
            _CACHED_MCU_COURSES = []
    return _CACHED_MCU_COURSES


def find_course_details_from_mcu_catalog(
    course_name: str,
    course_id: str = "",
    teacher: str = "",
    semester_term: str = "",
    student_class: str = "",
    student_dept: str = "",
    student_campus: str = "",
) -> Dict[str, Any]:
    """
    自 COURSE 集合或本地 mcu_courses.json 比對開課排程與教室地點
    """
    candidates = []
    cid = str(course_id or "").strip()
    cname = str(course_name or "").strip()
    clean_name = re.sub(r"【.*?】|\[.*?\]|\(.*?\)|（.*?）", "", cname).strip()

    # 1. 優先從 MongoDB COURSE 集合查詢
    try:
        or_filters = []
        if cid and cid != cname:
            or_filters.append({"course_id": cid})
            if cid.isdigit():
                or_filters.append({"course_id": int(cid)})
        if cname:
            or_filters.append({"course_name": cname})
        if clean_name and clean_name != cname:
            or_filters.append({"course_name": clean_name})
        if or_filters:
            candidates = list(db["COURSE"].find({"$or": or_filters}).limit(50))
    except Exception:
        candidates = []

    # 2. 若 MongoDB 未命中或離線，自本地 mcu_courses.json 快取比對
    if not candidates:
        all_cached = get_cached_mcu_courses()
        for item in all_cached:
            item_cname = str(item.get("course_name", "")).strip()
            item_cid = str(item.get("course_id", "")).strip()
            if (cid and item_cid == cid) or (cname and item_cname == cname) or (clean_name and clean_name in item_cname):
                candidates.append(item)

    if not candidates:
        return {}

    # 3. 評分排序，選出最貼合當前學生排課的開課紀錄
    def calc_match_score(item):
        s = 0
        sched = str(item.get("schedule", "")).strip()
        if sched and sched != "---":
            s += 50
        if student_class and item.get("class_name") == student_class:
            s += 100
        item_teacher = str(item.get("teacher", "")).strip()
        if teacher and teacher not in ["---", "專任教師", "授課教師"] and (teacher in item_teacher or item_teacher in teacher):
            s += 60
        if semester_term and item.get("semester_term") == semester_term:
            s += 40
        if cid and str(item.get("course_id", "")).strip() == cid:
            s += 30
        if cname and item.get("course_name") == cname:
            s += 30
        if student_dept and student_dept in str(item.get("department", "")):
            s += 20
        if student_campus and student_campus in str(item.get("campus", "")):
            s += 10
        return s

    candidates.sort(key=calc_match_score, reverse=True)
    return candidates[0]


def extract_daily_periods(schedule_str: str, weekday_num: int) -> List[Dict[str, str]]:
    """
    從課堂排程字串（例如 '星期4:02 03 04節'）解析特定星期的節次與時間範圍，自動合併連續節次
    """
    results = []
    if not schedule_str:
        return results

    matches = re.finditer(r"(?:星期|週)?([1-7一二三四五六日]):?\s*([\w\s]+?)(?:節|$)", schedule_str)
    for m in matches:
        day_key = m.group(1).strip()
        parsed_day = CHINESE_NUM_TO_DAY.get(day_key)
        if parsed_day == weekday_num:
            periods_str = m.group(2).strip()
            raw_tokens = [p for p in re.split(r"[\s,]+", periods_str) if p and p != "節"]
            valid_tokens = [tok for tok in raw_tokens if tok in MCU_PERIOD_TIMES]
            if not valid_tokens:
                continue

            valid_tokens.sort(key=lambda t: MCU_PERIOD_TIMES[t][2])
            groups = []
            curr = [valid_tokens[0]]
            for t in valid_tokens[1:]:
                if MCU_PERIOD_TIMES[t][2] == MCU_PERIOD_TIMES[curr[-1]][2] + 1:
                    curr.append(t)
                else:
                    groups.append(curr)
                    curr = [t]
            if curr:
                groups.append(curr)

            for g in groups:
                start_time = MCU_PERIOD_TIMES[g[0]][0]
                end_time = MCU_PERIOD_TIMES[g[-1]][1]
                pr = f"第 {g[0]}~{g[-1]} 節" if len(g) > 1 else f"第 {g[0]} 節"
                results.append({
                    "start_time": start_time,
                    "end_time": end_time,
                    "period_range": pr,
                })
    return results


@app.get("/api/student/daily-schedule")
def get_student_daily_schedule(
    user_id: Union[int, str],
    date: Optional[str] = None,
    semester: Optional[str] = None,
):
    """
    依據該學生在「學生資訊系統」已同步的修課紀錄 (STUDENT_ACADEMIC_RECORD) 抓取當日課程：
    1. 僅抓取該生最新／當學期正在修讀的課程，過濾掉歷史學期的已修舊課。
    2. 比對開課排程與教室地點，以當日星期篩選。
    3. 按時間由早到晚嚴格排序。
    4. 若該生尚未同步學生資訊系統或當日無課，嚴格回傳空列表，不造假。
    """
    try:
        now = datetime.now()
        target_date = now
        if date:
            try:
                target_date = datetime.strptime(date, "%Y-%m-%d")
            except ValueError:
                target_date = now

        weekday_num = target_date.isoweekday()
        weekday_name = WEEKDAY_NAME_MAP.get(weekday_num, f"星期{weekday_num}")
        formatted_date_str = target_date.strftime("%Y年%m月%d日")
        today_date_str = target_date.strftime("%Y-%m-%d")

        # 0. 整理所有可能指涉此學生的辨識碼 (int / str / account)
        possible_uids = {user_id, str(user_id)}
        if str(user_id).isdigit():
            possible_uids.add(int(user_id))

        student_query = [
            {"user_id": user_id},
            {"user_id": str(user_id)},
        ]
        if str(user_id).isdigit():
            student_query.append({"user_id": int(user_id)})
        student_query.append({"student_id": str(user_id)})
        student_query.append({"account": str(user_id)})
        student_query.append({"email": f"{user_id}@mcu.edu.tw"})

        student_info = {}
        try:
            student_info = db["STUDENT"].find_one({"$or": student_query}) or {}
        except Exception:
            student_info = {}

        if student_info:
            if student_info.get("user_id") is not None:
                possible_uids.add(student_info["user_id"])
                possible_uids.add(str(student_info["user_id"]))
            if student_info.get("student_id"):
                possible_uids.add(str(student_info["student_id"]))
            if student_info.get("account"):
                possible_uids.add(str(student_info["account"]))

        student_class = student_info.get("class_name", "")
        student_dept = student_info.get("department", "")
        student_campus = (
            "桃園"
            if (
                "桃園" in student_class
                or "桃園" in str(student_info.get("campus", ""))
                or str(student_info.get("department_id", "")) in ["13", "14", "16", "36", "37"]
            )
            else "台北"
        )

        # 1. 查詢該學生已同步之修課紀錄 (STUDENT_ACADEMIC_RECORD)
        records = []
        try:
            records = list(
                db["STUDENT_ACADEMIC_RECORD"].find({
                    "$or": [
                        {"user_id": {"$in": list(possible_uids)}},
                        {"student_id": {"$in": [str(u) for u in possible_uids]}},
                    ]
                })
            )
        except Exception as e:
            print(f"[警告] 讀取 STUDENT_ACADEMIC_RECORD 失敗: {e}")
            records = []

        next_midnight = (target_date + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)

        # 2. 若該學生尚未從學生資訊系統同步修課資料，明確回傳尚未同步與空課表（不造假）
        if not records:
            return {
                "success": True,
                "has_synced": False,
                "message": "尚未同步學生資訊系統修課資料，請先至個人頁面同步以取得課表。",
                "date": today_date_str,
                "formatted_date": formatted_date_str,
                "weekday_text": weekday_name,
                "weekday_num": weekday_num,
                "semester_term": "",
                "total_courses": 0,
                "courses": [],
                "last_updated_at": now.strftime("%Y-%m-%d %H:%M:%S"),
                "next_refresh_at": next_midnight.strftime("%Y-%m-%d %H:%M:%S"),
            }

        # 3. 判定當前最新學期（過濾過往歷史學期的舊課程）
        all_terms = [
            str(r.get("semester_term", "")).strip()
            for r in records
            if str(r.get("semester_term", "")).strip()
        ]

        if semester and semester.strip():
            target_semester = semester.strip()
        else:
            target_semester = (
                max(all_terms, key=parse_semester_sort_key)
                if all_terms
                else ""
            )

        # 4. 嚴格僅挑選該學生在 target_semester 修讀之課程
        semester_courses = []
        seen_course_keys = set()
        for r in records:
            term = str(r.get("semester_term", "")).strip()
            if term != target_semester:
                continue

            # 排除已停修或退選之課程
            score_str = str(r.get("score", "")).strip()
            if score_str in ["W", "停修", "退選"]:
                continue

            cname = str(r.get("course_name", "")).strip()
            cid = str(r.get("course_id", "")).strip()
            dedup_key = cname or cid
            if not dedup_key or dedup_key in seen_course_keys:
                continue

            seen_course_keys.add(dedup_key)
            semester_courses.append(r)

        # 5. 為當學期課程比對排程 (schedule) 與上課教室 (classroom)
        daily_courses = []
        for r in semester_courses:
            cname = str(r.get("course_name", "")).strip()
            cid = str(r.get("course_id", "")).strip()
            cteacher = str(r.get("teacher", "")).strip()
            sched_str = str(r.get("schedule", "")).strip()
            classroom_name = str(r.get("classroom", "")).strip()

            # 若學生修課紀錄中無排程資訊，自校方開課總表進行精準比對
            if not sched_str:
                matched = find_course_details_from_mcu_catalog(
                    course_name=cname,
                    course_id=cid,
                    teacher=cteacher,
                    semester_term=target_semester,
                    student_class=student_class,
                    student_dept=student_dept,
                    student_campus=student_campus,
                )
                if matched:
                    sched_str = str(matched.get("schedule", "")).strip()
                    if not classroom_name or classroom_name in ["---", "校內指定教室"]:
                        classroom_name = str(matched.get("classroom", "")).strip()
                    if (not cteacher or cteacher in ["---", "專任教師", "授課教師"]) and matched.get("teacher"):
                        cteacher = str(matched.get("teacher", "")).strip()

            # 解析此課程是否在今日 (weekday_num) 有排課
            day_periods = extract_daily_periods(sched_str, weekday_num)
            if not day_periods:
                continue

            clean_cname = re.sub(r"【.*?】|\[.*?\]", "", cname).strip()
            final_teacher = (
                cteacher
                if cteacher and cteacher not in ["專任教師", "授課教師", "---"]
                else "任課教師"
            )
            final_classroom = (
                classroom_name
                if classroom_name and classroom_name not in ["---"]
                else "校內公佈教室"
            )

            for dp in day_periods:
                daily_courses.append({
                    "course_id": cid or clean_cname,
                    "course_name": clean_cname,
                    "teacher": final_teacher,
                    "classroom": final_classroom,
                    "schedule_raw": sched_str,
                    "period_range": dp["period_range"],
                    "time_range": f"{dp['start_time']} - {dp['end_time']}",
                    "start_time": dp["start_time"],
                    "end_time": dp["end_time"],
                    "semester_term": target_semester,
                })

        # 6. 嚴格由早到晚排序 (依 start_time 升冪排序)
        daily_courses.sort(key=lambda item: item["start_time"])

        return {
            "success": True,
            "has_synced": True,
            "date": today_date_str,
            "formatted_date": formatted_date_str,
            "weekday_text": weekday_name,
            "weekday_num": weekday_num,
            "semester_term": target_semester,
            "total_courses": len(daily_courses),
            "courses": daily_courses,
            "last_updated_at": now.strftime("%Y-%m-%d %H:%M:%S"),
            "next_refresh_at": next_midnight.strftime("%Y-%m-%d %H:%M:%S"),
        }

    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# =============================================================
# 11.1 學生已修課程同步與取得（爬蟲一鍵完成）
# =============================================================

@app.post("/api/student/sync-and-get-courses")
def sync_and_get_courses(req: AutoSyncCoursesRequest):
    try:
        # 1. 尋找學生密碼
        password = req.mcu_password
        if not password:
            student = db["STUDENT"].find_one({"user_id": req.user_id})
            if not student and str(req.user_id).isdigit():
                student = db["STUDENT"].find_one({"user_id": int(req.user_id)})

            if student and student.get("password"):
                password = str(student["password"])

        if not password:
            return {
                "success": False,
                "require_password": True,
                "message": "尚未儲存校務系統密碼，請輸入學生資訊系統密碼以進行同步。",
            }

        # 2. 執行爬蟲
        student_id_str = str(req.mcu_account).strip() if req.mcu_account else str(req.user_id).strip()
        summary, courses, student_info, competencies = crawl_mcu_transcript(
            student_id_str, password
        )

        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        # 3. 儲存至 STUDENT_ACADEMIC_RECORD
        for c in courses:
            db["STUDENT_ACADEMIC_RECORD"].update_one(
                {
                    "user_id": req.user_id,
                    "course_name": c["course_name"],
                    "semester_term": c["semester_term"],
                },
                {
                    "$set": {
                        **c,
                        "user_id": req.user_id,
                        "student_id": student_id_str,
                        "updated_at": now_str,
                    }
                },
                upsert=True,
            )

        # 4. 更新 STUDENT 集合
        update_fields = {
            "total_taken_credits": summary.get("total_taken", 0),
            "total_grad_credits": summary.get("total_grad_credit", 0),
            "unlisted_credits": summary.get("unlisted_credit", 0),
            "audit_updated_at": now_str,
            "competencies": competencies,
        }
        if student_info.get("grade"):
            update_fields["grade"] = student_info["grade"]
        if student_info.get("student_name"):
            update_fields["student_name"] = student_info["student_name"]

        db["STUDENT"].update_one(
            {"user_id": req.user_id},
            {"$set": update_fields},
            upsert=True,
        )
        course_recommender.invalidate_cache()

        # 5. 回傳已通過且排序之課程（由大一到大四 asc 排序）
        passed_courses = [c for c in courses if c.get("is_passed")]
        passed_courses.sort(
            key=lambda r: parse_semester_sort_key(r.get("semester_term", "")),
            reverse=False,
        )

        formatted_courses = []
        for c in passed_courses:
            raw_teacher = c.get("teacher")
            teacher = (
                raw_teacher
                if raw_teacher and raw_teacher not in ["專任教師", "授課教師"]
                else "---"
            )
            formatted_courses.append({
                "course_id": c.get("course_id", ""),
                "course_name": c.get("course_name", "未知課程"),
                "teacher": teacher,
                "department": c.get("department", "全校"),
                "grade": c.get("grade", "大學部"),
                "category": c.get("category", "必修"),
                "semester_term": c.get("semester_term", ""),
                "credits": float(c.get("earned_credits", c.get("credits", 0.0))),
                "score": c.get("score"),
                "is_passed": True,
            })

        return {
            "success": True,
            "message": f"成功同步 {len(courses)} 門課程（共 {len(passed_courses)} 門通過）！",
            "synced_count": len(courses),
            "passed_count": len(passed_courses),
            "data": formatted_courses,
        }

    except MCUAuthError as e:
        return {
            "success": False,
            "require_password": True,
            "message": f"校務系統登入失敗: {str(e)}，請重新輸入密碼。",
        }
    except MCUCrawlerError as e:
        raise HTTPException(status_code=502, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"伺服器內部錯誤: {str(e)}")


# =============================================================
# 12. 全校課程搜尋（科系對照請參見 6.5 模組之 MCU_DEPT_CODES）
# =============================================================


@app.get("/api/courses/departments")
def get_all_departments():
    """取得銘傳大學現有所有系所清單（依照銘傳大學科系代號排序）"""
    official_depts = [
        "全部",
        "通識教育中心",
        "外語教學中心",
        "體育室",
        "數位媒體設計學系",
        "師資培育中心",
        "企業管理學系",
        "資訊管理學系",
        "觀光事業學系",
        "影音新聞暨社群傳播學系",
        "應用統計與資料科學學系",
        "休閒遊憩管理學系",
        "餐旅管理學系",
        "商業設計學系",
        "商品設計學系",
        "建築學系",
        "廣告暨策略行銷學系",
        "新聞與大眾傳播學士學位學程",
        "強化體能健康促進學分學程",
        "傳播學院全媒體大一不分系學士班",
        "新媒體暨傳播管理學系",
        "廣播電視學系",
        "資訊工程學系",
        "資訊傳播工程學系",
        "犯罪防治學系",
        "生物科技學系",
        "醫療資訊與管理學系",
        "法律學系",
        "應用英語學系",
        "應用日語學系",
        "金融科技應用學士學位學程",
        "旅遊與觀光學士學位學程",
        "會計學系",
        "資訊應用與金融保險學系",
        "財務金融學系",
        "國際企業學系",
        "國際事務與外交學士學位學程",
        "諮商臨床與工商心理學系",
        "諮商臨床與工商心理學系碩士班諮商心理學組",
        "諮商臨床與工商心理學系碩士班臨床心理學組",
        "金融學系",
        "財金法律學系",
        "生物醫學工程學系",
        "公共事務與行政管理學系",
        "高階經理碩士在職學位學程",
        "金融智慧與永續未來學分學程",
        "都市設計與永續發展學系",
        "人工智慧應用學系",
        "半導體應用學士學位學程",
        "動漫文創設計學士學位學程",
        "應用中文與華語文教學系",
        "工商管理學士學位學程泰國境外專班",
        "電腦與通訊工程學系",
        "電子工程學系",
        "教育研究所",
        "電機工程學系",
        "金融科技應用學系",
        "時尚與創新管理學士學位學程",
        "資訊科技應用與管理學士學位學程",
        "國際事務碩士學位學程",
        "國際企業與貿易學士學位學程",
        "流行音樂與舞蹈學士學位學程",
        "金融科技碩士學位學程",
        "國防行政管理進修學士學位學程",
        "國際班",
        "金門校區(不分系所)",
    ]
    try:
        db_depts = db["COURSE"].distinct("department")
        merged = set(d for d in db_depts if d and d != "全部")
        for d in official_depts:
            if d and d != "全部":
                merged.add(d)
        sorted_depts = sorted(list(merged), key=lambda x: (get_dept_code(x), x))
        return {"success": True, "data": ["全部"] + sorted_depts}
    except Exception:
        sorted_depts = sorted([d for d in official_depts if d != "全部"], key=lambda x: (get_dept_code(x), x))
        return {"success": True, "data": ["全部"] + sorted_depts}


@app.get("/api/courses/search")
def search_courses(
    department: str = "全部",
    grade: str = "全部",
    category: str = "全部",
    campus: Optional[str] = None,
    keyword: Optional[str] = None,
    limit: int = 200,
    skip: int = 0,
    distinct_by_name: bool = False,
):
    """
    詳細課程檢索：支援依科系、年級（大一~大四/1~4）、修別、校區、關鍵字進行全校課程檢索
    若 distinct_by_name=True，則對課程名稱去重，僅保留純粹課程名稱，並移除班級與校區資訊
    """
    try:
        conditions = []

        if department != "全部":
            if department in ["通識教育中心", "全校通識"]:
                conditions.append({
                    "$or": [
                        {"department": "通識教育中心"},
                        {"department": "全校通識"},
                        {"department": {"$regex": "通識", "$options": "i"}},
                        {"domain": {"$regex": "通識", "$options": "i"}},
                        {"category": "通識"},
                    ]
                })
            else:
                clean_dept = department.replace("學系", "").replace("系", "").replace("中心", "").strip()
                safe_dept = re.escape(clean_dept)
                conditions.append({
                    "$or": [
                        {"department": department},
                        {"department": {"$regex": safe_dept, "$options": "i"}},
                        {"domain": {"$regex": safe_dept, "$options": "i"}},
                    ]
                })

        if grade != "全部":
            grade_map = {
                "1": ["1", "大一", "一年級"],
                "2": ["2", "大二", "二年級"],
                "3": ["3", "大三", "三年級"],
                "4": ["4", "大四", "四年級"],
                "大一": ["1", "大一", "一年級"],
                "大二": ["2", "大二", "二年級"],
                "大三": ["3", "大三", "三年級"],
                "大四": ["4", "大四", "四年級"],
            }
            candidates = grade_map.get(grade, [grade])
            conditions.append({
                "$or": [
                    {"grade": {"$in": candidates}},
                    {"raw_grade": {"$in": candidates}},
                ]
            })

        if category != "全部":
            conditions.append({"category": category})

        if campus and campus not in ["全部", "全部校區"]:
            clean_campus = campus.replace("校區", "").strip()
            if clean_campus in ["基和", "基河"]:
                conditions.append({
                    "$or": [
                        {"campus": "基河"},
                        {"campus": "基和"},
                        {"classroom": {"$regex": "基[河和]", "$options": "i"}},
                    ]
                })
            else:
                safe_campus = re.escape(clean_campus)
                conditions.append({
                    "$or": [
                        {"campus": clean_campus},
                        {"campus": {"$regex": safe_campus, "$options": "i"}},
                        {"classroom": {"$regex": safe_campus, "$options": "i"}},
                    ]
                })

        if keyword and keyword.strip():
            kw = keyword.strip()
            safe_kw = re.escape(kw)
            conditions.append({
                "$or": [
                    {"course_name": {"$regex": safe_kw, "$options": "i"}},
                    {"teacher": {"$regex": safe_kw, "$options": "i"}},
                    {"course_id": {"$regex": safe_kw, "$options": "i"}},
                    {"class_name": {"$regex": safe_kw, "$options": "i"}},
                    {"classroom": {"$regex": safe_kw, "$options": "i"}},
                ]
            })

        query = {"$and": conditions} if conditions else {}

        # 若需要去重（純課程名稱模式，排除班級與校區），取足量資料後以純課程名稱聚合
        fetch_limit = limit if not distinct_by_name else max(limit * 3, 500)
        courses = list(db["COURSE"].find(query).skip(skip).limit(fetch_limit))

        for course in courses:
            course["_id"] = str(course["_id"])
            course.setdefault("teacher", "授課教師")
            course.setdefault("department", course.get("domain", "全校通識"))
            course.setdefault("grade", "大三")
            course.setdefault("category", "選修")

        if distinct_by_name:
            seen_names = set()
            distinct_courses = []
            for c in courses:
                raw_name = c.get("course_name", "").strip()
                # 去除任何班級或校區標籤
                clean_name = re.sub(r"【.*?】|\[.*?\]", "", raw_name).strip()
                clean_name = re.sub(
                    r"\s*\(?(?:資工|資管|資傳|電通|電子|電機|人工|半導|商設|品設|數媒|建築|都防|動漫|企管|國企|財金|風保|會計|經金|統資|金科|新聞|廣電|廣銷|新媒|傳播|觀光|休閒|餐旅|應中|應英|應日|華語|法律|財法|公行|心理|犯防|生技|醫管|生工)[一二三四1234][甲乙丙丁]\)?",
                    "",
                    clean_name,
                ).strip()
                clean_name = re.sub(r"\s*\(?(?:[一二三四1234]年級)?[甲乙丙丁]班\)?", "", clean_name).strip()
                clean_name = re.sub(r"\s*\(?(?:桃園|台北|基河|金門)校區?\)?", "", clean_name).strip() or raw_name

                # 以 (課名, 教師) 唯一識別
                dedup_key = (clean_name, c.get("teacher", ""))
                if dedup_key not in seen_names:
                    seen_names.add(dedup_key)
                    item = dict(c)
                    item["course_name"] = clean_name
                    # 徹底移除班級與校區/教室欄位
                    item.pop("class_name", None)
                    item.pop("class_code", None)
                    item.pop("classroom", None)
                    item.pop("campus", None)
                    item.pop("schedule", None)
                    distinct_courses.append(item)
                    if len(distinct_courses) >= limit:
                        break

            return {
                "success": True,
                "count": len(distinct_courses),
                "total": len(distinct_courses),
                "data": distinct_courses,
            }

        total_count = db["COURSE"].count_documents(query)
        return {
            "success": True,
            "count": len(courses),
            "total": total_count,
            "data": courses,
        }

    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/courses/crawl")
def trigger_crawl_courses(dept: Optional[str] = None, by_grade: bool = True):
    """手動觸發爬取銘傳大學最新開課資料並更新至資料庫"""
    try:
        from crawl_all_courses import run_crawler
        courses = run_crawler(dept_filter=dept, by_grade=by_grade)
        return {
            "success": True,
            "count": len(courses) if courses else 0,
            "message": "全校開課課程爬取並更新完成！"
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# =============================================================
# 13. 老師發布公告
# =============================================================

@app.post("/api/announcements")
def create_announcement(data: AnnouncementCreate):
    try:
        col = db["NOTIFY"]

        doc = {
            "title": data.title,
            "content": data.content,
            "course_id": data.course_id,
            "teacher_id": data.teacher_id,
            "due_date": data.expires_at,
            "type": data.type,
            "update_time": datetime.now().strftime("%Y-%m-%d %H:%M"),
            "published_at": datetime.now().strftime("%Y年%m月%d日"),
        }

        result = col.insert_one(doc)

        doc["_id"] = str(result.inserted_id)

        return {
            "success": True,
            "message": "公告已發布至雲端",
            "data": doc,
        }

    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# =============================================================
# 14. 老師歷史公告
# =============================================================

@app.get("/api/teacher/announcements")
def get_teacher_announcements(
    teacher_id: int = 1001,
    course_id: Optional[int] = None,
):
    try:
        col = db["NOTIFY"]

        query = {}

        if course_id is not None:
            query["course_id"] = course_id
        elif teacher_id is not None:
            query["teacher_id"] = teacher_id

        docs = list(col.find(query).sort("_id", -1))

        announcements = []

        for doc in docs:
            announcements.append({
                "id": str(doc["_id"]),
                "title": doc.get("title", ""),
                "content": doc.get("content", ""),
                "expiresAt": str(doc.get("due_date", "未設定")),
                "publishedAt": str(
                    doc.get("published_at", doc.get("update_time", "最新"))
                ),
                "course_id": doc.get("course_id"),
            })

        return {
            "success": True,
            "data": announcements,
        }

    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# =============================================================
# 15. 老師刪除公告
# =============================================================

@app.delete("/api/announcements/{announcement_id}")
def delete_announcement(announcement_id: str):
    try:
        col = db["NOTIFY"]

        result = col.delete_one({"_id": ObjectId(announcement_id)})

        if result.deleted_count > 0:
            return {
                "success": True,
                "message": "公告已成功刪除",
            }

        return {
            "success": False,
            "message": "找不到該公告",
        }

    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# =============================================================
# 16. 校級公告
# =============================================================

@app.get("/api/announcements/school")
def get_school_announcements():
    try:
        col = db["NOTIFY"]

        # 🌟 嚴格過濾：僅撈取真正的校級公告，堅決排除特定學生的個人 Moodle 課堂回饋/通知
        query = {
            "type": "校級公告",
            "course_name": {"$ne": "Moodle"},
            "is_moodle": {"$ne": True},
            "$or": [
                {"user_id": None},
                {"user_id": {"$exists": False}},
            ],
        }

        docs = list(col.find(query).sort("_id", -1).limit(10))

        results = []

        for doc in docs:
            results.append({
                "id": str(doc["_id"]),
                "title": doc.get("title", "校級公告"),
                "content": doc.get("content", ""),
                "publishedAt": str(
                    doc.get("published_at") or doc.get("update_time") or "最新"
                ),
            })

        return {
            "success": True,
            "data": results,
        }

    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# =============================================================
# =============================================================
# 管理員 API
# =============================================================
# =============================================================


# =============================================================
# 17. 管理員：取得所有公告
# =============================================================

@app.get("/api/manager/announcements")
def get_manager_announcements():
    try:
        col = db["NOTIFY"]

        # 🌟 排除個人 Moodle 課程通知，僅供管理員管理校級與課堂公告
        query = {
            "course_name": {"$ne": "Moodle"},
            "is_moodle": {"$ne": True},
            "$or": [
                {"user_id": None},
                {"user_id": {"$exists": False}},
            ],
        }

        docs = list(col.find(query).sort("_id", -1))

        announcements = []

        for doc in docs:
            announcements.append({
                "id": str(doc["_id"]),
                "title": doc.get("title", ""),
                "content": doc.get("content", ""),
                "course_id": doc.get("course_id"),
                "type": doc.get("type", ""),
                "due_date": doc.get("due_date"),
                "update_ta_id": doc.get("update_ta_id"),
                "update_time": doc.get("update_time", ""),
            })

        return {
            "success": True,
            "count": len(announcements),
            "data": announcements,
        }

    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# =============================================================
# 18. 管理員：發布校級公告
# =============================================================

@app.post("/api/manager/announcements")
def create_manager_announcement(data: ManagerAnnouncementCreate):
    try:
        col = db["NOTIFY"]

        now = datetime.now()

        doc = {
            "notify_id": None,
            "course_id": None,
            "title": data.title,
            "content": data.content,
            "due_date": normalize_due_date(data.due_date),
            "type": data.type,
            "published_at": now.strftime("%Y年%m月%d日"),
            "last_synced_at": now,
            "update_ta_id": None,
            "update_time": now.strftime("%Y-%m-%d %H:%M"),
        }

        result = col.insert_one(doc)

        doc["_id"] = str(result.inserted_id)

        return {
            "success": True,
            "message": "校級公告發布成功",
            "data": doc,
        }

    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# =============================================================
# 19. 管理員：修改公告
# =============================================================

@app.put("/api/manager/announcements/{announcement_id}")
def update_manager_announcement(
    announcement_id: str,
    data: ManagerAnnouncementUpdate,
):
    object_id = to_object_id(announcement_id)

    try:
        col = db["NOTIFY"]

        update_data = {}

        if data.title is not None:
            update_data["title"] = data.title

        if data.content is not None:
            update_data["content"] = data.content

        if data.due_date is not None:
            update_data["due_date"] = normalize_due_date(data.due_date)

        if data.type is not None:
            update_data["type"] = data.type

        update_data["update_time"] = datetime.now().strftime("%Y-%m-%d %H:%M")

        result = col.update_one(
            {"_id": object_id},
            {"$set": update_data},
        )

        if result.matched_count == 0:
            return {
                "success": False,
                "message": "找不到該公告",
            }

        return {
            "success": True,
            "message": "公告修改成功",
        }

    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# =============================================================
# 20. 管理員：刪除公告
# =============================================================

@app.delete("/api/manager/announcements/{announcement_id}")
def delete_manager_announcement(announcement_id: str):
    object_id = to_object_id(announcement_id)

    try:
        col = db["NOTIFY"]

        result = col.delete_one({"_id": object_id})

        if result.deleted_count == 0:
            return {
                "success": False,
                "message": "找不到該公告",
            }

        return {
            "success": True,
            "message": "公告刪除成功",
        }

    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# =============================================================
# 21. 管理員：取得所有帳號
# =============================================================

@app.get("/api/manager/accounts")
def get_manager_accounts():
    try:
        accounts = []

        # ---------------------------------------------------------
        # 學生
        # ---------------------------------------------------------
        for student in db["STUDENT"].find({}):
            accounts.append({
                "user_id": student.get("user_id"),
                "name": student.get("student_name", ""),
                "role": "student",
                "department_id": student.get("department_id"),
                "grade": student.get("grade"),
            })

        # ---------------------------------------------------------
        # 老師
        # ---------------------------------------------------------
        for teacher in db["TEACHER"].find({}):
            accounts.append({
                "user_id": teacher.get("user_id"),
                "name": teacher.get("teacher_name", ""),
                "role": "teacher",
                "department_id": teacher.get("department_id"),
                "department_name": teacher.get("department_name", ""),
            })

        # ---------------------------------------------------------
        # 管理員
        # ---------------------------------------------------------
        for manager in db["MANAGER"].find({}):
            accounts.append({
                "user_id": manager.get("user_id"),
                "name": manager.get("manager_name", ""),
                "role": "Manager",
            })

        return {
            "success": True,
            "count": len(accounts),
            "data": accounts,
        }

    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# =============================================================
# 22. 管理員：修改帳號
# =============================================================

@app.put("/api/manager/accounts/{user_id}")
def update_manager_account(
    user_id: int,
    data: ManagerAccountUpdate,
):
    try:
        updated = False

        # ---------------------------------------------------------
        # 學生
        # ---------------------------------------------------------
        student_update = {}

        if data.name is not None:
            student_update["student_name"] = data.name

        if data.password is not None:
            student_update["password"] = data.password

        if student_update:
            result = db["STUDENT"].update_one(
                {"user_id": user_id},
                {"$set": student_update},
            )

            if result.matched_count > 0:
                updated = True

        # ---------------------------------------------------------
        # 老師
        # ---------------------------------------------------------
        teacher_update = {}

        if data.name is not None:
            teacher_update["teacher_name"] = data.name

        if data.password is not None:
            teacher_update["password"] = data.password

        if teacher_update:
            result = db["TEACHER"].update_one(
                {"user_id": user_id},
                {"$set": teacher_update},
            )

            if result.matched_count > 0:
                updated = True

        # ---------------------------------------------------------
        # 管理員
        # ---------------------------------------------------------
        manager_update = {}

        if data.name is not None:
            manager_update["manager_name"] = data.name

        if data.password is not None:
            manager_update["password"] = data.password

        if manager_update:
            result = db["MANAGER"].update_one(
                {"user_id": user_id},
                {"$set": manager_update},
            )

            if result.matched_count > 0:
                updated = True

        if not updated:
            return {
                "success": False,
                "message": "找不到該帳號",
            }

        return {
            "success": True,
            "message": "帳號修改成功",
        }

    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# =============================================================
# 23. 管理員：刪除帳號
# =============================================================

@app.delete("/api/manager/accounts/{user_id}")
def delete_manager_account(user_id: int):
    try:
        deleted = False

        # 刪除學生
        result = db["STUDENT"].delete_one({"user_id": user_id})
        if result.deleted_count > 0:
            deleted = True

        # 刪除老師
        result = db["TEACHER"].delete_one({"user_id": user_id})
        if result.deleted_count > 0:
            deleted = True

        # 刪除管理員
        result = db["MANAGER"].delete_one({"user_id": user_id})
        if result.deleted_count > 0:
            deleted = True

        # 刪除 USER
        result = db["USER"].delete_one({"user_id": user_id})
        if result.deleted_count > 0:
            deleted = True

        if not deleted:
            return {
                "success": False,
                "message": "找不到該帳號",
            }

        return {
            "success": True,
            "message": "帳號刪除成功",
        }

    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# =============================================================
# 24. 管理員：取得所有課程評價
# =============================================================

@app.get("/api/manager/evaluations")
def get_manager_evaluations():
    try:
        col = db["COURSE_EVALUATION"]

        docs = list(col.find({}).sort("_id", -1))

        evaluations = []

        for doc in docs:
            evaluations.append({
                "id": str(doc["_id"]),
                "eval_id": doc.get("eval_id"),
                "user_id": doc.get("user_id"),
                "course_id": doc.get("course_id"),
                "sweetness": doc.get("sweetness"),
                "easiness": doc.get("easiness"),
                "gains": doc.get("gains"),
                "comment": doc.get("comment", ""),
                "evaluation_status": doc.get("evaluation_status", ""),
                "manager_update_id": doc.get("manager_update_id"),
                "manager_update": doc.get("manager_update"),
            })

        return {
            "success": True,
            "count": len(evaluations),
            "data": evaluations,
        }

    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# =============================================================
# 25. 管理員：修改課程評價
# eval_key 可以是 MongoDB _id（24 位 hex）或數字 eval_id
# =============================================================

@app.put("/api/manager/evaluations/{eval_key}")
def update_manager_evaluation(
    eval_key: str,
    data: ManagerEvaluationUpdate,
):
    flt = evaluation_filter(eval_key)

    try:
        col = db["COURSE_EVALUATION"]

        update_data = {}

        if data.evaluation_status is not None:
            update_data["evaluation_status"] = data.evaluation_status

        if data.manager_update_id is not None:
            update_data["manager_update_id"] = data.manager_update_id

        if data.manager_update is not None:
            update_data["manager_update"] = data.manager_update

        if not update_data:
            return {
                "success": False,
                "message": "沒有要修改的內容",
            }

        result = col.update_one(flt, {"$set": update_data})

        if result.matched_count == 0:
            return {
                "success": False,
                "message": "找不到該課程評價",
            }

        return {
            "success": True,
            "message": "課程評價更新成功",
        }

    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# =============================================================
# 26. 管理員：刪除課程評價
# =============================================================

@app.delete("/api/manager/evaluations/{eval_key}")
def delete_manager_evaluation(eval_key: str):
    flt = evaluation_filter(eval_key)

    try:
        col = db["COURSE_EVALUATION"]

        result = col.delete_one(flt)

        if result.deleted_count == 0:
            return {
                "success": False,
                "message": "找不到該課程評價",
            }

        return {
            "success": True,
            "message": "課程評價刪除成功",
        }

    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

# =============================================================
# 27. 學生歷年成績爬蟲同步（數據不落地原則）
# =============================================================
@app.post("/api/student/sync-transcript")
def sync_transcript(req: SyncTranscriptRequest):
    try:
        # 1. 呼叫爬蟲（改為解構 3 個回傳值）
        summary, courses, student_info, competencies = crawl_mcu_transcript(
            req.mcu_account, req.mcu_password
        )

        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        # 2. 更新修課紀錄 (STUDENT_ACADEMIC_RECORD)
        for c in courses:
            db["STUDENT_ACADEMIC_RECORD"].update_one(
                {
                    "user_id": req.user_id,
                    "course_name": c["course_name"],
                    "semester_term": c["semester_term"],
                },
                {"$set": {**c, "user_id": req.user_id, "updated_at": now_str}},
                upsert=True,
            )

        # 3. 更新 STUDENT 集合
        update_fields = {
            "total_taken_credits": summary.get("total_taken", 0),
            "total_grad_credits": summary.get("total_grad_credit", 0),
            "unlisted_credits": summary.get("unlisted_credit", 0),
            "audit_updated_at": now_str,
            "competencies": competencies,  # 🌟 將抓到的檢定表存入資料庫
        }

        if student_info.get("grade"):
            update_fields["grade"] = student_info["grade"]
        if student_info.get("student_name"):
            update_fields["student_name"] = student_info["student_name"]

        db["STUDENT"].update_one(
            {"user_id": req.user_id},
            {"$set": update_fields},
            upsert=True,
        )
        course_recommender.invalidate_cache()

        return {
            "success": True,
            "message": "歷年成績與學分同步成功！",
            "synced_count": len(courses),
            "student_info": student_info,
            "competencies": competencies,
            "summary": summary,
        }

    except MCUAuthError as e:
        raise HTTPException(status_code=401, detail=str(e))
    except MCUCrawlerError as e:
        raise HTTPException(status_code=502, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"伺服器內部錯誤: {str(e)}")


# =============================================================
# 28. 學生畢業學分進度條（運算引擎）
# =============================================================
# Python_BackEnd/main.py 端點 28
@app.get("/api/student/graduation-progress")
def get_graduation_progress(user_id: int, required_threshold: int = 128):
    try:
        student_info = db["STUDENT"].find_one({"user_id": user_id})
        records = list(db["STUDENT_ACADEMIC_RECORD"].find({"user_id": user_id}))
        stored_competencies = (
            student_info.get("competencies", []) if student_info else []
        )

        # 🌟 精準判定：只要 student_info 含有 audit_updated_at，或資料庫有修課紀錄，就代表「已同步過」
        has_synced = bool(
            student_info and student_info.get("audit_updated_at")
        ) or bool(records)

        # 1. 尚未同步過的使用者：回傳 has_data: False
        if not has_synced:
            return {
                "success": True,
                "has_data": False,
                "message": "尚未同步校務成績，請先進行學分同步。",
                "progress_percentage": 0.0,
                "earned_credits": 0.0,
                "required_threshold": required_threshold,
                "remaining_credits": required_threshold,
                "category_breakdown": {},
                "courses_by_category": {},
                "competencies": [],
            }

        # 2. 已同步過的使用者：統計各向度學分
        categories: dict[str, float] = {}
        courses_by_category: dict[str, list] = {}
        calc_total = 0.0

        for r in records:
            cat = r.get("category", "其他")
            credit = float(r.get("earned_credits", r.get("credits", 0.0)))
            is_passed = r.get("is_passed", False)

            if is_passed:
                categories[cat] = round(categories.get(cat, 0.0) + credit, 1)
                calc_total += credit

            if cat not in courses_by_category:
                courses_by_category[cat] = []
            courses_by_category[cat].append({
                "course_name": r.get("course_name", "未知課程"),
                "credits": float(r.get("credits", 0.0)),
                "score": r.get("score"),
                "is_passed": is_passed,
            })

        official_credits = (
            student_info.get("total_grad_credits") if student_info else None
        )
        final_earned = (
            float(official_credits)
            if official_credits is not None and official_credits > 0
            else calc_total
        )
        percentage = min(
            100.0, round((final_earned / required_threshold) * 100, 1)
        )

        # 3. 🌟 關鍵修復：在最終回傳時補上 "competencies": stored_competencies
        return {
            "success": True,
            "has_data": True,
            "user_id": user_id,
            "progress_percentage": percentage,
            "earned_credits": final_earned,
            "required_threshold": required_threshold,
            "remaining_credits": max(
                0.0, round(required_threshold - final_earned, 1)
            ),
            "category_breakdown": categories,
            "courses_by_category": courses_by_category,
            "competencies": stored_competencies,  # 🌟 補回此行傳給手機
        }

    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# =============================================================
# 30. Gemini AI 核心輔助工具
# =============================================================

def call_gemini_api(prompt: str) -> Optional[str]:
    """呼叫 Google Gemini AI API（依序嘗試 gemini-2.0-flash 與 gemini-1.5-flash）"""
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        return None

    models = ["gemini-2.0-flash", "gemini-1.5-flash"]
    payload = {
        "contents": [
            {
                "parts": [
                    {"text": prompt}
                ]
            }
        ],
        "generationConfig": {
            "temperature": 0.7,
            "maxOutputTokens": 1500,
        }
    }

    for model in models:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
        try:
            resp = requests.post(
                url,
                headers={"Content-Type": "application/json"},
                json=payload,
                timeout=12,
                verify=False,
            )
            if resp.status_code == 200:
                data = resp.json()
                candidates = data.get("candidates", [])
                if candidates:
                    parts = candidates[0].get("content", {}).get("parts", [])
                    if parts:
                        return parts[0].get("text", "")
            else:
                print(f"[Gemini] {model} status {resp.status_code}: {resp.text[:180]}")
                if resp.status_code in [400, 401, 403]:
                    break
        except Exception as e:
            print(f"[Gemini] 呼叫 {model} 發生例外: {e}")

    return None


def extract_json_from_text(text: str) -> Optional[dict]:
    """從 AI 回傳文字中解析 JSON 格式"""
    if not text:
        return None
    try:
        return json.loads(text.strip())
    except Exception:
        pass

    match = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", text)
    if match:
        try:
            return json.loads(match.group(1).strip())
        except Exception:
            pass

    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end != -1 and end > start:
        try:
            return json.loads(text[start : end + 1])
        except Exception:
            pass

    return None


def resolve_student_department(
    student: Optional[dict] = None,
    req_dept: Optional[str] = None,
    user_id_or_account: Any = None,
) -> str:
    """
    智能解析學生所屬系所名稱：
    ★ 核心依據：根據學生登入帳號或學號 8 碼中左邊數來第 3、第 4 碼（index 2:4）對應科系做推薦
    1. 優先使用請求明確指定之系所 (req_dept，非全部)
    2. 優先根據登入帳號或學號（8碼）左邊數來第 3、第 4 碼（dept_code）對應之科系
       - 來源涵蓋：user_id_or_account、student['user_id']、student['email']、student['account']
       - 範例：11360001 (資工36) -> 資訊工程學系；11140001 (觀光14) -> 觀光事業學系
    3. 解析 class_name (例如 觀三甲 -> 觀光事業學系；資管三乙 -> 資訊管理學系)
    4. 使用 STUDENT 文件中的 department 欄位（若非全部）
    5. 查 COURSE 反查 dept_code 符合 student.department_id 的系所
    6. 預設返回「資訊工程學系」
    """
    if req_dept and req_dept.strip() and req_dept.strip() != "全部":
        return req_dept.strip()

    # 🌟 核心規則：檢查登入帳號或學號中左邊數來第 3、第 4 碼
    account_candidates = [
        user_id_or_account,
        student.get("user_id") if student else None,
        student.get("email") if student else None,
        student.get("account") if student else None,
        student.get("student_id") if student else None,
    ]

    for cand in account_candidates:
        dept_from_acct = get_dept_by_account_or_id(cand)
        if dept_from_acct:
            # 同步校正 student 資料庫文件中的 department 與 department_id
            if student and student.get("_id"):
                code = get_dept_code(dept_from_acct)
                if student.get("department") != dept_from_acct or student.get("department_id") != code:
                    try:
                        db["STUDENT"].update_one(
                            {"_id": student["_id"]},
                            {"$set": {"department": dept_from_acct, "department_id": code}}
                        )
                        student["department"] = dept_from_acct
                        student["department_id"] = code
                    except Exception:
                        pass
            return dept_from_acct

    if not student:
        return "資訊工程學系"

    class_name = student.get("class_name") or ""
    if class_name:
        prefix = re.sub(r"[一二三四1234].*$", "", class_name).strip()
        if prefix:
            match = db["COURSE"].find_one({"class_name": {"$regex": f"^{re.escape(prefix)}"}})
            if match and match.get("department"):
                return match["department"]
            match_dept = db["COURSE"].find_one({"department": {"$regex": re.escape(prefix)}})
            if match_dept and match_dept.get("department"):
                return match_dept["department"]

    dept = student.get("department")
    if dept and str(dept).strip() and str(dept).strip() != "全部":
        return str(dept).strip()

    dept_id = student.get("department_id")
    if dept_id is not None:
        match = db["COURSE"].find_one({"dept_code": str(dept_id)})
        if not match and str(dept_id).isdigit():
            match = db["COURSE"].find_one({"dept_code": int(dept_id)})
        if match and match.get("department"):
            return match["department"]

        teacher_doc = db["TEACHER"].find_one({"department_id": dept_id})
        if not teacher_doc and str(dept_id).isdigit():
            teacher_doc = db["TEACHER"].find_one({"department_id": int(dept_id)})
        if teacher_doc and teacher_doc.get("department_name"):
            return teacher_doc["department_name"]

    return "資訊工程學系"


# =============================================================
# 31. 趣味心理測驗（依使用者科系由 Gemini AI 隨機生成 3 題）
# =============================================================

@app.post("/api/quiz/generate")
def generate_quiz_questions(req: QuizGenerateRequest):
    """
    依據使用者的科系、年級與修課歷程，由 Gemini AI 隨機生成 3 道 2 選 1 趣味選課探索題目
    """
    try:
        raw_uid = req.user_id
        user_id = 3001
        if raw_uid is not None:
            try:
                user_id = int(raw_uid)
            except Exception:
                user_id = 3001

        student = db["STUDENT"].find_one({"user_id": user_id})
        if not student:
            student = db["STUDENT"].find_one({"user_id": str(user_id)})
        if not student and raw_uid is not None:
            student = db["STUDENT"].find_one({
                "$or": [
                    {"user_id": str(raw_uid)},
                    {"email": str(raw_uid)},
                    {"email": {"$regex": f"^{re.escape(str(raw_uid))}@"}},
                ]
            })

        # 解析精準所屬科系（依 8 碼帳號中左邊數來第 3、第 4 碼對應）
        department = resolve_student_department(student, req.department, user_id_or_account=raw_uid)

        # 解析年級
        grade_val = req.grade or (student.get("grade") if student else None) or "大三"
        if isinstance(grade_val, int) or (isinstance(grade_val, str) and str(grade_val).isdigit()):
            g_num = int(grade_val)
            grade = {1: "大一", 2: "大二", 3: "大三", 4: "大四"}.get(g_num, f"大{g_num}")
        else:
            grade = str(grade_val) if "大" in str(grade_val) else f"大{grade_val}"

        student_name = (
            (student.get("student_name") if student else "同學") or "同學"
        )

        records = list(
            db["STUDENT_ACADEMIC_RECORD"].find({"user_id": user_id})
        )
        if not records:
            records = list(
                db["STUDENT_ACADEMIC_RECORD"].find({"user_id": str(user_id)})
            )

        # 若歷年成績記錄中缺少 course_name，自 COURSE 集合反查補充
        for r in records:
            if not r.get("course_name") and r.get("course_id"):
                cid = str(r.get("course_id"))
                c_info = db["COURSE"].find_one({"course_id": cid})
                if not c_info and cid.isdigit():
                    c_info = db["COURSE"].find_one({"course_id": int(cid)})
                if c_info:
                    r["course_name"] = c_info.get("course_name")

        passed_records = [
            r for r in records
            if r.get("is_passed") or (r.get("score") is not None and float(r.get("score")) >= 60)
        ]
        total_credits = sum(
            float(r.get("earned_credits", r.get("credits", 0)))
            for r in passed_records
        )
        scored_records = [
            r
            for r in records
            if r.get("score") is not None
            and isinstance(r.get("score"), (int, float))
        ]
        avg_score = (
            round(sum(r["score"] for r in scored_records) / len(scored_records), 1)
            if scored_records
            else None
        )

        top_courses = sorted(
            scored_records, key=lambda x: x["score"], reverse=True
        )[:3]
        top_course_names = [
            f"{c.get('course_name')} ({c.get('score')}分)"
            for c in top_courses
            if c.get("course_name")
        ]
        recent_courses = [
            c.get("course_name")
            for c in passed_records[-5:]
            if c.get("course_name")
        ]

        prompt = f"""
你是一位專門為銘傳大學等大專院校學生規劃學業的溫暖選課導師與心理測驗專家。
請根據以下學生的個人學業資料與科系專業，隨機設計【恰好 3 道】「選課探索趣味心理測驗題目」：

學生資訊：
- 姓名：{student_name}
- 科系：{department}
- 年級：{grade}
- 已修學分：{total_credits} 學分
- 平均成績：{f"{avg_score}分" if avg_score else "良好"}
- 表現優勢科目：{', '.join(top_course_names) if top_course_names else '專業基礎科目'}
- 近期修課：{', '.join(recent_courses) if recent_courses else '各類必選修'}

出題規範：
1. 嚴格生成「恰好 3 道」測驗題目，題目要有隨機性與趣味性。
2. 每道題目必須是「2 選 1」（二選一）形式，選項字數簡潔鮮明（約 4~14 字）。
3. 題目必須緊密結合學生的科系專業（{department}）與年級階段（{grade}）。
   例如探討：實務專案作品 vs 理論深究、產業就業導向 vs 跨領域創新、高難度挑戰衝刺 vs 均衡扎實步調等抉擇。
4. 必須嚴格輸出 JSON 格式，切勿輸出任何非 JSON 的文字說明，格式如下：
{{
  "questions": [
    {{
      "id": 1,
      "question": "問題內容？",
      "options": ["選項 A", "選項 B"]
    }},
    {{
      "id": 2,
      "question": "問題內容？",
      "options": ["選項 A", "選項 B"]
    }},
    {{
      "id": 3,
      "question": "問題內容？",
      "options": ["選項 A", "選項 B"]
    }}
  ]
}}
"""
        ai_resp = call_gemini_api(prompt)
        parsed = extract_json_from_text(ai_resp) if ai_resp else None

        questions = None
        if (
            parsed
            and isinstance(parsed.get("questions"), list)
            and len(parsed["questions"]) == 3
        ):
            valid = True
            for q in parsed["questions"]:
                if not (
                    isinstance(q, dict)
                    and q.get("question")
                    and isinstance(q.get("options"), list)
                    and len(q["options"]) == 2
                ):
                    valid = False
                    break
            if valid:
                questions = parsed["questions"]

        if not questions:
            # 依據學生具體科系與年級動態生成之高品質情境化測驗題目（包含隨機種子變化）
            dept_topic_a = f"聚焦【{department}】核心實務與實戰應用"
            dept_topic_b = f"深耕【{department}】理論基礎與跨領域視野"

            if "觀光" in department:
                dept_topic_a = "國際禮儀與旅運觀光實務操作"
                dept_topic_b = "觀光產業行銷與規劃管理"
            elif "資管" in department or "資訊管理" in department:
                dept_topic_a = "聚焦企業資訊系統與程式開發"
                dept_topic_b = "數據分析與商業科技管理"
            elif "資工" in department or "資訊工程" in department:
                dept_topic_a = "核心演算法與實戰軟硬體專案"
                dept_topic_b = "新興科技探索與跨域系統整合"
            elif "數媒" in department or "設計" in department:
                dept_topic_a = "原創視覺概念與數位多媒體創作"
                dept_topic_b = "人機互動介面與專案實作"

            pool_q1 = [
                (f"身為【{department}】{grade}學生，這學期你更偏好哪種專業修課主軸？", [dept_topic_a, dept_topic_b]),
                (f"面對【{department}】未來的職涯接軌，你希望這學期優先強化？", ["業界實務操作與代表作產出", "專業證照與策略分析視野"]),
            ]
            pool_q2 = [
                ("面對選課的學分與課業節奏，你目前的策略傾向？", ["高收穫高挑戰，衝刺學科深度與GPA", "甜涼平衡，保留更多自主專案與實習時間"]),
                ("在課程評分與課堂型態上，你更喜歡哪種模式？", ["重視課堂互動與實作小組專題", "著重個人平時作業與期末測驗報告"]),
            ]
            pool_q3 = [
                ("展望畢業發展，你希望選修課程帶給你最大的助益是？", ["具體可展示的作品集與技術實力", "多元開闊的跨領域人脈與視野"]),
                ("如果本學期有一門熱門選修，你的選課抉擇依據是？", ["學長姐高分收穫評價與實用性", "課程內容創新且具探索挑戰性"]),
            ]

            p1 = random.choice(pool_q1)
            p2 = random.choice(pool_q2)
            p3 = random.choice(pool_q3)

            questions = [
                {"id": 1, "question": p1[0], "options": p1[1]},
                {"id": 2, "question": p2[0], "options": p2[1]},
                {"id": 3, "question": p3[0], "options": p3[1]},
            ]

        return {
            "success": True,
            "student": {
                "name": student_name,
                "department": department,
                "grade": grade,
                "avg_score": avg_score,
                "total_credits": total_credits,
            },
            "questions": questions,
            "is_ai_generated": bool(ai_resp and parsed),
        }

    except Exception as e:
        print(f"generate_quiz_questions 處理例外: {e}")
        return {
            "success": True,
            "student": {
                "name": "同學",
                "department": "觀光事業學系",
                "grade": "大三",
                "avg_score": 85.0,
                "total_credits": 72.0,
            },
            "questions": [
                {
                    "id": 1,
                    "question": "身為大專學生，這學期你更偏好哪種專業修課主軸？",
                    "options": ["聚焦專業實務與技能實作", "深耕學術理論與跨領域視野"],
                },
                {
                    "id": 2,
                    "question": "面對選課的學分與課業節奏，你目前的策略傾向？",
                    "options": ["高收穫高挑戰，衝刺專業深度", "甜涼平衡，保留更多自主時間"],
                },
                {
                    "id": 3,
                    "question": "展望未來的畢業與職涯接軌，你希望這學期的選課能帶給你？",
                    "options": ["具體可展示的作品與就業實力", "多元開闊的跨領域視野與證照"],
                },
            ],
            "is_ai_generated": False,
        }


# =============================================================
# 32. 心理測驗推薦課程（參考課程評價，排列出前三個選修課程並寫出原因）
# =============================================================

@app.post("/api/quiz/recommend")
def recommend_courses_by_quiz(req: QuizRecommendRequest):
    """
    根據學生科系、年級與 3 道測驗作答結果，
    從現有開授的選修課程中，嚴格參考 COURSE_EVALUATION 課程評價訊息，
    排列出推薦前三個選修課程，並詳細寫出包含課程評價依據的推薦原因。
    """
    try:
        raw_uid = req.user_id
        user_id = 3001
        if raw_uid is not None:
            try:
                user_id = int(raw_uid)
            except Exception:
                user_id = 3001

        student = db["STUDENT"].find_one({"user_id": user_id})
        if not student:
            student = db["STUDENT"].find_one({"user_id": str(user_id)})
        if not student and raw_uid is not None:
            student = db["STUDENT"].find_one({
                "$or": [
                    {"user_id": str(raw_uid)},
                    {"email": str(raw_uid)},
                    {"email": {"$regex": f"^{re.escape(str(raw_uid))}@"}},
                ]
            })

        # 解析精準所屬科系（依 8 碼帳號中左邊數來第 3、第 4 碼對應）
        department = resolve_student_department(student, req.department, user_id_or_account=raw_uid)

        # 解析年級
        grade_val = req.grade or (student.get("grade") if student else None) or "大三"
        if isinstance(grade_val, int) or (isinstance(grade_val, str) and str(grade_val).isdigit()):
            g_num = int(grade_val)
            grade = {1: "大一", 2: "大二", 3: "大三", 4: "大四"}.get(g_num, f"大{g_num}")
        else:
            grade = str(grade_val) if "大" in str(grade_val) else f"大{grade_val}"

        student_name = (
            (student.get("student_name") if student else "同學") or "同學"
        )

        records = list(
            db["STUDENT_ACADEMIC_RECORD"].find({"user_id": user_id})
        )
        if not records:
            records = list(
                db["STUDENT_ACADEMIC_RECORD"].find({"user_id": str(user_id)})
            )

        passed_records = [
            r for r in records
            if r.get("is_passed") or (r.get("score") is not None and float(r.get("score")) >= 60)
        ]
        total_credits = sum(
            float(r.get("earned_credits", r.get("credits", 0)))
            for r in passed_records
        )
        scored_records = [
            r
            for r in records
            if r.get("score") is not None
            and isinstance(r.get("score"), (int, float))
        ]
        avg_score = (
            round(sum(r["score"] for r in scored_records) / len(scored_records), 1)
            if scored_records
            else None
        )

        top_courses = sorted(
            scored_records, key=lambda x: x["score"], reverse=True
        )[:3]
        top_course_names = [
            f"{c.get('course_name')} ({c.get('score')}分)"
            for c in top_courses
            if c.get("course_name")
        ]

        answers_text = "\n".join([
            f"- 第 {a.id} 題：{a.question} -> 選擇了：【{a.selected_option}】"
            for a in req.answers
        ])

        # ---------------------------------------------------------
        # 1. 查詢該系所現有開授的選修課程候選清單（排除學生已通過的課程）
        # ---------------------------------------------------------
        dept_code = get_dept_code(department)
        clean_dept = (
            department.replace("學系", "")
            .replace("系", "")
            .replace("學士學位學程", "")
            .replace("中心", "")
            .strip()
        )

        dept_query_or = [
            {"department": department},
            {"department": {"$regex": re.escape(clean_dept), "$options": "i"}},
            {"class_name": {"$regex": f"^{re.escape(clean_dept)}", "$options": "i"}},
        ]
        if dept_code:
            dept_query_or.append({"dept_code": dept_code})
            if dept_code.isdigit():
                dept_query_or.append({"dept_code": int(dept_code)})

        # 從 COURSE 查詢該系所開授的課程
        dept_raw_courses = list(
            db["COURSE"].find({"$or": dept_query_or}).limit(200)
        )

        # 學生已通過課程名稱集合（避免重複推薦，統一使用 normalize_course_key 對齊）
        passed_cnames = set()
        for r in passed_records:
            c_raw = r.get("course_name", "")
            if c_raw:
                passed_cnames.add(normalize_course_key(c_raw))

        dept_electives = []
        seen_names = set()
        for c in dept_raw_courses:
            raw_cname = c.get("course_name", "")
            clean_cname = re.sub(r"【.*?】|\[.*?\]", "", raw_cname).strip()
            clean_cname = re.sub(
                r"\s*\(?(?:資工|資管|資傳|電通|電子|電機|人工|半導|商設|品設|數媒|建築|都防|動漫|企管|國企|財金|風保|會計|經金|統資|金科|新聞|廣電|廣銷|新媒|傳播|觀光|休閒|餐旅|應中|應英|應日|華語|法律|財法|公行|心理|犯防|生技|醫管|生工)[一二三四1234][甲乙丙丁]\)?",
                "",
                clean_cname,
            ).strip()
            clean_cname = re.sub(r"\s*\(?(?:[一二三四1234]年級)?[甲乙丙丁]班\)?", "", clean_cname).strip()
            clean_cname = re.sub(r"\s*\(?(?:桃園|台北|基河|金門)校區?\)?", "", clean_cname).strip() or raw_cname

            # 排除已通過的課程
            if clean_cname in passed_cnames:
                continue

            category_val = str(c.get("category", "選修"))
            # 排除標註為「必」的課程，只保留選修或通識
            if "必" in category_val:
                continue

            teacher_name = c.get("teacher") or "授課教師"
            if teacher_name in ["專任教師", "None", None, ""]:
                teacher_name = "授課教師"

            capacity = c.get("capacity") or 60
            try:
                capacity = int(capacity)
            except Exception:
                capacity = 60

            enrolled = c.get("enrolled") or 0
            try:
                enrolled = int(enrolled)
            except Exception:
                enrolled = 0

            schedule = c.get("schedule") or "未公佈"
            classroom = c.get("classroom") or "未公佈"
            syllabus_url = c.get("syllabus_url") or "https://tch.mcu.edu.tw/sylwebqry/pro10_01.aspx"
            cid = str(c.get("course_id", "")).strip()

            if clean_cname not in seen_names:
                seen_names.add(clean_cname)

                # 🌟 查詢 COURSE_EVALUATION 課程評價數據
                eval_query = {
                    "$or": [
                        {"course_id": cid},
                        {"course_name": clean_cname},
                        {"course_name": raw_cname},
                    ]
                }
                if cid.isdigit():
                    eval_query["$or"].append({"course_id": int(cid)})

                eval_docs = list(db["COURSE_EVALUATION"].find(eval_query))
                sweet_list = [float(e["sweetness"]) for e in eval_docs if e.get("sweetness") is not None]
                easy_list = [float(e["easiness"]) for e in eval_docs if e.get("easiness") is not None]
                gain_list = [float(e["gains"]) for e in eval_docs if e.get("gains") is not None]
                eval_comments = [str(e["comment"]).strip() for e in eval_docs if e.get("comment") and str(e["comment"]).strip()]

                avg_sweetness = round(sum(sweet_list) / len(sweet_list), 1) if sweet_list else None
                avg_easiness = round(sum(easy_list) / len(easy_list), 1) if easy_list else None
                avg_gains = round(sum(gain_list) / len(gain_list), 1) if gain_list else None

                if eval_docs:
                    comments_summary = f"；學長姐短評：『{'、'.join(eval_comments[:2])}』" if eval_comments else ""
                    eval_summary_str = f"甜度 {avg_sweetness}★、涼度 {avg_easiness}★、收穫度 {avg_gains}★{comments_summary}"
                else:
                    eval_summary_str = "暫無學長姐評分短評，為本學期優質開課新亮點"

                dept_electives.append({
                    "course_id": cid,
                    "course_name": clean_cname,
                    "credits": float(c.get("credits") or 2.0 or 3.0),
                    "teacher": teacher_name,
                    "department": c.get("department", department),
                    "grade": c.get("grade") or "選修",
                    "category": "選修",
                    "capacity": capacity,
                    "enrolled": enrolled,
                    "schedule": schedule,
                    "classroom": classroom,
                    "syllabus_url": syllabus_url,
                    "eval_sweetness": avg_sweetness,
                    "eval_easiness": avg_easiness,
                    "eval_gains": avg_gains,
                    "eval_comments": eval_comments,
                    "eval_summary": eval_summary_str,
                })

        # 若該系篩出的選修課程不足 3 門，放寬補足全校其他選修
        if len(dept_electives) < 3:
            more_courses = list(
                db["COURSE"].find({"category": {"$regex": "選"}}).limit(60)
            )
            for c in more_courses:
                raw_cname = c.get("course_name", "")
                clean_cname = re.sub(r"【.*?】|\[.*?\]", "", raw_cname).strip()
                clean_cname = re.sub(
                    r"\s*\(?(?:資工|資管|資傳|電通|電子|電機|人工|半導|商設|品設|數媒|建築|都防|動漫|企管|國企|財金|風保|會計|經金|統資|金科|新聞|廣電|廣銷|新媒|傳播|觀光|休閒|餐旅|應中|應英|應日|華語|法律|財法|公行|心理|犯防|生技|醫管|生工)[一二三四1234][甲乙丙丁]\)?",
                    "",
                    clean_cname,
                ).strip()
                if clean_cname not in seen_names and clean_cname not in passed_cnames:
                    seen_names.add(clean_cname)
                    teacher_name = c.get("teacher") or "授課教師"
                    if teacher_name in ["專任教師", "None", None, ""]:
                        teacher_name = "授課教師"
                    capacity = c.get("capacity") or 60
                    try:
                        capacity = int(capacity)
                    except Exception:
                        capacity = 60
                    enrolled = c.get("enrolled") or 0
                    try:
                        enrolled = int(enrolled)
                    except Exception:
                        enrolled = 0

                    cid = str(c.get("course_id", "")).strip()
                    dept_electives.append({
                        "course_id": cid,
                        "course_name": clean_cname,
                        "credits": float(c.get("credits") or 2.0 or 3.0),
                        "teacher": teacher_name,
                        "department": c.get("department", department),
                        "grade": c.get("grade") or "選修",
                        "category": "選修",
                        "capacity": capacity,
                        "enrolled": enrolled,
                        "schedule": c.get("schedule") or "未公佈",
                        "classroom": c.get("classroom") or "未公佈",
                        "syllabus_url": c.get("syllabus_url") or "https://tch.mcu.edu.tw/sylwebqry/pro10_01.aspx",
                        "eval_sweetness": None,
                        "eval_easiness": None,
                        "eval_gains": None,
                        "eval_comments": [],
                        "eval_summary": "跨領域熱門選修，具備開闊視野",
                    })

        # ---------------------------------------------------------
        # 1.5 使用混合式協同過濾引擎 (User-Based + Item-Based + 測驗偏好 + 貝氏口碑) 對全部候選課排序
        # ---------------------------------------------------------
        extra_user_keys = [raw_uid]
        if student:
            for key_field in ("user_id", "student_id", "account"):
                if student.get(key_field) is not None:
                    extra_user_keys.append(student.get(key_field))

        answers_payload = [
            {
                "id": a.id,
                "question": a.question,
                "selected_option": a.selected_option,
            }
            for a in req.answers
        ]

        cf_result = course_recommender.rank_candidates(
            user_id=user_id,
            candidates=dept_electives,
            answers=answers_payload,
            extra_user_keys=extra_user_keys,
        )
        ranked_electives = cf_result["ranked_candidates"]
        cf_engine_mode = cf_result["engine_mode"]
        cf_neighbor_count = cf_result["neighbor_count"]
        user_history_count = cf_result["user_history_count"]

        electives_for_prompt = [
            {
                "course_name": e["course_name"],
                "credits": e["credits"],
                "teacher": e["teacher"],
                "capacity": e["capacity"],
                "enrolled": e["enrolled"],
                "schedule": e["schedule"],
                "classroom": e["classroom"],
                "grade": e["grade"],
                "course_evaluation_info": e["eval_summary"],
                "collaborative_filtering_info": e["cf_reason_tag"],
                "hybrid_match_score": e["match_score"],
                "similar_students_count": e["similar_students_count"],
                "related_taken_courses": e["related_taken_courses"],
            }
            for e in ranked_electives[:12]
        ]

        # ---------------------------------------------------------
        # 2. 構建 Gemini Prompt 要求結合協同過濾證據與課程評價，精選前三門選修並寫出原因
        # ---------------------------------------------------------
        prompt = f"""
你是一位專業且熱忱的大學校園選課諮詢顧問與職涯規劃專家。
系統已先透過【混合式協同過濾演算法（User-Based 相似同學分析 + Item-Based 關聯課程分析 + 貝氏口碑評價 + 測驗偏好）】從全系選修中篩選出最匹配的前 12 門候選課程。
請根據學生個人背景、3 題作答選擇、系統計算出的【協同過濾證據（collaborative_filtering_info、相似同學人數、關聯已修課）】以及【學長姐課程評價（甜度、涼度、收穫度與心得短評）】：
為他【排列出推薦前三個選修課程】並詳細寫出結合協同過濾依據與課程評價的推薦原因！

【學生檔案】
- 姓名：{student_name}
- 科系：{department}
- 年級：{grade}
- 已修學分：{total_credits} 學分
- 平均成績：{f"{avg_score}分" if avg_score else "良好"}
- 優勢科目：{', '.join(top_course_names) if top_course_names else '專業核心科目'}
- 協同過濾配對狀態：已比對 {cf_neighbor_count} 位修課軌跡相似之同學（引擎模式：{cf_engine_mode}）

【測驗題目與學生二選一作答】
{answers_text}

【經協同過濾預排序之該系所（{department}）前 12 門候選選修清單】：
{json.dumps(electives_for_prompt, ensure_ascii=False, indent=2)}

【產出規範】
1. 請從上述【候選清單】中，嚴選並排列出最契合該學生的【前三個選修課程】（嚴格推薦 rank 1, rank 2, rank 3 三門課程，優先尊重協同過濾排名與測驗作答風格）！
2. 為每一門推薦課程提供：
   - rank: 推薦順序數字 (1, 2, 3)
   - course_name: 課程名稱（必須完全取自候選清單）
   - recommend_reason: 專屬推薦理由。⚠️ 必須同時融入【協同過濾依據（例如相似同學推薦、關聯已修課）】與【學長姐課程評價（甜度、涼度、收穫度或短評）】，並說明為何契合其作答風格（約 40~75 字）！
3. 請嚴格以 JSON 格式回傳，切勿輸出任何非 JSON 的文字或 Markdown 註解，格式如下：
{{
  "title": "測驗結果稱號（例如：『【{department}】實戰專案型架構師』）",
  "analysis": "2~3 句話，分析學生的學習風格、思維特質與目前最適合的學習節奏。",
  "advice": "條理分明的選課策略建議（包含本學期學分安排心法、難易度搭配組合、以及未來升學/就業接軌叮嚀）。",
  "ranked_courses": [
    {{
      "rank": 1,
      "course_name": "選修課程名稱",
      "recommend_reason": "推薦理由說明（必須融入協同過濾依據、學長姐課程評價與作答契合度）..."
    }},
    {{
      "rank": 2,
      "course_name": "選修課程名稱",
      "recommend_reason": "推薦理由說明（必須融入協同過濾依據、學長姐課程評價與作答契合度）..."
    }},
    {{
      "rank": 3,
      "course_name": "選修課程名稱",
      "recommend_reason": "推薦理由說明（必須融入協同過濾依據、學長姐課程評價與作答契合度）..."
    }}
  ]
}}
"""
        ai_resp = call_gemini_api(prompt)
        parsed = extract_json_from_text(ai_resp) if ai_resp else None

        # ---------------------------------------------------------
        # 3. 整合協同過濾真實分數與 Gemini 推薦理由（確保前三個課程欄位齊全）
        # ---------------------------------------------------------
        def _build_default_reason(c_item: Dict[str, Any], idx_num: int) -> str:
            teacher_desc = (
                f"由【{c_item['teacher']}】老師指導"
                if c_item["teacher"] != "授課教師"
                else "由專業師資群授課"
            )
            cf_clause = c_item.get("cf_reason_tag", "")
            if c_item.get("eval_gains") or c_item.get("eval_sweetness"):
                eval_clause = f"學長姐口碑佳（收穫度 {c_item.get('eval_gains', 4.5)}★、甜度 {c_item.get('eval_sweetness', 4.0)}★）"
                if c_item.get("eval_comments"):
                    eval_clause += f"，短評提及『{c_item['eval_comments'][0]}』"
            else:
                eval_clause = "為系上精選優質選修課程"
            answer_ref = (
                req.answers[idx_num % len(req.answers)].selected_option
                if req.answers
                else "核心學習主軸"
            )
            prefix = f"{cf_clause}。" if cf_clause else ""
            return f"{prefix}同時契合你在測驗中選擇【{answer_ref}】的導向，{teacher_desc}，{eval_clause}，安排於{c_item.get('schedule', '校內時間')}，推薦列為本學期優先選修！"

        def _format_ranked_course(c_item: Dict[str, Any], rank_num: int, reason_text: str) -> Dict[str, Any]:
            return {
                "rank": rank_num,
                "course_id": c_item["course_id"],
                "course_name": c_item["course_name"],
                "credits": c_item["credits"],
                "teacher": c_item["teacher"],
                "grade": c_item["grade"],
                "category": "選修",
                "department": c_item["department"],
                "capacity": c_item.get("capacity", 60),
                "enrolled": c_item.get("enrolled", 0),
                "schedule": c_item.get("schedule", "未公佈"),
                "classroom": c_item.get("classroom", "未公佈"),
                "syllabus_url": c_item.get("syllabus_url", "https://tch.mcu.edu.tw/sylwebqry/pro10_01.aspx"),
                "match_score": c_item["match_score"],
                "eval_sweetness": c_item.get("eval_sweetness"),
                "eval_easiness": c_item.get("eval_easiness"),
                "eval_gains": c_item.get("eval_gains"),
                "eval_comments": c_item.get("eval_comments", []),
                "eval_summary": c_item.get("eval_summary", ""),
                "cf_score": c_item.get("cf_score"),
                "cf_method": c_item.get("cf_method"),
                "similar_students_count": c_item.get("similar_students_count", 0),
                "related_taken_courses": c_item.get("related_taken_courses", []),
                "cf_reason_tag": c_item.get("cf_reason_tag", ""),
                "score_breakdown": c_item.get("score_breakdown", {}),
                "recommend_reason": reason_text,
            }

        final_ranked_courses = []
        selected_course_names = set()
        c_map = {e["course_name"]: e for e in ranked_electives}

        if parsed and isinstance(parsed.get("ranked_courses"), list):
            for idx, rc in enumerate(parsed["ranked_courses"][:3]):
                rc_name = str(rc.get("course_name", "")).strip()
                matched_course = c_map.get(rc_name)
                if not matched_course and rc_name:
                    for k, v in c_map.items():
                        if rc_name in k or k in rc_name:
                            matched_course = v
                            break
                if matched_course and matched_course["course_name"] not in selected_course_names:
                    selected_course_names.add(matched_course["course_name"])
                    reason_text = rc.get("recommend_reason") or _build_default_reason(
                        matched_course, len(final_ranked_courses)
                    )
                    final_ranked_courses.append(
                        _format_ranked_course(
                            matched_course,
                            len(final_ranked_courses) + 1,
                            reason_text,
                        )
                    )

        # 若 Gemini 未產出完整 3 門或無 API 金鑰，以協同過濾混合演算法排序結果補齊至 3 門
        if len(final_ranked_courses) < 3 and ranked_electives:
            for c_item in ranked_electives:
                if len(final_ranked_courses) >= 3:
                    break
                if c_item["course_name"] in selected_course_names:
                    continue
                selected_course_names.add(c_item["course_name"])
                idx_num = len(final_ranked_courses)
                final_ranked_courses.append(
                    _format_ranked_course(
                        c_item,
                        idx_num + 1,
                        _build_default_reason(c_item, idx_num),
                    )
                )

        # 依混合協同過濾分數確保前三名順序一致並重新標註 rank 1~3
        final_ranked_courses.sort(
            key=lambda x: (x.get("match_score", 0), x.get("similar_students_count", 0)),
            reverse=True,
        )
        for i, item in enumerate(final_ranked_courses):
            item["rank"] = i + 1

        used_gemini = bool(ai_resp and parsed)
        if cf_engine_mode == "hybrid_cf":
            recommendation_engine = "hybrid_cf_gemini" if used_gemini else "hybrid_cf_local"
        elif cf_engine_mode == "dept_popularity_hybrid":
            recommendation_engine = "dept_popularity_gemini" if used_gemini else "dept_popularity_local"
        else:
            recommendation_engine = "cold_start_gemini" if used_gemini else "cold_start_fallback"

        title = (
            parsed.get("title")
            if (parsed and parsed.get("title"))
            else f"【{department}】實戰探索開拓者"
        )
        analysis = (
            parsed.get("analysis")
            if (parsed and parsed.get("analysis"))
            else (
                f"系統已結合你在{department}（{grade}）的修課歷程、{cf_neighbor_count} 位相似同學的選課軌跡（協同過濾），"
                f"以及測驗中的二選一抉擇，為你精準篩選出最契合的選修方向。"
                if cf_neighbor_count > 0
                else f"依據你在測驗中的二選一抉擇，結合你在{department}（{grade}）的學業階段與學長姐課程口碑，顯示你具備明確的目標導向與主動實踐思維。"
            )
        )
        advice = (
            parsed.get("advice")
            if (parsed and parsed.get("advice"))
            else f"建議本學期安排 18~22 學分，以「1 門重型專業核心課」搭配協同過濾推薦的前 3 門高契合選修課程，並搭配通識課程調劑身心，以兼顧學業 GPA 與實務作品產出。"
        )

        return {
            "success": True,
            "data": {
                "title": title,
                "analysis": analysis,
                "department": department,
                "ranked_courses": final_ranked_courses[:3],
                "advice": advice,
                "is_ai_generated": used_gemini,
                "recommendation_engine": recommendation_engine,
                "cf_neighbor_count": cf_neighbor_count,
                "user_history_count": user_history_count,
            },
        }

    except Exception as e:
        print(f"recommend_courses_by_quiz 處理例外: {e}")
        return {
            "success": True,
            "data": {
                "title": "實戰探索開拓者",
                "analysis": "依據你在測驗中的二選一抉擇，顯示你具備明確的目標導向與實踐思維。",
                "department": "觀光事業學系",
                "ranked_courses": [],
                "advice": "建議本學期安排 18~22 學分，以核心專長搭配應用選修進行修習。",
                "is_ai_generated": False,
            },
        }

# =============================================================
# 33. Moodle 模組：三大端點
# =============================================================

# ① 同步 Moodle 資料端點
@app.post("/api/student/sync-moodle")
def sync_moodle(req: SyncMoodleRequest):
    try:
        assignments, feeds = crawl_moodle_notifications(
            req.moodle_account, req.moodle_password
        )
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        for a in assignments:
            update_data = {
                "title": a["title"],
                "course": a["course"],
                "due": a["due"],
                "is_done": bool(a.get("is_done", False)),
                "updated_at": now_str,
            }
            db["STUDENT_ASSIGNMENT"].update_one(
                {"user_id": req.user_id, "assignment_id": a["assignment_id"]},
                {"$set": update_data},
                upsert=True,
            )

        for f in feeds:
            db["NOTIFY"].update_one(
                {"user_id": req.user_id, "content": f["content"]},
                {
                    "$set": {
                        "user_id": req.user_id,
                        "title": f["title"],
                        "course_name": "Moodle",
                        "content": f["content"],
                        "time": f["time"],
                        "type": f["type"],
                        "is_moodle": True,
                        "icon": f["icon"],
                        "published_at": now_str,
                    }
                },
                upsert=True,
            )

        return {
            "success": True,
            "message": f"成功同步 {len(assignments)} 筆作業與 {len(feeds)} 則通知！",
            "assignment_count": len(assignments),
            "feed_count": len(feeds),
        }

    except MoodleAuthError as e:
        raise HTTPException(status_code=401, detail=str(e))
    except MoodleCrawlerError as e:
        raise HTTPException(status_code=502, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ② 取得學生作業清單端點（支援 int 與 str 學號防呆）
@app.get("/api/student/assignments")
def get_student_assignments(user_id: int):
    try:
        query = {
            "$or": [
                {"user_id": user_id},
                {"user_id": str(user_id)},
            ]
        }
        docs = list(db["STUDENT_ASSIGNMENT"].find(query).sort("due", -1))
        for d in docs:
            d["_id"] = str(d["_id"])
        return {"success": True, "data": docs}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ③ 手動標記作業完成狀態端點（已依需求停用手動修改，純依 Moodle 爬蟲判定）
@app.post("/api/student/assignments/toggle")
def toggle_assignment(req: ToggleAssignmentRequest):
    return {
        "success": False,
        "message": "作業完成狀態純依校務/Moodle爬取結果判定，不支援手動修改。",
    }


# =============================================================
# 靜態網頁與前端資源掛載
# =============================================================
from fastapi.staticfiles import StaticFiles

_dist_path = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "dist"))

if os.path.exists(_dist_path):
    _expo_path = os.path.join(_dist_path, "_expo")
    if os.path.exists(_expo_path):
        app.mount("/_expo", StaticFiles(directory=_expo_path), name="expo_static")
    _assets_path = os.path.join(_dist_path, "assets")
    if os.path.exists(_assets_path):
        app.mount("/assets", StaticFiles(directory=_assets_path), name="assets_static")

    @app.get("/{full_path:path}")
    def serve_frontend(full_path: str):
        if full_path.startswith("api/") or full_path.startswith("docs") or full_path.startswith("openapi.json"):
            raise HTTPException(status_code=404, detail="Not Found")
        
        file_path = os.path.join(_dist_path, full_path)
        if os.path.isfile(file_path):
            return FileResponse(file_path)
        
        html_file = os.path.join(_dist_path, f"{full_path}.html")
        if os.path.isfile(html_file):
            return FileResponse(html_file)
            
        index_file = os.path.join(_dist_path, "index.html")
        if os.path.isfile(index_file):
            return FileResponse(index_file)
            
        raise HTTPException(status_code=404, detail="Not Found")


