"""High-precision location search & street/landmark-level reverse geocoding adapter."""
import json
import math
import os
import re
import threading
import time
import urllib.parse
import urllib.request

# Popular Korean gathering hubs (used for quick preset chips & search suggestions)
KOREAN_HOTSPOTS = [
    {"name": "강남역", "address": "서울 강남구 강남대로 396", "lat": 37.497942, "lng": 127.027621},
    {"name": "성수역", "address": "서울 성동구 아차산로 100", "lat": 37.544581, "lng": 127.055961},
    {"name": "홍대입구역", "address": "서울 마포구 양화로 160", "lat": 37.557527, "lng": 126.924467},
    {"name": "합정역", "address": "서울 마포구 양화로 55", "lat": 37.549575, "lng": 126.913991},
    {"name": "연남동", "address": "서울 마포구 연남동", "lat": 37.562139, "lng": 126.925563},
    {"name": "신촌역", "address": "서울 마포구 신촌로 90", "lat": 37.555134, "lng": 126.936893},
    {"name": "건대입구역", "address": "서울 광진구 아차산로 243", "lat": 37.540389, "lng": 127.069236},
    {"name": "잠실역", "address": "서울 송파구 올림픽로 265", "lat": 37.513261, "lng": 127.100133},
    {"name": "여의도역", "address": "서울 영등포구 의사당대로 101", "lat": 37.521624, "lng": 126.924191},
    {"name": "을지로3가역", "address": "서울 중구 을지로 106", "lat": 37.566295, "lng": 126.991910},
    {"name": "명동역", "address": "서울 중구 퇴계로 126", "lat": 37.560989, "lng": 126.986325},
    {"name": "종각역", "address": "서울 종로구 종로 55", "lat": 37.570161, "lng": 126.982923},
    {"name": "광화문역", "address": "서울 종로구 세종대로 172", "lat": 37.571026, "lng": 126.976669},
    {"name": "안국역", "address": "서울 종로구 율곡로 53", "lat": 37.576477, "lng": 126.985443},
    {"name": "신사역", "address": "서울 강남구 도산대로 102", "lat": 37.516334, "lng": 127.020114},
    {"name": "압구정로데오역", "address": "서울 강남구 압구정로 402", "lat": 37.527381, "lng": 127.040534},
    {"name": "이태원역", "address": "서울 용산구 이태원로 177", "lat": 37.534533, "lng": 126.994579},
    {"name": "한남동", "address": "서울 용산구 한남대로", "lat": 37.534974, "lng": 127.002460},
    {"name": "용산역", "address": "서울 용산구 한강대로23길 55", "lat": 37.529849, "lng": 126.964561},
    {"name": "서울역", "address": "서울 용산구 한강대로 405", "lat": 37.554679, "lng": 126.970607},
    {"name": "삼성역", "address": "서울 강남구 테헤란로 538", "lat": 37.508844, "lng": 127.063160},
    {"name": "선릉역", "address": "서울 강남구 테헤란로 340", "lat": 37.504503, "lng": 127.049008},
    {"name": "역삼역", "address": "서울 강남구 테헤란로 156", "lat": 37.500622, "lng": 127.036456},
    {"name": "교대역", "address": "서울 서초구 서초대로 294", "lat": 37.493415, "lng": 127.014080},
    {"name": "사당역", "address": "서울 동작구 남부순환로 2089", "lat": 37.476530, "lng": 126.981685},
    {"name": "혜화역", "address": "서울 종로구 대학로 120", "lat": 37.582336, "lng": 127.001844},
    {"name": "왕십리역", "address": "서울 성동구 왕십리광장로 17", "lat": 37.561533, "lng": 127.037732},
    {"name": "신림역", "address": "서울 관악구 남부순환로 1614", "lat": 37.484201, "lng": 126.929715},
    {"name": "서울대입구역", "address": "서울 관악구 남부순환로 1822", "lat": 37.481247, "lng": 126.952739},
    {"name": "노원역", "address": "서울 노원구 상계로 69", "lat": 37.655128, "lng": 127.061368},
    {"name": "천호역", "address": "서울 강동구 천호대로 997", "lat": 37.538397, "lng": 127.123572},
    {"name": "영등포역", "address": "서울 영등포구 경인로 846", "lat": 37.515504, "lng": 126.907628},
    {"name": "마곡나루역", "address": "서울 강서구 마곡중앙로 135", "lat": 37.567336, "lng": 126.827310},
    # 고양 / 일산 세부 지점
    {"name": "백석역", "address": "경기 고양시 일산동구 중앙로 1042 (백석역)", "lat": 37.643114, "lng": 126.787870},
    {"name": "벨라시타", "address": "경기 고양시 일산동구 강송로 33 (백석동)", "lat": 37.642280, "lng": 126.791520},
    {"name": "일산 백석동", "address": "경기 고양시 일산동구 백석동", "lat": 37.649500, "lng": 126.788500},
    {"name": "마두역", "address": "경기 고양시 일산동구 중앙로 1180", "lat": 37.652210, "lng": 126.777620},
    {"name": "웨스턴돔", "address": "경기 고양시 일산동구 정발산로 24 (장항동)", "lat": 37.658740, "lng": 126.772850},
    {"name": "라페스타", "address": "경기 고양시 일산동구 무궁화로 20-11 (장항동)", "lat": 37.661250, "lng": 126.768950},
    {"name": "정발산역", "address": "경기 고양시 일산동구 중앙로 1270", "lat": 37.659854, "lng": 126.773355},
    {"name": "주엽역", "address": "경기 고양시 일산서구 중앙로 1432", "lat": 37.670172, "lng": 126.761264},
    {"name": "대화역", "address": "경기 고양시 일산서구 중앙로 1564", "lat": 37.676087, "lng": 126.747539},
    {"name": "화정역", "address": "경기 고양시 덕양구 화정로 60", "lat": 37.634592, "lng": 126.832650},
    {"name": "삼송역", "address": "경기 고양시 덕양구 삼송로 193", "lat": 37.653083, "lng": 126.895556},
    # 경기 / 인천 / 광역
    {"name": "판교역", "address": "경기 성남시 분당구 판교역로 160", "lat": 37.394761, "lng": 127.111217},
    {"name": "서현역", "address": "경기 성남시 분당구 황새울로360번길 42", "lat": 37.385126, "lng": 127.123592},
    {"name": "정자역", "address": "경기 성남시 분당구 성남대로 333", "lat": 37.366248, "lng": 127.108211},
    {"name": "수원역", "address": "경기 수원시 팔달구 덕영대로 924", "lat": 37.265974, "lng": 127.000116},
    {"name": "광교중앙역", "address": "경기 수원시 영통구 도청로 45", "lat": 37.288611, "lng": 127.051478},
    {"name": "범계역", "address": "경기 안양시 동안구 동안로 130", "lat": 37.389793, "lng": 126.950806},
    {"name": "부천역", "address": "경기 부천시 부천로 1", "lat": 37.484076, "lng": 126.782745},
    {"name": "의정부역", "address": "경기 의정부시 평화로 525", "lat": 37.738415, "lng": 127.045958},
    {"name": "부평역", "address": "인천 부평구 광장로 16", "lat": 37.489472, "lng": 126.724805},
    {"name": "인천 송도", "address": "인천 연수구 송도동", "lat": 37.392503, "lng": 126.639618},
    {"name": "부산 서면역", "address": "부산 부산진구 중앙대로 730", "lat": 35.157794, "lng": 129.059127},
    {"name": "부산 해운대역", "address": "부산 해운대구 해운대로 626", "lat": 35.163113, "lng": 129.158927},
    {"name": "대구 동성로", "address": "대구 중구 동성로2가", "lat": 35.869032, "lng": 128.594420},
    {"name": "대전 둔산동", "address": "대전 서구 둔산로 100", "lat": 36.351002, "lng": 127.379753},
    {"name": "광주 상무지구", "address": "광주 서구 치평동", "lat": 35.153458, "lng": 126.851427},
]

_REVERSE_CACHE = {}
_CACHE_LOCK = threading.Lock()


def is_valid_coord(lat, lng):
    try:
        la = float(lat)
        ln = float(lng)
        return math.isfinite(la) and math.isfinite(ln) and -90.0 <= la <= 90.0 and -180.0 <= ln <= 180.0
    except (TypeError, ValueError):
        return False


def haversine_meters(lat1, lng1, lat2, lng2):
    r = 6371000.0
    p1, p2 = math.radians(float(lat1)), math.radians(float(lat2))
    dp = math.radians(float(lat2) - float(lat1))
    dl = math.radians(float(lng2) - float(lng1))
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(min(1.0, max(0.0, a))))


def _search_kakao(query, limit=8):
    key = os.environ.get("KAKAO_REST_API_KEY", "").strip()
    if not key:
        return []
    url = (
        "https://dapi.kakao.com/v2/local/search/keyword.json?"
        + urllib.parse.urlencode({"query": query, "size": limit})
    )
    req = urllib.request.Request(url, headers={"Authorization": f"KakaoAK {key}"})
    with urllib.request.urlopen(req, timeout=2.2) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    results = []
    for doc in data.get("documents", []):
        la, ln = float(doc["y"]), float(doc["x"])
        if not is_valid_coord(la, ln):
            continue
        results.append(
            {
                "name": doc.get("place_name") or query,
                "address": doc.get("road_address_name") or doc.get("address_name") or "",
                "lat": la,
                "lng": ln,
                "source": "kakao",
            }
        )
    return results


def _search_nominatim(query, limit=6):
    url = (
        "https://nominatim.openstreetmap.org/search?"
        + urllib.parse.urlencode(
            {
                "q": query,
                "format": "jsonv2",
                "addressdetails": 1,
                "limit": limit,
                "countrycodes": "kr",
                "accept-language": "ko",
            }
        )
    )
    req = urllib.request.Request(url, headers={"User-Agent": "DanaAndFriendsMenuVote/1.0"})
    with urllib.request.urlopen(req, timeout=2.2) as resp:
        items = json.loads(resp.read().decode("utf-8"))
    results = []
    for it in items:
        la, ln = float(it["lat"]), float(it["lon"])
        if not is_valid_coord(la, ln):
            continue
        addr = it.get("address") or {}
        road = (addr.get("road") or "").strip()
        house = (addr.get("house_number") or "").strip()
        dong = (addr.get("suburb") or addr.get("quarter") or addr.get("neighbourhood") or "").strip()
        gu = (addr.get("borough") or addr.get("city_district") or addr.get("city") or "").strip()
        poi_name = (it.get("name") or "").strip()
        road_part = f"{road} {house}".strip()
        pretty_addr = " ".join(p for p in [gu, dong, road_part] if p).strip() or it.get("display_name", "")
        short_name = poi_name or road_part or (it.get("display_name", "").split(",")[0].strip()) or query
        if dong and dong not in short_name:
            short_name = f"{dong} {short_name}".strip()
        results.append(
            {
                "name": short_name,
                "address": pretty_addr,
                "lat": la,
                "lng": ln,
                "source": "osm",
            }
        )
    return results


def search_locations(query, limit=8):
    """Search both presets AND detailed buildings/apartments/streets via Nominatim/Kakao."""
    q = (query or "").strip()[:80]
    if not q:
        return [dict(item, source="preset") for item in KOREAN_HOTSPOTS[:limit]]

    try:
        kakao_res = _search_kakao(q, limit=limit)
        if kakao_res:
            return kakao_res
    except Exception:
        pass

    q_low = q.lower().replace(" ", "")
    q_stem = re.sub(r"역$", "", q_low)
    local_matches = []
    for spot in KOREAN_HOTSPOTS:
        hay = (spot["name"] + spot["address"]).lower().replace(" ", "")
        if q_low in hay or (len(q_stem) >= 2 and q_stem in hay):
            local_matches.append(dict(spot, source="preset"))

    # Also query Nominatim when user searches specific street/apartment/school/building (e.g. '백석초', '백송마을', '강촌로 150')
    osm_matches = []
    if len(local_matches) < 3 or re.search(r"\d|로|길|초|중|고|단지|아파트|마을|우체국|센터|공원|병원", q):
        try:
            osm_matches = _search_nominatim(q, limit=limit)
        except Exception:
            osm_matches = []

    merged = []
    seen = set()
    for item in osm_matches + local_matches:
        key = (round(item["lat"], 4), round(item["lng"], 4), item["name"])
        if key not in seen:
            seen.add(key)
            merged.append(item)
    return merged[:limit]


def reverse_geocode_detail(lat, lng):
    """High-precision street/building/bus-stop level reverse geocoding (10m~20m accuracy!)."""
    if not is_valid_coord(lat, lng):
        return {"name": "내 주변", "road_address": "", "dong": "", "nearest_stop": ""}

    la, ln = float(lat), float(lng)
    # Cache at 4 decimal places (~11m resolution!) so dragging pin by 30m resolves the exact new street/building!
    cache_key = (round(la, 4), round(ln, 4))
    now = time.time()
    with _CACHE_LOCK:
        cached = _REVERSE_CACHE.get(cache_key)
        if cached and now - cached[1] < 1800:
            return cached[0]

    detail = _compute_reverse_detail(la, ln)
    with _CACHE_LOCK:
        if len(_REVERSE_CACHE) > 512:
            _REVERSE_CACHE.clear()
        _REVERSE_CACHE[cache_key] = (detail, now)
    return detail


def reverse_geocode_label(lat, lng):
    return reverse_geocode_detail(lat, lng)["name"]


def _find_nearest_osm_poi_or_stop(lat, lng):
    """Find nearest named bus stop / landmark within ~250m to make street address concrete."""
    pad = 0.0024  # ~250m
    vb = f"{lng - pad:.5f},{lat + pad:.5f},{lng + pad:.5f},{lat - pad:.5f}"
    url = (
        f"https://nominatim.openstreetmap.org/search?q=bus_stop&format=jsonv2"
        f"&viewbox={vb}&bounded=1&limit=5&accept-language=ko"
    )
    req = urllib.request.Request(url, headers={"User-Agent": "DanaAndFriendsMenuVote/1.0"})
    items = json.loads(urllib.request.urlopen(req, timeout=1.6).read().decode("utf-8"))
    best = None
    best_d = 1e9
    for it in items:
        nm = (it.get("name") or "").strip()
        if not nm:
            continue
        d = haversine_meters(lat, lng, float(it["lat"]), float(it["lon"]))
        if d < best_d:
            best_d = d
            best = (nm, int(round(d)))
    return best  # (stop_name, meters) or None


def _compute_reverse_detail(lat, lng):
    # 1. Kakao coord2address (exact road address + building name!) when configured
    key = os.environ.get("KAKAO_REST_API_KEY", "").strip()
    if key:
        try:
            url = (
                "https://dapi.kakao.com/v2/local/geo/coord2address.json?"
                + urllib.parse.urlencode({"x": lng, "y": lat})
            )
            req = urllib.request.Request(url, headers={"Authorization": f"KakaoAK {key}"})
            with urllib.request.urlopen(req, timeout=1.8) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            docs = data.get("documents", [])
            if docs:
                road_obj = docs[0].get("road_address") or {}
                jibun_obj = docs[0].get("address") or {}
                gu = jibun_obj.get("region_2depth_name", "").strip()
                dong = jibun_obj.get("region_3depth_name", "").strip()
                road_name = road_obj.get("road_name", "").strip()
                main_no = road_obj.get("main_building_no", "").strip()
                bldg = road_obj.get("building_name", "").strip()
                road_full = " ".join(p for p in [gu, dong, f"{road_name} {main_no}".strip()] if p)
                label = f"{dong} {bldg}" if (dong and bldg) else (road_full or f"{gu} {dong}".strip())
                if label:
                    return {
                        "name": label.strip(),
                        "road_address": road_full,
                        "dong": f"{gu} {dong}".strip(),
                        "nearest_stop": bldg,
                    }
        except Exception:
            pass

    # 2. Exact Hotspot match ONLY if virtually right on top of it (<= 110m, e.g. user clicked preset chip)
    nearest_spot = None
    best_dist = 1e9
    for spot in KOREAN_HOTSPOTS:
        d = haversine_meters(lat, lng, spot["lat"], spot["lng"])
        if d < best_dist:
            best_dist = d
            nearest_spot = spot
    if nearest_spot and best_dist <= 95 and nearest_spot["name"] != "일산 백석동":
        return {
            "name": nearest_spot["name"],
            "road_address": nearest_spot["address"],
            "dong": nearest_spot["name"],
            "nearest_stop": nearest_spot["name"],
        }

    # 3. High-precision OpenStreetMap Nominatim zoom=18 + nearest named bus stop/landmark!
    if os.environ.get("DISABLE_LIVE_WEB_LOOKUP") != "1":
        try:
            url = (
                "https://nominatim.openstreetmap.org/reverse?"
                + urllib.parse.urlencode(
                    {
                        "format": "jsonv2",
                        "lat": f"{lat:.6f}",
                        "lon": f"{lng:.6f}",
                        "zoom": 18,
                        "addressdetails": 1,
                        "accept-language": "ko",
                    }
                )
            )
            req = urllib.request.Request(url, headers={"User-Agent": "DanaAndFriendsMenuVote/1.0"})
            with urllib.request.urlopen(req, timeout=1.8) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            addr = data.get("address") or {}
            poi = (data.get("name") or "").strip()
            gu = (addr.get("borough") or addr.get("city_district") or addr.get("county") or addr.get("city") or "").strip()
            dong = (addr.get("suburb") or addr.get("quarter") or addr.get("neighbourhood") or addr.get("town") or "").strip()
            road = (addr.get("road") or "").strip()
            house = (addr.get("house_number") or "").strip()
            road_str = f"{road} {house}".strip()

            near_stop = None
            try:
                near_stop = _find_nearest_osm_poi_or_stop(lat, lng)
            except Exception:
                near_stop = None

            base_parts = [p for p in [dong or gu, road_str] if p]
            base_label = " ".join(base_parts).strip()
            if poi and poi not in base_label:
                full_label = f"{base_label} ({poi})".strip() if base_label else poi
            elif near_stop and near_stop[1] <= 240:
                stop_nm = near_stop[0]
                full_label = f"{base_label} ({stop_nm} 부근)".strip() if base_label else f"{dong} {stop_nm} 부근".strip()
            else:
                full_label = base_label or f"{gu} {dong}".strip()

            if full_label and re.search(r"[가-힣]", full_label):
                return {
                    "name": full_label,
                    "road_address": " ".join(p for p in [gu, dong, road_str] if p).strip(),
                    "dong": f"{gu} {dong}".strip(),
                    "nearest_stop": near_stop[0] if near_stop else "",
                }
        except Exception:
            pass

    # 4. Offline fallback
    if nearest_spot and best_dist <= 2000:
        return {
            "name": nearest_spot["name"],
            "road_address": nearest_spot["address"],
            "dong": nearest_spot["name"],
            "nearest_stop": "",
        }
    if nearest_spot and best_dist <= 6000:
        return {
            "name": f"{nearest_spot['name']} 인근",
            "road_address": nearest_spot["address"],
            "dong": nearest_spot["name"],
            "nearest_stop": "",
        }

    return {"name": "내 주변", "road_address": "", "dong": "", "nearest_stop": ""}


def extract_clean_area_keyword(origin_name, origin_lat=None, origin_lng=None):
    """Extract clean administrative/station keyword (e.g. '식사동', '백석1동', '강남역'),
    dropping street tokens like '위시티2로', '백석로108번길', parenthetical hints, and raw coords."""
    cleaned = origin_name or ""
    cleaned = re.sub(r"현재\s*위치|내\s*주변|부근|인근", " ", cleaned)
    cleaned = re.sub(r"\([^)]*\)", " ", cleaned)
    # Remove floating-point coordinates first, but keep road tokens intact so '위시티2로' is dropped as a whole!
    cleaned = re.sub(r"[-+]?\d+\.\d+", " ", cleaned)
    cleaned = re.sub(r"[,/·:]+", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()

    raw_tokens = [tok for tok in cleaned.split(" ") if re.search(r"[가-힣]", tok)]
    # Drop road/street tokens BEFORE stripping digits (prevents '위시티2로' -> '위시티' leak!)
    non_road = [t for t in raw_tokens if not re.search(r"(?:대로|번길|로|길)$", t)]
    # Prefer administrative dong/gu/station tokens
    admin_tokens = [t for t in non_road if re.search(r"(?:동|읍|면|가|구|시|역)$", t)]
    chosen = admin_tokens or non_road or raw_tokens
    if chosen:
        return " ".join(chosen[:2])

    if is_valid_coord(origin_lat, origin_lng):
        det = reverse_geocode_detail(float(origin_lat), float(origin_lng))
        dong_str = det.get("dong") or det.get("name") or ""
        rec_cleaned = re.sub(r"현재\s*위치|내\s*주변|부근|인근|\([^)]*\)|[-+]?\d+\.\d+", " ", dong_str)
        rec_tokens = [
            tok for tok in rec_cleaned.split()
            if re.search(r"[가-힣]", tok) and not re.search(r"(?:대로|번길|로|길)$", tok)
        ]
        if rec_tokens:
            return " ".join(rec_tokens[:2])

    return ""


def extract_broad_region_keyword(origin_name, origin_lat=None, origin_lng=None):
    """Extract broader city/district keyword (e.g. '일산' instead of '백석1동') for local unique spots."""
    if is_valid_coord(origin_lat, origin_lng):
        la, ln = float(origin_lat), float(origin_lng)
        if 37.60 <= la <= 37.72 and 126.70 <= ln <= 126.86:
            return "일산"
        if 37.60 <= la <= 37.72 and 126.86 < ln <= 126.93:
            return "고양"
        if 37.33 <= la <= 37.43 and 127.08 <= ln <= 127.16:
            return "분당"
        if 37.23 <= la <= 37.32 and 126.97 <= ln <= 127.08:
            return "수원"
        if 37.47 <= la <= 37.53 and 127.00 <= ln <= 127.08:
            return "강남"
        if 37.54 <= la <= 37.58 and 126.90 <= ln <= 126.95:
            return "홍대 마포"
        if 37.53 <= la <= 37.56 and 127.04 <= ln <= 127.08:
            return "성수"

    area = extract_clean_area_keyword(origin_name, origin_lat, origin_lng)
    if not area:
        return ""
    tokens = area.split()
    if len(tokens) >= 2:
        first = re.sub(r"(시|군)$", "", tokens[0])
        return first or tokens[0]
    t = tokens[0]
    if re.search(r"백석|마두|정발산|주엽|대화|웨스턴돔|라페스타|벨라시타", t):
        return "일산"
    return re.sub(r"역$", "", t)


def find_mentioned_hotspot(text):
    norm = (text or "").replace(" ", "").lower()
    if not norm:
        return None
    for spot in KOREAN_HOTSPOTS:
        key = spot["name"].replace(" ", "").lower()
        stem = re.sub(r"역$", "", key)
        if key in norm or (len(stem) >= 3 and stem in norm):
            return spot
    return None
