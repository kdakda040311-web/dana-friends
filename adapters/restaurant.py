"""Restaurant metadata adapter with live Naver Place + CatchTable intelligence,
verified visitor waiting stats, early-cutoff detection, and collision-safe classification."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import datetime
import gzip
import hashlib
import json
import math
import os
import re
import threading
import time
import urllib.parse
import urllib.request

from adapters.geocode import (
    extract_broad_region_keyword,
    extract_clean_area_keyword,
    find_mentioned_hotspot,
    haversine_meters,
    is_valid_coord,
)

WEEKDAY_KO = ["월", "화", "수", "목", "금", "토", "일"]
KST = datetime.timezone(datetime.timedelta(hours=9))


def _now_kst():
    """Always return current Korean Standard Time (UTC+9), even on UTC cloud servers."""
    return datetime.datetime.now(KST).replace(tzinfo=None)

_NAVER_LIVE_CACHE = {}
_OSM_CACHE = {}
_NAVER_CIRCUIT_DOWN_UNTIL = 0.0
_OSM_CIRCUIT_DOWN_UNTIL = 0.0
_CACHE_LOCK = threading.Lock()

DESKTOP_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
MOBILE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4 Mobile/15E148 Safari/604.1"
)

# Curated high-demand / notable Korean restaurants (accurate fallback even when offline)
KNOWN_PROFILES = {
    "포폴로피자": {
        "category": "나폴리 화덕피자 · 양식",
        "wait_minutes": 110,
        "early_cutoff_risk": True,
        "catchtable_slug": "pizzeria_popolo",
        "closed_weekdays": [0],  # 매주 월요일 정기휴무
        "open_hour": 11.5,
        "close_hour": 21.5,
        "break_start": 15.5,
        "break_end": 17.0,
    },
    "런던베이글뮤지엄": {
        "category": "베이커리 · 카페",
        "wait_minutes": 95,
        "early_cutoff_risk": True,
        "closed_weekdays": [],
        "open_hour": 8.0,
        "close_hour": 18.0,
    },
    "몽탄": {
        "category": "우대갈비 · 육류",
        "wait_minutes": 90,
        "early_cutoff_risk": True,
        "closed_weekdays": [],
        "open_hour": 12.0,
        "close_hour": 22.0,
    },
    "금돼지식당": {
        "category": "돼지고기구이",
        "wait_minutes": 75,
        "early_cutoff_risk": True,
        "closed_weekdays": [],
        "open_hour": 11.5,
        "close_hour": 23.0,
    },
    "이재모피자": {
        "category": "피자",
        "wait_minutes": 70,
        "early_cutoff_risk": True,
        "closed_weekdays": [6],  # 일요일 휴무
        "open_hour": 10.0,
        "close_hour": 21.5,
    },
    "연돈": {
        "category": "돈카츠 · 일식",
        "wait_minutes": 120,
        "early_cutoff_risk": True,
        "closed_weekdays": [0],
        "open_hour": 12.0,
        "close_hour": 20.0,
        "break_start": 14.0,
        "break_end": 18.0,
    },
    "소문난성수감자탕": {
        "category": "감자탕 · 한식",
        "wait_minutes": 35,
        "closed_weekdays": [],
        "open_hour": 0.0,
        "close_hour": 24.0,
    },
    "명동교자": {"category": "칼국수 · 만두", "wait_minutes": 20, "closed_weekdays": [], "open_hour": 10.5, "close_hour": 21.5},
    "우래옥": {"category": "평양냉면 · 한식", "wait_minutes": 45, "closed_weekdays": [0], "open_hour": 11.5, "close_hour": 21.0},
    "을밀대": {"category": "냉면 · 한식", "wait_minutes": 15, "closed_weekdays": [], "open_hour": 11.0, "close_hour": 22.0},
    "마녀주방": {"category": "양식 · 파스타", "wait_minutes": 10, "closed_weekdays": [], "open_hour": 11.5, "close_hour": 22.0, "break_start": 15.0, "break_end": 17.0},
    "아비꼬": {"category": "일식 카레 · 돈카츠", "wait_minutes": 5, "closed_weekdays": [], "open_hour": 11.0, "close_hour": 21.5},
    "버거킹": {"category": "버거 · 패스트푸드", "wait_minutes": 0, "closed_weekdays": [], "open_hour": 9.0, "close_hour": 23.0},
    "맥도날드": {"category": "버거 · 패스트푸드", "wait_minutes": 0, "closed_weekdays": [], "open_hour": 0.0, "close_hour": 24.0},
    "롯데리아": {"category": "버거 · 패스트푸드", "wait_minutes": 0, "closed_weekdays": [], "open_hour": 9.0, "close_hour": 23.0},
    "맘스터치": {"category": "버거 · 치킨", "wait_minutes": 5, "closed_weekdays": [], "open_hour": 10.5, "close_hour": 22.5},
    "노브랜드버거": {"category": "버거 · 패스트푸드", "wait_minutes": 0, "closed_weekdays": [], "open_hour": 10.0, "close_hour": 22.0},
    "쉐이크쉑": {"category": "수제버거", "wait_minutes": 10, "closed_weekdays": [], "open_hour": 10.5, "close_hour": 22.0},
    "파이브가이즈": {"category": "수제버거", "wait_minutes": 25, "closed_weekdays": [], "open_hour": 10.5, "close_hour": 22.0},
    "교촌치킨": {"category": "치킨", "wait_minutes": 5, "closed_weekdays": [], "open_hour": 12.0, "close_hour": 24.0},
    "땀땀": {"category": "베트남 쌀국수", "wait_minutes": 15, "closed_weekdays": [], "open_hour": 11.0, "close_hour": 21.5},
    "미분당": {"category": "베트남 쌀국수", "wait_minutes": 10, "closed_weekdays": [], "open_hour": 11.0, "close_hour": 21.0, "break_start": 15.0, "break_end": 17.0},
    "홍콩반점": {"category": "중식 · 짬뽕", "wait_minutes": 5, "closed_weekdays": [], "open_hour": 11.0, "close_hour": 21.5},
    "하이디라오": {"category": "중식 · 훠궈", "wait_minutes": 45, "closed_weekdays": [], "open_hour": 10.0, "close_hour": 27.0},
    "역전할머니맥주": {"category": "주점 · 호프", "wait_minutes": 10, "closed_weekdays": [], "open_hour": 17.0, "close_hour": 26.0},
    "한신포차": {"category": "주점 · 포차", "wait_minutes": 10, "closed_weekdays": [], "open_hour": 17.0, "close_hour": 27.0},
    "호호식당": {"category": "일본 가정식", "wait_minutes": 25, "closed_weekdays": [], "open_hour": 11.0, "close_hour": 21.5, "break_start": 15.0, "break_end": 17.0},
    "꿉당": {"category": "돼지고기구이", "wait_minutes": 45, "closed_weekdays": [], "open_hour": 15.0, "close_hour": 22.5},
    "아우어베이커리": {"category": "베이커리 · 카페", "wait_minutes": 10, "closed_weekdays": [], "open_hour": 9.0, "close_hour": 21.0},
    "카츠바이콘반": {"category": "돈카츠 · 일식", "wait_minutes": 25, "closed_weekdays": [6], "open_hour": 11.5, "close_hour": 21.0, "break_start": 15.0, "break_end": 17.5},
}

CATEGORY_RULES = [
    (
        "버거 · 패스트푸드",
        [
            "버거킹", "burgerking", "맥도날드", "mcdonald", "롯데리아", "맘스터치", "노브랜드버거",
            "쉐이크쉑", "파이브가이즈", "프랭크버거", "kfc", "케이에프씨", "다운타우너", "크라이치즈",
            "브루클린더버거", "버거", "와퍼", "빅맥", "싸이버거", "햄버거",
        ],
    ),
    (
        "샌드위치 · 샐러드",
        [
            "서브웨이", "써브웨이", "subway", "샐러디", "포케올데이", "슬로우캘리", "에그드랍",
            "이삭토스트", "퀴즈노스", "피그더가든", "샌드위치", "샐러드", "포케", "토스트",
        ],
    ),
    (
        "치킨",
        [
            "교촌", "bhc", "bbq", "비비큐", "굽네", "푸라닭", "네네치킨", "처갓집", "자담치킨",
            "노랑통닭", "깐부치킨", "60계", "호식이", "페리카나", "지코바", "멕시카나", "바른치킨",
            "치킨", "통닭", "닭강정", "뿌링클", "허니콤보",
        ],
    ),
    (
        "피자",
        [
            "포폴로피자", "포폴로", "도미노", "피자헛", "파파존스", "미스터피자", "피자알볼로",
            "피자스쿨", "반올림피자", "청년피자", "피자마루", "고피자", "이재모피자", "잭슨피자",
            "화덕피자", "피자", "페퍼로니",
        ],
    ),
    (
        "분식 · 떡볶이",
        [
            "엽기떡볶이", "엽떡", "신전떡볶이", "청년다방", "두끼", "배떡", "응급실국물떡볶이",
            "우리할매떡볶이", "죠스떡볶이", "국대떡볶이", "삼첩분식", "스쿨푸드", "김밥천국",
            "김가네", "고봉민", "싸다김밥", "바르다김선생", "떡볶이", "김밥", "라볶이", "분식", "쫄면",
        ],
    ),
    (
        "중식 · 마라",
        [
            "홍콩반점", "하이디라오", "탕화쿵푸", "소림마라", "춘리마라탕", "라화쿵부", "신룽푸",
            "피슈마라", "교동짬뽕", "리춘시장", "딘타이펑", "크리스탈제이드", "몽중헌", "차이나팩토리",
            "마라탕", "마라샹궈", "꿔바로우", "훠궈", "짜장", "짬뽕", "탕수육", "양꼬치", "딤섬",
            "중식", "중화요리", "반점",
        ],
    ),
    (
        "일식 · 돈카츠 · 초밥",
        [
            "아비꼬", "코코이찌방야", "스시로", "쿠우쿠우", "갓덴스시", "은행골", "스시노백쉐프",
            "백소정", "카츠바이콘반", "정돈", "사보텐", "미소야", "호호식당", "토끼정", "아오리라멘",
            "이치란", "산쪼메", "오레노라멘", "하코야", "하루엔소쿠", "온센텐동", "연돈",
            "스시", "초밥", "사시미", "오마카세", "돈까스", "돈카츠", "규카츠", "카레", "라멘",
            "우동", "메밀소바", "마제소바", "텐동", "규동", "사케동", "카이센동", "이자카야", "야키토리", "일식",
        ],
    ),
    (
        "양식 · 파스타 · 스테이크",
        [
            "아웃백", "빕스", "애슐리", "매드포갈릭", "서가앤쿡", "롤링파스타", "라라코스트",
            "마녀주방", "미즈컨테이너", "어글리스토브", "부처스컷", "울프강스테이크", "텍사스데브라질",
            "파스타", "스테이크", "리조또", "필라프", "뇨끼", "브런치", "양식", "이탈리안",
        ],
    ),
    (
        "아시안 · 쌀국수 · 타코",
        [
            "땀땀", "미분당", "에머이", "포메인", "포베이", "소이연남", "콘타이", "생어거스틴",
            "아그라", "온더보더", "갓잇", "타코벨", "바토스", "쌀국수", "분짜", "팟타이",
            "푸팟퐁커리", "똠얌꿍", "타코", "부리또", "화이타", "탄두리",
        ],
    ),
    (
        "샤브샤브 · 전골",
        [
            "채선당", "등촌샤브", "등촌칼국수", "샤브올데이", "로운샤브", "꽃마름", "샤브20",
            "소담촌", "모모파라다이스", "샤브샤브", "스키야키", "밀푀유나베",
        ],
    ),
    (
        "고기 · 구이",
        [
            "금돼지식당", "몽탄", "꿉당", "하남돼지집", "새마을식당", "명륜진사갈비", "교대이층집",
            "육전식당", "숙달돼지", "이차돌", "투뿔등심", "창고43", "세광양대창", "연타발", "청기와타운",
            "유가네", "라무진", "징기스", "윤냉삼", "냉삼", "냉동삼겹", "생삼겹", "오겹살", "솥뚜껑",
            "흑돼지", "뒷고기", "껍데기", "삼겹살", "목살", "갈비", "한우", "소고기", "정육식당",
            "숯불", "화로구이", "곱창", "막창", "대창", "닭갈비", "양갈비", "차돌박이", "우대갈비",
        ],
    ),
    (
        "한식",
        [
            "명동교자", "우래옥", "을밀대", "봉피양", "필동면옥", "소문난성수감자탕", "원할머니보쌈",
            "싸움의고수", "본죽", "봉추찜닭", "두찜", "내가찜한닭", "백채김치찌개", "신선설농탕",
            "한촌설렁탕", "이화수", "순대실록", "하동관", "놀부부대찌개", "킹콩부대찌개", "땅스부대찌개",
            "오뎅식당", "조마루", "이바돔", "가장맛있는족발", "마왕족발", "만족오향족발",
            "국밥", "순대국", "순댓국", "설렁탕", "갈비탕", "감자탕", "해장국", "김치찌개", "된장찌개",
            "부대찌개", "청국장", "냉면", "막국수", "칼국수", "수제비", "만두", "보쌈", "족발",
            "찜닭", "백반", "한정식", "비빔밥", "불고기", "낙지", "쭈꾸미", "아구찜", "해물찜",
            "간장게장", "삼계탕", "전복죽", "죽집", "횟집", "활어회", "육회", "물회", "수산", "한식",
        ],
    ),
    (
        "주점 · 포차",
        [
            "역전할머니", "역전할맥", "한신포차", "범맥주", "인쌩맥주", "크라운호프", "금별맥주",
            "투다리", "코다차야", "삼구포차", "생활맥주", "포차", "주점", "호프", "와인바", "막걸리", "전집",
        ],
    ),
    (
        "카페 · 베이커리 · 디저트",
        [
            "스타벅스", "투썸", "메가커피", "컴포즈", "빽다방", "폴바셋", "이디야", "할리스",
            "아우어베이커리", "런던베이글", "노티드", "성심당", "파리바게뜨", "뚜레쥬르", "설빙",
            "배스킨라빈스", "베스킨라빈스", "요아정", "카페", "커피", "베이커리", "디저트", "빙수", "베이글", "도넛",
        ],
    ),
]

MULTI_BRANCH_FRANCHISES = [
    "버거킹", "맥도날드", "롯데리아", "맘스터치", "노브랜드버거", "프랭크버거", "kfc", "서브웨이", "써브웨이",
    "샐러디", "포케올데이", "이삭토스트", "에그드랍", "교촌", "bhc", "bbq", "비비큐", "굽네", "푸라닭",
    "네네치킨", "처갓집", "자담치킨", "노랑통닭", "60계", "도미노", "피자헛", "파파존스", "피자스쿨",
    "피자알볼로", "반올림피자", "엽기떡볶이", "엽떡", "신전떡볶이", "청년다방", "두끼", "김밥천국", "김가네",
    "고봉민", "싸다김밥", "바르다김선생", "홍콩반점", "하이디라오", "탕화쿵푸", "소림마라", "춘리마라탕",
    "라화쿵부", "교동짬뽕", "아비꼬", "코코이찌방야", "스시로", "쿠우쿠우", "백소정", "사보텐", "미소야",
    "역전할머니", "역전할맥", "한신포차", "투다리", "생활맥주", "스타벅스", "투썸", "메가커피", "컴포즈",
    "빽다방", "폴바셋", "이디야", "할리스", "파리바게뜨", "뚜레쥬르", "설빙", "배스킨라빈스", "베스킨라빈스",
    "아웃백", "빕스", "애슐리", "롤링파스타", "서가앤쿡", "미분당", "포메인", "하남돼지집", "새마을식당",
    "명륜진사갈비", "원할머니보쌈", "싸움의고수", "본죽", "봉추찜닭", "두찜", "백채김치찌개", "땅스부대찌개",
    "킹콩부대찌개", "신선설농탕", "한촌설렁탕", "채선당", "등촌", "샤브올데이", "소담촌",
]

WAIT_TAG_MINUTES = {
    "바로 입장": 0,
    "10분 이내": 8,
    "30분 이내": 20,
    "30분-1시간": 45,
    "30분 이상": 45,
    "1시간 이상": 80,
    "2시간 이상": 135,
}


def _is_multi_branch_franchise(name):
    norm = re.sub(r"\s+", "", (name or "").lower())
    return any(fran in norm for fran in MULTI_BRANCH_FRANCHISES)


def classify_restaurant_category(name, menus=None):
    name_norm = re.sub(r"\s+", "", (name or "").lower())
    menu_text = " ".join((m.get("name", "") if isinstance(m, dict) else str(m)) for m in (menus or []))
    menu_norm = re.sub(r"\s+", "", menu_text.lower())

    for category, keywords in CATEGORY_RULES:
        for kw in keywords:
            if kw in name_norm:
                return category

    if menu_norm:
        for category, keywords in CATEGORY_RULES:
            for kw in keywords:
                if kw in menu_norm:
                    return category

    return "일반 음식점"


def _build_search_query(name, clean_area="", broad_region=""):
    clean_rest_name = re.sub(r"\s*(휴무|마감|영업종료)$", "", (name or "").strip()) or name
    if find_mentioned_hotspot(clean_rest_name):
        return clean_rest_name
    if _is_multi_branch_franchise(clean_rest_name):
        prefix = clean_area or broad_region
    else:
        prefix = broad_region or clean_area
    if prefix and prefix not in clean_rest_name:
        return f"{prefix} {clean_rest_name}".strip()
    return clean_rest_name


def _build_links(
    name,
    clean_area="",
    broad_region="",
    place_id=None,
    catchtable_slug=None,
    kakao_place_url=None,
):
    search_query = _build_search_query(name, clean_area=clean_area, broad_region=broad_region)

    if place_id:
        naver_url = f"https://m.place.naver.com/restaurant/{place_id}/home"
    else:
        naver_url = (
            "https://search.naver.com/search.naver?"
            + urllib.parse.urlencode({"where": "nexearch", "sm": "top_hty", "query": search_query})
        )

    if kakao_place_url:
        kakao_url = kakao_place_url
    else:
        kakao_url = f"https://map.kakao.com/?q={urllib.parse.quote(search_query)}"

    if catchtable_slug:
        catchtable_url = f"https://app.catchtable.co.kr/ct/shop/{catchtable_slug}"
    else:
        clean_rest_only = re.sub(r"\s*(휴무|마감|영업종료)$", "", (name or "").strip()) or name
        catchtable_url = (
            f"https://app.catchtable.co.kr/ct/search/total?keyword={urllib.parse.quote(clean_rest_only)}"
        )
    return naver_url, kakao_url, catchtable_url, search_query


def _http_get_text(url, user_agent=DESKTOP_UA, timeout=3.2):
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": user_agent,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.7",
            "Accept-Encoding": "gzip",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
        enc = (resp.headers.get("Content-Encoding") or "").lower()
        if "gzip" in enc or raw[:2] == b"\x1f\x8b":
            raw = gzip.decompress(raw)
        return raw.decode("utf-8", "ignore")


def _is_peak_cutoff_window(now_dt):
    """Return True during peak/late lunch or dinner windows when famous open-run spots close CatchTable waiting."""
    h = now_dt.hour + now_dt.minute / 60.0
    is_weekend = now_dt.weekday() >= 5
    if is_weekend:
        return h >= 11.5
    return (12.2 <= h < 15.5) or (h >= 17.5)


def _analyze_naver_visitor_waiting(rhtml, has_catchtable, now_dt):
    """Analyze Naver Place verified receipt-reviewer waiting tags & early-cutoff reviews."""
    target_meal = "점심" if now_dt.hour < 16 else "저녁"
    all_tags = []
    meal_tags = []

    for m in re.finditer(r"대기\s*시간\s*<em>([^<]+)</em>", rhtml):
        raw_tag = m.group(1).strip()
        if raw_tag not in WAIT_TAG_MINUTES:
            continue
        all_tags.append(raw_tag)
        s = m.start()
        ctx = rhtml[max(0, s - 160) : s + 120]
        if f"{target_meal}에 방문" in ctx:
            meal_tags.append(raw_tag)

    cutoff_mentions = len(
        re.findall(
            r"웨이팅\s*마감|조기\s*마감|오픈런|원격\s*줄서기\s*마감|대기\s*마감|포장도\s*마감",
            rhtml,
        )
    )

    chosen_tags = meal_tags if len(meal_tags) >= 3 else all_tags
    scope_label = f"{target_meal} 방문자" if len(meal_tags) >= 3 else "네이버 방문자"

    if not chosen_tags:
        if cutoff_mentions >= 3:
            cutoff_now = _is_peak_cutoff_window(now_dt)
            return {
                "wait_minutes": 120 if cutoff_now else 75,
                "wait_label": "웨이팅 마감 주의 (60분+)" if cutoff_now else "평균 60분+ (오픈런 권장)",
                "wait_detail": f"방문 후기 내 '웨이팅 조기마감/오픈런' 언급 {cutoff_mentions}건 · 방문 전 캐치테이블 확인 필수",
                "waiting_cutoff_likely": cutoff_now,
                "early_cutoff_risk": True,
            }
        if has_catchtable:
            return {
                "wait_minutes": 25,
                "wait_label": "캐치테이블 실시간 확인",
                "wait_detail": "캐치테이블 등록 매장 · 실시간 대기팀 확인 권장",
                "waiting_cutoff_likely": False,
                "early_cutoff_risk": False,
            }
        return None

    counts = Counter(chosen_tags)
    total = len(chosen_tags)
    avg_min = int(round(sum(WAIT_TAG_MINUTES[t] for t in chosen_tags) / float(total)))
    long_wait_cnt = sum(
        cnt for tag, cnt in counts.items() if WAIT_TAG_MINUTES.get(tag, 0) >= 45
    )
    no_wait_cnt = counts.get("바로 입장", 0)
    long_ratio = long_wait_cnt / float(total)
    no_wait_ratio = no_wait_cnt / float(total)

    top_parts = [f"{tag} {round(cnt * 100 / total)}%" for tag, cnt in counts.most_common(2)]
    stats_summary = f"{scope_label} 대기 통계({total}건): " + " · ".join(top_parts)

    early_cutoff_risk = (cutoff_mentions >= 2 and long_ratio >= 0.35) or (
        long_ratio >= 0.6 and (cutoff_mentions >= 1 or has_catchtable)
    )
    cutoff_now = early_cutoff_risk and _is_peak_cutoff_window(now_dt)

    if cutoff_now:
        wait_min = max(120, avg_min + 30)
        wait_label = "웨이팅 마감 주의 (60~120분+)"
        wait_detail = f"{stats_summary} · 캐치테이블/현장 웨이팅 조기마감 빈번 ({cutoff_mentions}건 언급)"
    elif early_cutoff_risk:
        wait_min = max(75, avg_min)
        wait_label = f"평균 {wait_min}분+ (조기마감 주의)"
        wait_detail = f"{stats_summary} · 피크타임 웨이팅 조기마감 주의"
    elif no_wait_ratio >= 0.75 and avg_min <= 5:
        wait_min = 0
        wait_label = "바로 입장 가능"
        wait_detail = stats_summary
    elif avg_min <= 12:
        wait_min = max(5, avg_min)
        wait_label = f"약 {wait_min}분 이내"
        wait_detail = stats_summary
    else:
        wait_min = avg_min
        wait_label = f"약 {wait_min}분 대기"
        wait_detail = stats_summary

    return {
        "wait_minutes": wait_min,
        "wait_label": wait_label,
        "wait_detail": wait_detail,
        "waiting_cutoff_likely": cutoff_now,
        "early_cutoff_risk": early_cutoff_risk,
    }


def _parse_naver_live_status(hhtml):
    """Extract official real-time BusinessStatusDescription & weekly holiday from Naver Place SSR."""
    bstat = re.search(
        r'"BusinessStatusDescription"\s*,\s*"status"\s*:\s*"([^"]*)"'
        r'(?:[^}]*?"description"\s*:\s*("[^"]*"|null))?',
        hhtml,
    )
    holidays = []
    for hm in re.finditer(r'"description"\s*:\s*"([^"]*휴무[^"]*)"', hhtml):
        txt = hm.group(1).strip()
        if txt and len(txt) <= 40 and txt not in holidays:
            holidays.append(txt)

    holiday_text = holidays[0] if holidays else "휴무 정보 플레이스 참조"

    if not bstat:
        return None

    status_raw = bstat.group(1).strip()
    desc_token = bstat.group(2)
    desc_raw = json.loads(desc_token).strip() if (desc_token and desc_token != "null") else ""

    hours_text = f"{status_raw} · {desc_raw}" if desc_raw else status_raw

    if "휴무" in status_raw:
        return {
            "is_open": False,
            "status_code": "CLOSED_TODAY",
            "status_label": "오늘 휴무",
            "hours_text": hours_text,
            "holiday_text": holiday_text if holidays else status_raw,
        }
    if "브레이크" in status_raw:
        return {
            "is_open": False,
            "status_code": "BREAK_TIME",
            "status_label": "브레이크타임",
            "hours_text": hours_text,
            "holiday_text": holiday_text,
        }
    if "종료" in status_raw and "곧" not in status_raw:
        return {
            "is_open": False,
            "status_code": "CLOSED_HOURS",
            "status_label": "영업 종료",
            "hours_text": hours_text,
            "holiday_text": holiday_text,
        }
    if status_raw in ("영업전", "영업 전", "오픈 예정") or "시작" in status_raw:
        return {
            "is_open": False,
            "status_code": "BEFORE_OPEN",
            "status_label": "영업 전",
            "hours_text": hours_text,
            "holiday_text": holiday_text,
        }
    if "곧" in status_raw and "종료" in status_raw:
        return {
            "is_open": True,
            "status_code": "CLOSING_SOON",
            "status_label": "곧 영업 종료",
            "hours_text": hours_text,
            "holiday_text": holiday_text,
        }
    if "영업" in status_raw or "24시간" in status_raw:
        return {
            "is_open": True,
            "status_code": "OPEN",
            "status_label": "영업 중",
            "hours_text": hours_text,
            "holiday_text": holiday_text,
        }
    return None


def _try_live_naver_place_intel(name, origin_lat, origin_lng, clean_area, broad_region, now_dt):
    """Fetch real-time operating hours, holiday, CatchTable link, and visitor waiting stats from public Naver Place."""
    global _NAVER_CIRCUIT_DOWN_UNTIL
    if os.environ.get("DISABLE_LIVE_WEB_LOOKUP") == "1":
        return None
    now_ts = time.time()
    if now_ts < _NAVER_CIRCUIT_DOWN_UNTIL:
        return None

    # Honor explicit user test suffix like '금돼지식당 휴무'
    if re.search(r"(휴무|마감|영업종료)$", (name or "").strip()):
        return None

    search_query = _build_search_query(name, clean_area=clean_area, broad_region=broad_region)
    bucket = int(now_ts // 300)
    cache_key = (search_query.lower(), round(origin_lat, 3), round(origin_lng, 3), bucket)
    with _CACHE_LOCK:
        if cache_key in _NAVER_LIVE_CACHE:
            return _NAVER_LIVE_CACHE[cache_key]

    # Progressive query fallback chain so overly narrow area strings never drop real stores!
    clean_name_only = re.sub(r"\s*(휴무|마감|영업종료)$", "", (name or "").strip()) or name
    candidate_queries = [search_query]
    if broad_region and f"{broad_region} {clean_name_only}" not in candidate_queries:
        candidate_queries.append(f"{broad_region} {clean_name_only}")
    if clean_name_only not in candidate_queries:
        candidate_queries.append(clean_name_only)

    pids = []
    ct_slug = None
    for q_try in candidate_queries:
        surl = "https://search.naver.com/search.naver?" + urllib.parse.urlencode(
            {"where": "nexearch", "query": q_try}
        )
        try:
            shtml = _http_get_text(surl, user_agent=DESKTOP_UA, timeout=3.2)
        except Exception:
            _NAVER_CIRCUIT_DOWN_UNTIL = now_ts + 20.0
            return None

        shtml_norm = shtml.replace("\\\\u002F", "/").replace("\\u002F", "/")
        found_pids = list(dict.fromkeys(re.findall(r"entry/place/(\d+)", shtml_norm)))
        if not found_pids:
            found_pids = list(dict.fromkeys(re.findall(r"place\.naver\.com/restaurant/(\d+)", shtml_norm)))
        if found_pids:
            pids = found_pids
            ct_slugs = list(
                dict.fromkeys(re.findall(r"catchtable\.co\.kr/ct/shop/([A-Za-z0-9_.-]+)", shtml_norm))
            )
            ct_slug = ct_slugs[0] if ct_slugs else None
            break

    if not pids:
        with _CACHE_LOCK:
            _NAVER_LIVE_CACHE[cache_key] = None
        return None

    # Check up to 2 candidate branches for multi-branch franchises so if branch #1 is closed at night
    # while nearby branch #2 (e.g. 24h Burger King) is open, we can prefer the open nearby branch!
    candidate_pids = pids[:2] if _is_multi_branch_franchise(name) else pids[:1]

    def _fetch_place_bundle(pid):
        hurl = f"https://m.place.naver.com/restaurant/{pid}/home"
        rurl = f"https://m.place.naver.com/restaurant/{pid}/review/visitor"
        with ThreadPoolExecutor(max_workers=2) as sub_pool:
            f_home = sub_pool.submit(_http_get_text, hurl, MOBILE_UA, 2.8)
            f_rev = sub_pool.submit(_http_get_text, rurl, MOBILE_UA, 2.8)
            hhtml = f_home.result()
            try:
                rhtml = f_rev.result()
            except Exception:
                rhtml = ""
        return pid, hhtml, rhtml

    best_info = None
    for pid in candidate_pids:
        try:
            _, hhtml, rhtml = _fetch_place_bundle(pid)
        except Exception:
            continue

        # Locate exact Place JSON block by id
        id_marker = f'"RestaurantListSummary:{pid}"'
        pos = hhtml.find(id_marker)
        if pos < 0:
            pos = hhtml.find(f'"PlaceDetailBase:{pid}"')
        window = hhtml[pos : pos + 2500] if pos >= 0 else hhtml

        name_m = re.search(r'"name"\s*:\s*"([^"]+)"', window)
        cat_m = re.search(r'"category"\s*:\s*"([^"]+)"', window)
        road_m = re.search(r'"roadAddress"\s*:\s*"([^"]+)"', hhtml)
        addr_m = re.search(r'"address"\s*:\s*"([^"]+)"', hhtml)
        coord_m = re.search(r'"x"\s*:\s*"(12[4-9]\.[0-9]+|13[01]\.[0-9]+)"\s*,\s*"y"\s*:\s*"(3[3-8]\.[0-9]+)"', hhtml)

        if not coord_m:
            continue
        lng = float(coord_m.group(1))
        lat = float(coord_m.group(2))
        if not is_valid_coord(lat, lng):
            continue

        dist_m = int(round(haversine_meters(origin_lat, origin_lng, lat, lng)))
        # Reject wrong city match (> 25km away unless user explicitly searched a distant landmark)
        if dist_m > 25000 and not find_mentioned_hotspot(name):
            continue

        branch_name = name_m.group(1).strip() if name_m else name
        raw_cat = cat_m.group(1).strip().replace(",", " · ") if cat_m else ""
        address = (road_m.group(1) if road_m else (addr_m.group(1) if addr_m else "")).strip()

        live_status = _parse_naver_live_status(hhtml)
        wait_stats = _analyze_naver_visitor_waiting(rhtml, bool(ct_slug), now_dt)

        info = {
            "place_id": pid,
            "catchtable_slug": ct_slug,
            "branch_name": branch_name,
            "lat": lat,
            "lng": lng,
            "distance_meters": dist_m,
            "address": address or f"반경 {dist_m}m 지점",
            "data_source": "naver_place_live",
            "data_source_label": (
                "네이버 플레이스 실시간 영업·방문자 대기 통계 + 캐치테이블 연동"
                if ct_slug
                else "네이버 플레이스 실시간 영업·방문자 대기 통계 기준"
            ),
        }
        if raw_cat:
            info["category"] = raw_cat
        if live_status:
            info.update(live_status)
        if wait_stats:
            info.update(wait_stats)

        if best_info is None:
            best_info = info
        elif info.get("is_open") and not best_info.get("is_open") and dist_m <= 3500:
            # Prefer a nearby open branch over a closed branch of the same franchise!
            best_info = info

        if best_info and best_info.get("is_open"):
            break

    with _CACHE_LOCK:
        if len(_NAVER_LIVE_CACHE) > 256:
            _NAVER_LIVE_CACHE.clear()
        _NAVER_LIVE_CACHE[cache_key] = best_info
    return best_info


def _format_hour(h):
    if h >= 24.0:
        h_mod = h - 24.0
        hh = int(h_mod)
        mm = int(round((h_mod - hh) * 60))
        return "24:00" if (hh == 0 and mm == 0 and h == 24.0) else f"익일 {hh:02d}:{mm:02d}"
    hh = int(h)
    mm = int(round((h - hh) * 60))
    return f"{hh:02d}:{mm:02d}"


def _evaluate_open_status(profile, now_dt, explicit_closed=False):
    open_h = float(profile.get("open_hour", 11.0))
    close_h = float(profile.get("close_hour", 22.0))

    if explicit_closed:
        today_ko = WEEKDAY_KO[now_dt.weekday()]
        return {
            "is_open": False,
            "status_code": "CLOSED_TODAY",
            "status_label": "오늘 휴무",
            "holiday_text": f"매주 {today_ko}요일 정기휴무",
            "hours_text": f"오늘 휴무 · 평상시 {_format_hour(open_h)}~{_format_hour(close_h)}",
        }

    weekday = now_dt.weekday()
    hour_float = now_dt.hour + now_dt.minute / 60.0
    closed_days = profile.get("closed_weekdays") or []
    holiday_text = (
        "매주 " + "/".join(WEEKDAY_KO[d] for d in closed_days) + "요일 정기휴무"
        if closed_days
        else "휴무 정보 매장 확인"
    )
    b_start = profile.get("break_start")
    b_end = profile.get("break_end")

    if open_h == 0.0 and close_h >= 24.0:
        hours_text = "24시간 영업"
    else:
        hours_text = f"{_format_hour(open_h)} ~ {_format_hour(close_h)}"
        if b_start is not None and b_end is not None:
            hours_text += f" (브레이크 {_format_hour(b_start)}~{_format_hour(b_end)})"

    if weekday in closed_days:
        return {
            "is_open": False,
            "status_code": "CLOSED_TODAY",
            "status_label": "오늘 휴무",
            "holiday_text": holiday_text,
            "hours_text": hours_text,
        }

    if b_start is not None and b_end is not None and b_start <= hour_float < b_end:
        return {
            "is_open": False,
            "status_code": "BREAK_TIME",
            "status_label": "브레이크타임",
            "hours_text": hours_text,
            "holiday_text": holiday_text,
        }

    is_within_hours = (open_h <= hour_float < close_h) or (
        close_h > 24.0 and open_h <= (hour_float + 24.0) < close_h
    )
    if not is_within_hours:
        return {
            "is_open": False,
            "status_code": "CLOSED_HOURS",
            "status_label": "영업 종료",
            "holiday_text": holiday_text,
            "hours_text": hours_text,
        }

    return {
        "is_open": True,
        "status_code": "OPEN",
        "status_label": "영업 중",
        "holiday_text": holiday_text,
        "hours_text": hours_text,
    }


def _try_kakao_place(name, origin_lat, origin_lng, max_radius_km):
    key = os.environ.get("KAKAO_REST_API_KEY", "").strip()
    if not key:
        return None
    params = {
        "query": name,
        "x": str(origin_lng),
        "y": str(origin_lat),
        "category_group_code": "FD6",
        "sort": "distance",
        "size": 3,
    }
    if max_radius_km:
        params["radius"] = str(min(20000, max(500, int(float(max_radius_km) * 1000))))
    url = "https://dapi.kakao.com/v2/local/search/keyword.json?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"Authorization": f"KakaoAK {key}"})
    with urllib.request.urlopen(req, timeout=2.2) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    docs = data.get("documents", [])
    if not docs:
        return None
    doc = docs[0]
    lat = float(doc["y"])
    lng = float(doc["x"])
    dist = int(doc["distance"]) if doc.get("distance") else int(haversine_meters(origin_lat, origin_lng, lat, lng))
    return {
        "branch_name": doc.get("place_name") or name,
        "lat": lat,
        "lng": lng,
        "distance_meters": dist,
        "address": doc.get("road_address_name") or doc.get("address_name") or "",
        "category": (doc.get("category_name") or "음식점").split(">")[-1].strip(),
        "kakao_place_url": doc.get("place_url") or "",
        "data_source": "kakao_api",
        "data_source_label": "카카오 로컬 API 기준",
    }


def _deterministic_fallback(name, origin_lat, origin_lng, clean_area, max_radius_km, now_dt, menus=None):
    """Honest offline fallback: NEVER fabricates fake '오늘 휴무' or fake '대기 없음' for unknown spots."""
    digest = hashlib.sha256(f"{name}:{origin_lat:.3f}:{origin_lng:.3f}".encode("utf-8")).digest()
    b0, b1 = digest[0], digest[1]

    clean_no_space = re.sub(r"\s+", "", name)
    profile = None
    for known_name, known_prof in KNOWN_PROFILES.items():
        if known_name in clean_no_space:
            profile = dict(known_prof)
            break

    explicit_closed = bool(re.search(r"(휴무|영업종료|마감)$", (name or "").strip())) or ("휴무" in (name or ""))

    if profile is not None:
        status = _evaluate_open_status(profile, now_dt, explicit_closed=explicit_closed)
        early_risk = bool(profile.get("early_cutoff_risk"))
        cutoff_now = status["is_open"] and early_risk and _is_peak_cutoff_window(now_dt)
        wait_min = profile["wait_minutes"] if status["is_open"] else 0
        if cutoff_now:
            wait_min = max(120, wait_min)
            wait_label = "웨이팅 마감 주의 (60~120분+)"
            wait_detail = "인기 매장으로 캐치테이블·현장 웨이팅이 조기 마감되는 경우가 많습니다."
        elif early_risk and status["is_open"]:
            wait_label = f"평균 {wait_min}분+ (조기마감 주의)"
            wait_detail = "대기 인원이 매우 많은 인기 매장입니다. 캐치테이블 확인을 권장합니다."
        elif not status["is_open"]:
            wait_label = "-"
            wait_detail = status["hours_text"]
        else:
            wait_label = "바로 입장 가능" if wait_min == 0 else f"약 {wait_min}분"
            wait_detail = "매장 평균 대기 시간 기준"
        cat = profile["category"]
        ct_slug = profile.get("catchtable_slug")
    else:
        cat = classify_restaurant_category(name, menus=menus)
        ct_slug = None
        if explicit_closed:
            status = _evaluate_open_status({"open_hour": 11.0, "close_hour": 22.0}, now_dt, explicit_closed=True)
            wait_min = 0
            wait_label = "-"
            wait_detail = "휴무 매장"
            early_risk = False
            cutoff_now = False
        else:
            # Unknown restaurant offline: never invent fake holiday or fake '0분 대기 없음'!
            is_fast = "패스트푸드" in cat or "샌드위치" in cat
            status = {
                "is_open": True,
                "status_code": "OPEN",
                "status_label": "영업 여부 매장 확인",
                "hours_text": "실시간 영업시간은 플레이스 링크 참조",
                "holiday_text": "휴무일 플레이스 참조",
            }
            wait_min = 3 if is_fast else 15
            wait_label = "바로 주문 가능" if is_fast else "대기 정보 플레이스 확인"
            wait_detail = "실시간 대기 데이터가 없어 아래 네이버/캐치테이블 링크 확인을 권장합니다."
            early_risk = False
            cutoff_now = False

    mentioned_spot = find_mentioned_hotspot(name)
    if mentioned_spot:
        jitter_m = 40 + (b0 % 90)
        angle = (b1 / 255.0) * 2.0 * math.pi
        lat = round(mentioned_spot["lat"] + (jitter_m * math.cos(angle)) / 111320.0, 6)
        lng = round(
            mentioned_spot["lng"]
            + (jitter_m * math.sin(angle)) / max(10000.0, 111320.0 * math.cos(math.radians(origin_lat))),
            6,
        )
        dist_m = int(round(haversine_meters(origin_lat, origin_lng, lat, lng)))
        address = f"{mentioned_spot['name']} 인근 ({mentioned_spot['address'].split('(')[0].strip()})"
    else:
        radius_m = float(max_radius_km) * 1000.0 if max_radius_km else 1200.0
        min_d = min(160, radius_m * 0.25)
        max_d = max(min_d + 100, radius_m * 0.88)
        dist_m = int(min_d + (b0 / 255.0) * (max_d - min_d))
        angle = (b1 / 255.0) * 2.0 * math.pi
        lat = round(origin_lat + (dist_m * math.cos(angle)) / 111320.0, 6)
        lng = round(
            origin_lng
            + (dist_m * math.sin(angle)) / max(10000.0, 111320.0 * math.cos(math.radians(origin_lat))),
            6,
        )
        area = clean_area or "출발지"
        address = f"{area} 기준 반경 약 {dist_m}m (추정 위치)"

    return {
        "place_id": None,
        "catchtable_slug": ct_slug,
        "branch_name": name,
        "lat": lat,
        "lng": lng,
        "distance_meters": dist_m,
        "address": address,
        "category": cat,
        "wait_minutes": wait_min,
        "wait_label": wait_label,
        "wait_detail": wait_detail,
        "waiting_cutoff_likely": cutoff_now,
        "early_cutoff_risk": early_risk,
        "is_open": status["is_open"],
        "status_code": status["status_code"],
        "status_label": status["status_label"],
        "hours_text": status["hours_text"],
        "holiday_text": status["holiday_text"],
        "data_source": "fallback",
        "data_source_label": "오프라인 기본 프로필 기준 · 아래 링크에서 실시간 확인 가능",
    }


def lookup_restaurant(
    name,
    origin_lat,
    origin_lng,
    origin_name="",
    max_radius_km=None,
    now_dt=None,
    menus=None,
    clean_area=None,
):
    now = now_dt or _now_kst()
    area = clean_area if clean_area is not None else extract_clean_area_keyword(origin_name, origin_lat, origin_lng)
    broad_region = extract_broad_region_keyword(origin_name, origin_lat, origin_lng)

    meta = _deterministic_fallback(
        name=name,
        origin_lat=origin_lat,
        origin_lng=origin_lng,
        clean_area=area,
        max_radius_km=max_radius_km,
        now_dt=now,
        menus=menus,
    )

    # 1. Primary: Live Naver Place + CatchTable intelligence (only when evaluating real current time)
    naver_live = None
    if now_dt is None:
        try:
            naver_live = _try_live_naver_place_intel(
                name=name,
                origin_lat=origin_lat,
                origin_lng=origin_lng,
                clean_area=area,
                broad_region=broad_region,
                now_dt=now,
            )
        except Exception:
            naver_live = None

    if naver_live:
        prev_cat = meta.get("category")
        prev_early = meta.get("early_cutoff_risk")
        meta.update(naver_live)
        if not meta.get("category") or meta["category"] in ("음식점", "일반 음식점"):
            if prev_cat and prev_cat != "일반 음식점":
                meta["category"] = prev_cat
        # Keep curated early_cutoff safeguard if live page had sparse reviews
        if prev_early and not meta.get("early_cutoff_risk"):
            meta["early_cutoff_risk"] = True
            if meta.get("is_open") and _is_peak_cutoff_window(now):
                meta["waiting_cutoff_likely"] = True
                meta["wait_minutes"] = max(120, meta.get("wait_minutes", 0))
                meta["wait_label"] = "웨이팅 마감 주의 (60~120분+)"
    else:
        # 2. Optional Kakao Local API fallback for coordinates/address
        try:
            kakao_live = _try_kakao_place(name, origin_lat, origin_lng, max_radius_km)
            if kakao_live:
                meta.update(kakao_live)
        except Exception:
            pass

    target_query_name = meta.get("branch_name") or name
    naver_url, kakao_url, catchtable_url, search_query = _build_links(
        name=target_query_name,
        clean_area=area,
        broad_region=broad_region,
        place_id=meta.get("place_id"),
        catchtable_slug=meta.get("catchtable_slug") if meta.get("catchtable_slug") else None,
        kakao_place_url=meta.get("kakao_place_url"),
    )
    meta["naver_url"] = naver_url
    meta["kakao_url"] = kakao_url
    meta["catchtable_url"] = catchtable_url
    meta["search_query"] = search_query
    return meta
