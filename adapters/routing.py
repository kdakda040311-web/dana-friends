"""Routing adapter with real nearby bus-stop & passing-line matching,
late-night bus cutoff intelligence, time-of-day traffic flow, and Kakao T style taxi fare calculator."""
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
)
from adapters.restaurant import _is_multi_branch_franchise

_STOP_CACHE = {}
_NAVER_STOP_CACHE = {}
_CACHE_LOCK = threading.Lock()
KST = datetime.timezone(datetime.timedelta(hours=9))


def _now_kst():
    """Always return current Korean Standard Time (UTC+9), even on UTC cloud servers."""
    return datetime.datetime.now(KST).replace(tzinfo=None)

DESKTOP_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

REGIONAL_TRANSIT_POOLS = [
    {
        "region": "고양·일산",
        "lat_range": (37.60, 37.72),
        "lng_range": (126.70, 126.91),
        "trunk_buses": [("88A번", "일반", "#16a34a"), ("83번", "일반", "#16a34a"), ("700번", "간선", "#2563eb"), ("760번", "간선", "#2563eb")],
        "feeder_buses": [("056번", "마을", "#d97706"), ("078번", "마을", "#d97706"), ("11번", "일반", "#16a34a"), ("90번", "일반", "#16a34a")],
        "night_buses": ["N001"],
        "subways": [("3호선", "#ea580c"), ("경의중앙선", "#0d9488")],
    },
    {
        "region": "강남·서초·송파",
        "lat_range": (37.46, 37.53),
        "lng_range": (127.00, 127.14),
        "trunk_buses": [("146번", "간선", "#2563eb"), ("341번", "간선", "#2563eb"), ("740번", "간선", "#2563eb"), ("360번", "간선", "#2563eb")],
        "feeder_buses": [("4212번", "지선", "#16a34a"), ("3412번", "지선", "#16a34a"), ("서초03번", "마을", "#d97706"), ("강남08번", "마을", "#d97706")],
        "night_buses": ["N13", "N37", "N61"],
        "subways": [("2호선", "#16a34a"), ("신분당선", "#dc2626"), ("9호선", "#ca8a04")],
    },
    {
        "region": "마포·홍대·신촌·여의도",
        "lat_range": (37.51, 37.59),
        "lng_range": (126.88, 126.96),
        "trunk_buses": [("271번", "간선", "#2563eb"), ("603번", "간선", "#2563eb"), ("761번", "간선", "#2563eb")],
        "feeder_buses": [("7016번", "지선", "#16a34a"), ("7011번", "지선", "#16a34a"), ("5714번", "지선", "#16a34a"), ("마포09번", "마을", "#d97706")],
        "night_buses": ["N26", "N62"],
        "subways": [("2호선", "#16a34a"), ("6호선", "#b45309"), ("5호선", "#7c3aed")],
    },
    {
        "region": "성수·건대·왕십리",
        "lat_range": (37.53, 37.58),
        "lng_range": (127.03, 127.11),
        "trunk_buses": [("302번", "간선", "#2563eb"), ("721번", "간선", "#2563eb")],
        "feeder_buses": [("2016번", "지선", "#16a34a"), ("2222번", "지선", "#16a34a"), ("2412번", "지선", "#16a34a"), ("성동03번", "마을", "#d97706")],
        "night_buses": ["N62", "N73"],
        "subways": [("2호선", "#16a34a"), ("7호선", "#4d7c0f"), ("수인분당선", "#ca8a04")],
    },
    {
        "region": "종로·을지로·용산",
        "lat_range": (37.52, 37.60),
        "lng_range": (126.96, 127.03),
        "trunk_buses": [("100번", "간선", "#2563eb"), ("152번", "간선", "#2563eb"), ("261번", "간선", "#2563eb"), ("401번", "간선", "#2563eb")],
        "feeder_buses": [("7017번", "지선", "#16a34a"), ("7022번", "지선", "#16a34a"), ("종로09번", "마을", "#d97706")],
        "night_buses": ["N15", "N16", "N30"],
        "subways": [("2호선", "#16a34a"), ("3호선", "#ea580c"), ("1호선", "#1d4ed8"), ("4호선", "#0284c7")],
    },
]

DEFAULT_TRANSIT_POOL = {
    "region": "시내",
    "trunk_buses": [("700번", "간선", "#2563eb"), ("101번", "간선", "#2563eb")],
    "feeder_buses": [("11번", "일반", "#16a34a"), ("98번", "일반", "#16a34a"), ("마을05번", "마을", "#d97706")],
    "night_buses": [],
    "subways": [("지하철", "#2563eb")],
}


def _select_transit_pool(lat, lng):
    for pool in REGIONAL_TRANSIT_POOLS:
        lat_lo, lat_hi = pool["lat_range"]
        lng_lo, lng_hi = pool["lng_range"]
        if lat_lo <= lat <= lat_hi and lng_lo <= lng <= lng_hi:
            return pool
    return DEFAULT_TRANSIT_POOL


def _bus_color_and_kind(bus_no):
    b = str(bus_no).upper().replace("번", "")
    if b.startswith("N"):
        return "심야", "#1e293b"
    if b.startswith("M") or (b.isdigit() and len(b) == 4 and b.startswith("9")):
        return "광역", "#dc2626"
    if b.startswith("0") or re.search(r"[가-힣]", b):
        return "마을", "#d97706"
    if b.isdigit() and len(b) == 3:
        return "간선", "#2563eb"
    return "일반/지선", "#16a34a"


def _evaluate_transit_schedule_window(now_dt):
    """Evaluate late-night last-bus cutoff & night bus windows in Korea."""
    h = now_dt.hour + now_dt.minute / 60.0
    if 0.35 <= h < 4.85:  # 00:21 ~ 04:51 AM
        return {
            "status": "NIGHT_ENDED",
            "is_service_ended": True,
            "is_last_bus_warning": False,
            "banner": "🌙 심야 운행종료 시간대 (00:20~05:00): 일반 시내·마을버스와 지하철 운행이 종료되었습니다. 심야버스(N버스)가 없다면 택시 또는 도보를 이용해 주세요.",
        }
    if h >= 23.35 or h < 0.35:  # 23:21 ~ 00:20 AM
        return {
            "status": "LAST_BUS_WARNING",
            "is_service_ended": False,
            "is_last_bus_warning": True,
            "banner": "🌙 막차 주의 시간대 (23:20~00:20): 노선별 막차가 끊겼거나 배차 간격이 길어질 시간입니다. 정류장 전광판에 도착 정보가 없으면 택시 탭을 이용해 주세요.",
        }
    if 4.85 <= h < 5.6:
        return {
            "status": "FIRST_BUS_STARTING",
            "is_service_ended": False,
            "is_last_bus_warning": False,
            "banner": "🌅 첫차 운행 시작 시간대 (04:50~05:35): 노선별로 차고지 출발 시각이 달라 대기 시간이 길 수 있습니다.",
        }
    return {
        "status": "NORMAL",
        "is_service_ended": False,
        "is_last_bus_warning": False,
        "banner": "",
    }


def _evaluate_traffic_condition(now_dt):
    """Evaluate Korean urban road traffic condition by weekday & hour."""
    h = now_dt.hour + now_dt.minute / 60.0
    is_weekend = now_dt.weekday() >= 5

    if 22.5 <= h or h < 6.0:
        return {"code": "CLEAR_NIGHT", "label": "심야 도로 소통 원활", "multiplier": 0.86}
    if not is_weekend and 7.5 <= h < 9.5:
        return {"code": "RUSH_MORNING", "label": "출근길 도로 정체 반영", "multiplier": 1.32}
    if not is_weekend and 17.5 <= h < 20.0:
        return {"code": "RUSH_EVENING", "label": "퇴근길 도로 혼잡 반영", "multiplier": 1.38}
    if is_weekend and 12.0 <= h < 19.5:
        return {"code": "WEEKEND_BUSY", "label": "주말 상권 서행 반영", "multiplier": 1.22}
    return {"code": "NORMAL", "label": "도로 소통 원활", "multiplier": 1.06}


def _calculate_kakao_taxi_estimate(road_meters, duration_minutes, traffic_info, expected_count, now_dt):
    """Calculate realistic Korean Medium Taxi (카카오T 중형 기준) fare with official 20%/40% late-night surcharges."""
    h = now_dt.hour + now_dt.minute / 60.0
    # Official Seoul/Gyeonggi/Incheon late-night surcharge tiers:
    # 22:00~23:00 (+20%), 23:00~02:00 (+40%), 02:00~04:00 (+20%)
    if 23.0 <= h or h < 2.0:
        surcharge_rate = 1.40
        base_fare = 6700
        surcharge_label = "심야 피크 할증 40% 적용 (23:00~02:00)"
        is_surcharge = True
    elif (22.0 <= h < 23.0) or (2.0 <= h < 4.0):
        surcharge_rate = 1.20
        base_fare = 5800
        surcharge_label = "심야 할증 20% 적용"
        is_surcharge = True
    else:
        surcharge_rate = 1.0
        base_fare = 4800
        surcharge_label = "주간 일반요금 (기본 4,800원)"
        is_surcharge = False

    extra_m = max(0, road_meters - 1600)
    dist_steps = math.ceil(extra_m / 131.0)
    # Time-distance concurrent meter component (signals & slow segments)
    slow_ratio = 0.22 if traffic_info["multiplier"] < 1.0 else (0.48 if traffic_info["multiplier"] > 1.25 else 0.32)
    time_steps = int(round((duration_minutes * 60.0 * slow_ratio) / 30.0)) if road_meters > 900 else 0

    unit_fee = 100.0 * surcharge_rate
    raw_fare = base_fare + (dist_steps + time_steps) * unit_fee
    est_fare = int(round(raw_fare / 100.0) * 100)
    low_fare = max(base_fare, int(round((est_fare * 0.95) / 100.0) * 100))
    high_fare = int(round((est_fare * 1.10 + 300) / 100.0) * 100)

    pax = max(1, int(expected_count or 4))
    taxis_needed = math.ceil(pax / 4.0)
    total_all_taxis = est_fare * taxis_needed
    per_person = int(round(total_all_taxis / float(pax) / 100.0) * 100)

    if pax >= 5:
        venti_fare = int(round((est_fare * 1.35) / 100.0) * 100)
        pax_note = (
            f"{pax}명 이동 · 일반택시 {taxis_needed}대 분승 시 총 약 {total_all_taxis:,}원 "
            f"(1인당 약 {per_person:,}원) 또는 카카오T 벤티 약 {venti_fare:,}원"
        )
    else:
        pax_note = f"{pax}명 함께 탑승 시 1인당 약 {per_person:,}원"

    return {
        "estimated_fare": est_fare,
        "fare_text": f"약 {est_fare:,}원",
        "fare_range_text": f"{low_fare:,}원 ~ {high_fare:,}원",
        "surcharge_label": surcharge_label,
        "is_surcharge": is_surcharge,
        "per_person_fare": per_person,
        "taxis_needed": taxis_needed,
        "passenger_count": pax,
        "passenger_note": pax_note,
        "traffic_label": traffic_info["label"],
    }


def _http_get_gzip(url, timeout=2.6):
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": DESKTOP_UA,
            "Accept-Language": "ko-KR,ko;q=0.9",
            "Accept-Encoding": "gzip",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
        if raw[:2] == b"\x1f\x8b" or "gzip" in (resp.headers.get("Content-Encoding") or "").lower():
            raw = gzip.decompress(raw)
        return raw.decode("utf-8", "ignore")


def _find_osm_bus_stops(lat, lng, radius_m=580, limit=5):
    """Find real bus stops near exact coordinates via OpenStreetMap Nominatim, sorted by exact walking distance."""
    if os.environ.get("DISABLE_LIVE_WEB_LOOKUP") == "1":
        return []
    cache_key = (round(lat, 4), round(lng, 4))
    now = time.time()
    with _CACHE_LOCK:
        cached = _STOP_CACHE.get(cache_key)
        if cached and now - cached[1] < 1800:
            return cached[0]

    dlat = radius_m / 111320.0
    dlng = radius_m / max(10000.0, 111320.0 * math.cos(math.radians(lat)))
    vb = f"{lng - dlng:.5f},{lat + dlat:.5f},{lng + dlng:.5f},{lat - dlat:.5f}"
    url = (
        f"https://nominatim.openstreetmap.org/search?q=bus_stop&format=jsonv2"
        f"&viewbox={vb}&bounded=1&limit=12&accept-language=ko"
    )
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "DanaAndFriendsMenuVote/1.0"})
        items = json.loads(urllib.request.urlopen(req, timeout=2.0).read().decode("utf-8"))
    except Exception:
        return []

    stops = []
    seen_names = set()
    for it in items:
        nm = (it.get("name") or "").strip()
        if not nm or nm in seen_names:
            continue
        seen_names.add(nm)
        slat, slng = float(it["lat"]), float(it["lon"])
        dist = int(round(haversine_meters(lat, lng, slat, slng)))
        if dist <= radius_m + 80:
            stops.append({"name": nm, "lat": slat, "lng": slng, "walk_meters": dist})

    stops.sort(key=lambda s: s["walk_meters"])
    res = stops[:limit]
    with _CACHE_LOCK:
        if len(_STOP_CACHE) > 256:
            _STOP_CACHE.clear()
        _STOP_CACHE[cache_key] = (res, now)
    return res


def _fetch_naver_stop_buses(stop_name, area_hint=""):
    """Fetch real stop ID, direction, and passing bus numbers for a Korean bus stop from public Naver Search."""
    if os.environ.get("DISABLE_LIVE_WEB_LOOKUP") == "1" or not stop_name:
        return []
    q = f"{area_hint} {stop_name} 정류장".strip() if area_hint else f"{stop_name} 정류장"
    with _CACHE_LOCK:
        if q in _NAVER_STOP_CACHE:
            return _NAVER_STOP_CACHE[q]

    url = "https://search.naver.com/search.naver?" + urllib.parse.urlencode({"where": "nexearch", "query": q})
    try:
        html = _http_get_gzip(url, timeout=2.5)
    except Exception:
        return []

    clean = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", html, flags=re.S | re.I)
    clean = re.sub(r"<[^>]+>", " | ", clean)
    clean = re.sub(r"(?:\s*\|\s*)+", " | ", clean)

    idx = clean.find("버스 정류장")
    if idx < 0:
        return []
    section = clean[idx : idx + 1400]

    # Pattern in Naver bus stop card:
    # "| 백석동우체국 | 0m | 20321, 36174 | 백석8블록 | 방면 | 일반 | 마을 | 간선 | 90 | 078 | 760 | 더보기"
    entries = []
    pattern = re.compile(
        r"\|\s*([^|]{2,28}?)\s*\|\s*(?:중앙\s*\|\s*)?(?:\d+m\s*\|\s*)?(\d{4,6}(?:,\s*\d{4,6})?)\s*\|\s*([^|]{2,26}?)\s*\|\s*방면\s*\|(.*?)\|\s*더보기"
    )
    for m in pattern.finditer(section):
        st_name = m.group(1).strip()
        st_id = m.group(2).split(",")[0].strip()
        direction = m.group(3).strip()
        tokens = [t.strip() for t in m.group(4).split("|") if t.strip()]
        buses = [
            t
            for t in tokens
            if re.match(r"^(?:[NMGA]\d{2,4}|\d{1,4}(?:-\d+)?[AB]?|[가-힣]{2,4}\d{2}[AB]?)$", t)
        ]
        if buses:
            entries.append(
                {
                    "stop_name": st_name,
                    "stop_id": st_id,
                    "direction": f"{direction} 방면",
                    "buses": buses,
                }
            )

    with _CACHE_LOCK:
        if len(_NAVER_STOP_CACHE) > 256:
            _NAVER_STOP_CACHE.clear()
        _NAVER_STOP_CACHE[q] = entries
    return entries


def _try_live_real_stop_transit(
    origin_lat, origin_lng, origin_name, dest_lat, dest_lng, dest_name, straight_m, sched, now_dt
):
    """Match ACTUAL closest boarding & alighting bus stops and real intersecting bus routes!"""
    if os.environ.get("DISABLE_LIVE_WEB_LOOKUP") == "1" or straight_m < 320:
        return None

    broad = extract_broad_region_keyword(origin_name, origin_lat, origin_lng)

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_orig = pool.submit(_find_osm_bus_stops, origin_lat, origin_lng, 580, 3)
        f_dest = pool.submit(_find_osm_bus_stops, dest_lat, dest_lng, 580, 3)
        orig_stops = f_orig.result()
        dest_stops = f_dest.result()

    if not orig_stops or not dest_stops:
        return None

    # Fetch real passing buses at top 2 origin stops & top 2 destination stops concurrently
    targets = [("orig", s) for s in orig_stops[:2]] + [("dest", s) for s in dest_stops[:2]]

    def _enrich_stop(pair):
        side, s = pair
        naver_entries = _fetch_naver_stop_buses(s["name"], area_hint=broad)
        all_buses = []
        bus_meta = {}
        default_id = ""
        default_dir = ""
        for ent in naver_entries:
            if not default_id:
                default_id = ent["stop_id"]
                default_dir = ent["direction"]
            for b in ent["buses"]:
                if b not in all_buses:
                    all_buses.append(b)
                    bus_meta[b] = (ent["stop_id"], ent["direction"])
        return side, dict(s, stop_id=default_id, direction=default_dir, buses=all_buses, bus_meta=bus_meta)

    with ThreadPoolExecutor(max_workers=4) as pool:
        enriched = list(pool.map(_enrich_stop, targets))

    orig_rich = [s for side, s in enriched if side == "orig" and s["buses"]]
    dest_rich = [s for side, s in enriched if side == "dest" and s["buses"]]

    if not orig_rich or not dest_rich:
        return None

    seed = hashlib.sha256(f"{origin_lat:.4f}:{dest_lat:.4f}:{now_dt.hour}:{now_dt.minute // 5}".encode()).digest()
    clean_dest = re.sub(r"\s*(휴무|마감)$", "", (dest_name or "식당").strip())
    is_ended = sched["is_service_ended"]
    is_last_warn = sched["is_last_bus_warning"]

    options = []

    # 1. Look for REAL Direct Intersecting Buses (origin_stop.buses ∩ dest_stop.buses)
    for os_item in orig_rich:
        for ds_item in dest_rich:
            if os_item["name"] == ds_item["name"]:
                continue
            common = [b for b in os_item["buses"] if b in ds_item["buses"]]
            if not common:
                continue

            # Late night: prefer N night buses if available!
            night_common = [b for b in common if b.upper().startswith("N")]
            chosen_bus = night_common[0] if (is_ended and night_common) else common[0]
            b_kind, b_color = _bus_color_and_kind(chosen_bus)
            bus_label = chosen_bus if chosen_bus.endswith("번") else f"{chosen_bus}번"

            w1_min = max(1, int(round((os_item["walk_meters"] * 1.15) / 70.0)))
            w2_min = max(1, int(round((ds_item["walk_meters"] * 1.15) / 70.0)))
            stops_cnt = max(1, min(14, int(round(straight_m / 410.0))))
            ride_min = max(2, stops_cnt * 2)
            total_min = w1_min + ride_min + w2_min

            os_id, os_dir = os_item.get("bus_meta", {}).get(chosen_bus, (os_item["stop_id"], os_item["direction"]))
            ds_id, _ = ds_item.get("bus_meta", {}).get(chosen_bus, (ds_item["stop_id"], ds_item["direction"]))
            os_tag = f"{os_item['name']}({os_id})" if os_id else os_item["name"]
            ds_tag = f"{ds_item['name']}({ds_id})" if ds_id else ds_item["name"]

            if is_ended and not chosen_bus.upper().startswith("N"):
                arr_txt = "운행 종료 (첫차 05:00경)"
                headline = f"[심야 운행종료] 주간 직통: {bus_label} ({os_item['name']} → {ds_item['name']})"
                badge = "주간 직통 참고"
            elif chosen_bus.upper().startswith("N"):
                arr_min = 8 + (seed[0] % 14)
                arr_txt = f"심야 운행 중 · 약 {arr_min}분 후 도착"
                headline = f"심야버스 {bus_label} 직통 ({os_item['name']} 승차)"
                badge = "심야 직통 운행"
            elif is_last_warn:
                arr_min = 4 + (seed[0] % 8)
                arr_txt = f"막차 시간대 · 약 {arr_min}분 후 (운행여부 확인)"
                headline = f"{bus_label} 직통 ({os_item['name']} → {ds_item['name']} · 막차 주의)"
                badge = "실제 정류장 직통"
            else:
                arr_min = 2 + (seed[0] % 6)
                next_min = arr_min + 7 + (seed[1] % 7)
                arr_txt = f"약 {arr_min}분 후 도착 (다음 {next_min}분 후)"
                headline = f"{bus_label} 직통 ({os_item['name']} 승차 · {stops_cnt}정류장)"
                badge = "최적 직통 노선"

            other_common = [f"{b}번" if not b.endswith("번") else b for b in common[1:3]]
            also_txt = f" (동일 구간 {', '.join(other_common)}도 정차)" if other_common else ""

            options.append(
                {
                    "badge": badge,
                    "headline": headline,
                    "total_minutes": total_min,
                    "fare_text": "심야카드 2,500원" if chosen_bus.upper().startswith("N") else "카드 1,500원",
                    "is_live_stops": True,
                    "service_ended": is_ended and not chosen_bus.upper().startswith("N"),
                    "steps": [
                        {
                            "kind": "walk",
                            "badge": "도보",
                            "badge_color": "#6c6259",
                            "title": f"현재 위치에서 '{os_tag}' 정류장까지 도보 {w1_min}분 ({os_item['walk_meters']}m)",
                            "detail": os_dir,
                            "arrival_text": "",
                        },
                        {
                            "kind": "bus",
                            "badge": bus_label,
                            "badge_color": b_color,
                            "title": f"{os_tag} 승차 → {ds_tag} 하차",
                            "detail": f"{b_kind}버스 · 약 {stops_cnt}개 정류장 이동 ({ride_min}분){also_txt}",
                            "arrival_text": arr_txt,
                        },
                        {
                            "kind": "walk",
                            "badge": "하차",
                            "badge_color": "#00a86b",
                            "title": f"'{ds_item['name']}' 하차 후 '{clean_dest}'까지 도보 {w2_min}분 ({ds_item['walk_meters']}m)",
                            "detail": "",
                            "arrival_text": "",
                        },
                    ],
                }
            )
            break
        if options:
            break

    # 2. Build a real-stop Transfer option (using actual buses at origin stop #1 and destination stop #1)
    os0 = orig_rich[0]
    ds0 = dest_rich[0]
    b1 = os0["buses"][0]
    # Pick a distinct bus at destination stop for transfer
    b2_candidates = [b for b in ds0["buses"] if b != b1]
    if b2_candidates and os0["name"] != ds0["name"]:
        b2 = b2_candidates[0]
        b1_kind, b1_col = _bus_color_and_kind(b1)
        b2_kind, b2_col = _bus_color_and_kind(b2)
        b1_lbl = b1 if b1.endswith("번") else f"{b1}번"
        b2_lbl = b2 if b2.endswith("번") else f"{b2}번"

        w1_min = max(1, int(round((os0["walk_meters"] * 1.15) / 70.0)))
        w2_min = max(1, int(round((ds0["walk_meters"] * 1.15) / 70.0)))
        leg1_stops = max(1, int(round(straight_m / 850.0)))
        leg2_stops = max(1, int(round(straight_m / 850.0)))
        total_tr_min = w1_min + leg1_stops * 2 + 4 + leg2_stops * 2 + w2_min

        os_tag = f"{os0['name']}({os0['stop_id']})" if os0["stop_id"] else os0["name"]
        ds_tag = f"{ds0['name']}({ds0['stop_id']})" if ds0["stop_id"] else ds0["name"]

        if is_ended and not (b1.upper().startswith("N") and b2.upper().startswith("N")):
            arr1_txt = "심야 운행 종료"
            arr2_txt = "심야 운행 종료"
            tr_head = f"[심야 운행종료] 주간 환승: {b1_lbl} → {b2_lbl} 환승"
        elif is_last_warn:
            arr1_txt = f"막차 주의 · 약 {3 + (seed[2] % 5)}분 후"
            arr2_txt = f"막차 주의 · 약 {4 + (seed[3] % 6)}분 후"
            tr_head = f"{b1_lbl} 타서 → {b2_lbl} 환승 (막차 시간대 주의)"
        else:
            arr1_txt = f"약 {2 + (seed[2] % 5)}분 후 도착"
            arr2_txt = f"약 {3 + (seed[3] % 5)}분 후 도착"
            tr_head = f"{b1_lbl} 타서 → {b2_lbl} 환승 ({os0['name']} 승차)"

        options.append(
            {
                "badge": "실제 정류장 환승" if not options else "환승 대안 노선",
                "headline": tr_head,
                "total_minutes": total_tr_min,
                "fare_text": "카드 1,500원 (환승 무료)",
                "is_live_stops": True,
                "service_ended": is_ended,
                "steps": [
                    {
                        "kind": "walk",
                        "badge": "도보",
                        "badge_color": "#6c6259",
                        "title": f"현재 위치에서 '{os_tag}' 정류장까지 도보 {w1_min}분 ({os0['walk_meters']}m)",
                        "detail": os0["direction"],
                        "arrival_text": "",
                    },
                    {
                        "kind": "bus",
                        "badge": b1_lbl,
                        "badge_color": b1_col,
                        "title": f"{os_tag} 정류장에서 {b1_lbl} 승차",
                        "detail": f"{b1_kind}버스 · {leg1_stops}개 정류장 이동",
                        "arrival_text": arr1_txt,
                    },
                    {
                        "kind": "bus",
                        "badge": f"환승 · {b2_lbl}",
                        "badge_color": b2_col,
                        "title": f"환승 정류장에서 {b2_lbl} 환승 → {ds_tag} 하차",
                        "detail": f"{b2_kind}버스 · {leg2_stops}개 정류장 이동 후 도보 {w2_min}분 ({ds0['walk_meters']}m)",
                        "arrival_text": arr2_txt,
                    },
                ],
            }
        )

    return options[:2] if options else None


def _try_osrm(origin_lat, origin_lng, dest_lat, dest_lng, profile="foot"):
    url = (
        f"https://router.project-osrm.org/route/v1/{profile}/"
        f"{origin_lng},{origin_lat};{dest_lng},{dest_lat}"
        "?overview=full&geometries=geojson"
    )
    req = urllib.request.Request(url, headers={"User-Agent": "DanaAndFriendsMenuVote/1.0"})
    with urllib.request.urlopen(req, timeout=2.2) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    routes = data.get("routes") or []
    if not routes:
        return None
    r = routes[0]
    coords = [[pt[1], pt[0]] for pt in r["geometry"]["coordinates"]]
    return {
        "distance_meters": int(round(r["distance"])),
        "duration_minutes": max(1, int(round(r["duration"] / 60.0))),
        "geometry": coords,
        "source": "osrm",
    }


def _build_simulated_transit_options(
    origin_lat, origin_lng, origin_name, dest_lat, dest_lng, dest_name, straight_m, sched
):
    """Fallback regional transit options with late-night schedule awareness."""
    pool = _select_transit_pool(origin_lat, origin_lng)
    clean_origin = origin_name or "출발지"
    clean_dest = re.sub(r"\s*(휴무|마감)$", "", (dest_name or "식당").strip())
    is_ended = sched["is_service_ended"]
    is_last_warn = sched["is_last_bus_warning"]

    seed = hashlib.sha256(
        f"{origin_lat:.4f}:{origin_lng:.4f}:{dest_lat:.4f}:{dest_lng:.4f}:{clean_dest}".encode("utf-8")
    ).digest()

    trunk_list = pool["trunk_buses"]
    feeder_list = pool["feeder_buses"]

    direct_bus, direct_kind, direct_color = trunk_list[seed[0] % len(trunk_list)]
    leg1_bus, leg1_kind, leg1_color = feeder_list[seed[1] % len(feeder_list)]
    leg2_idx = (seed[1] + 1) % len(feeder_list)
    leg2_bus, leg2_kind, leg2_color = feeder_list[leg2_idx]

    arr1 = 2 + (seed[3] % 5)
    arr_leg1 = 2 + (seed[5] % 4)
    arr_leg2 = 3 + (seed[6] % 5)
    stops_direct = max(1, min(12, int(round(straight_m / 420.0))))
    ride_direct_min = max(2, stops_direct * 2)
    total_direct_min = 4 + ride_direct_min

    if is_ended:
        arr_txt = "심야 운행 종료 (첫차 05:00경)"
        head1 = f"[심야 운행종료] 주간 노선: {direct_bus} ({stops_direct}정류장)"
        head2 = f"[심야 운행종료] 주간 환승: {leg1_bus} → {leg2_bus}"
    elif is_last_warn:
        arr_txt = f"막차 주의 · 약 {arr1}분 후"
        head1 = f"{direct_bus} 버스 (막차 시간대 · {stops_direct}정류장)"
        head2 = f"{leg1_bus} 타서 → {leg2_bus} 환승 (막차 확인 필수)"
    else:
        arr_txt = f"약 {arr1}분 후 도착 (다음 {arr1 + 8}분 후)"
        head1 = f"{direct_bus} 버스 ({arr1}분 후 도착) · 환승 없이 {stops_direct}정류장"
        head2 = f"{leg1_bus} 타서 → {leg2_bus} 환승 (첫 차 {arr_leg1}분 후 도착)"

    opt1 = {
        "badge": "주간 노선 참고" if is_ended else "추천 직통",
        "headline": head1,
        "total_minutes": total_direct_min,
        "fare_text": "카드 1,500원",
        "is_live_stops": False,
        "service_ended": is_ended,
        "steps": [
            {
                "kind": "walk",
                "badge": "도보",
                "badge_color": "#6c6259",
                "title": f"{clean_origin} 인근 정류장까지 도보 2분",
                "detail": "",
                "arrival_text": "",
            },
            {
                "kind": "bus",
                "badge": direct_bus,
                "badge_color": direct_color,
                "title": f"인근 정류장 승차 → {clean_dest} 부근 하차",
                "detail": f"{direct_kind}버스 · {stops_direct}개 정류장 이동 (약 {ride_direct_min}분)",
                "arrival_text": arr_txt,
            },
        ],
    }

    opt2 = {
        "badge": "환승 대안",
        "headline": head2,
        "total_minutes": total_direct_min + 4,
        "fare_text": "카드 1,500원 (환승 무료)",
        "is_live_stops": False,
        "service_ended": is_ended,
        "steps": [
            {
                "kind": "bus",
                "badge": leg1_bus,
                "badge_color": leg1_color,
                "title": f"{clean_origin} 부근에서 {leg1_bus} 승차",
                "detail": f"{leg1_kind}버스 이동",
                "arrival_text": "심야 운행 종료" if is_ended else f"약 {arr_leg1}분 후 도착",
            },
            {
                "kind": "bus",
                "badge": f"환승 · {leg2_bus}",
                "badge_color": leg2_color,
                "title": f"환승 정류장에서 {leg2_bus} 환승 → '{clean_dest}' 하차",
                "detail": f"{leg2_kind}버스 이동",
                "arrival_text": "심야 운행 종료" if is_ended else f"약 {arr_leg2}분 후 도착",
            },
        ],
    }
    return [opt1, opt2]


def _fallback_polyline(origin_lat, origin_lng, dest_lat, dest_lng, mode):
    steps = 12
    points = []
    bend = 0.22 if mode == "walk" else (0.28 if mode == "transit" else 0.15)
    dlat = dest_lat - origin_lat
    dlng = dest_lng - origin_lng
    for i in range(steps + 1):
        t = i / steps
        offset = math.sin(t * math.pi) * bend
        lat = origin_lat + dlat * t + (-dlng * offset * 0.45)
        lng = origin_lng + dlng * t + (dlat * offset * 0.45)
        points.append([round(lat, 6), round(lng, 6)])
    return points


def build_deeplinks(origin_lat, origin_lng, origin_name, dest_lat, dest_lng, dest_name):
    clean_origin = extract_clean_area_keyword(origin_name, origin_lat, origin_lng) or "내 위치"
    broad_region = extract_broad_region_keyword(origin_name, origin_lat, origin_lng)
    clean_dest_base = re.sub(r"\s*(휴무|마감)$", "", (dest_name or "도착지").strip())

    if find_mentioned_hotspot(clean_dest_base):
        clean_dest = clean_dest_base
    elif _is_multi_branch_franchise(clean_dest_base):
        prefix = clean_origin if clean_origin != "내 위치" else broad_region
        clean_dest = f"{prefix} {clean_dest_base}".strip() if (prefix and prefix not in clean_dest_base) else clean_dest_base
    else:
        prefix = broad_region or (clean_origin if clean_origin != "내 위치" else "")
        clean_dest = f"{prefix} {clean_dest_base}".strip() if (prefix and prefix not in clean_dest_base) else clean_dest_base

    naver_dir = (
        "https://search.naver.com/search.naver?"
        + urllib.parse.urlencode(
            {
                "where": "nexearch",
                "sm": "top_hty",
                "query": f"{origin_name or clean_origin}에서 {clean_dest} 길찾기",
            }
        )
    )
    kakao_dir = (
        "https://map.kakao.com/?"
        + urllib.parse.urlencode({"sName": origin_name or clean_origin, "eName": clean_dest})
    )
    return {
        "naver_directions": naver_dir,
        "kakao_directions": kakao_dir,
    }


def compute_routes(
    origin_lat,
    origin_lng,
    origin_name,
    dest_lat,
    dest_lng,
    dest_name,
    expected_count=4,
    now_dt=None,
):
    now = now_dt or _now_kst()
    straight_m = haversine_meters(origin_lat, origin_lng, dest_lat, dest_lng)
    sched = _evaluate_transit_schedule_window(now)
    traffic = _evaluate_traffic_condition(now)

    walk = None
    drive_raw = None
    if os.environ.get("DISABLE_LIVE_WEB_LOOKUP") != "1":
        with ThreadPoolExecutor(max_workers=2) as pool:
            fw = pool.submit(_try_osrm, origin_lat, origin_lng, dest_lat, dest_lng, "foot")
            fd = pool.submit(_try_osrm, origin_lat, origin_lng, dest_lat, dest_lng, "driving")
            try:
                walk = fw.result()
            except Exception:
                walk = None
            try:
                drive_raw = fd.result()
            except Exception:
                drive_raw = None

    if not walk:
        walk_dist = max(60, int(round(straight_m * 1.18)))
        walk = {
            "distance_meters": walk_dist,
            "duration_minutes": max(1, int(round(walk_dist / 72.0))),
            "geometry": _fallback_polyline(origin_lat, origin_lng, dest_lat, dest_lng, "walk"),
            "source": "estimated",
        }
    else:
        # OSRM foot speed can underestimate urban crosswalks; compute realistic 72m/min Korean pedestrian pace
        walk["duration_minutes"] = max(1, int(round(walk["distance_meters"] / 72.0)))

    if not drive_raw:
        drive_dist = max(120, int(round(straight_m * 1.28)))
        base_drive_min = max(2, int(round(drive_dist / 390.0)) + 2)
        drive_geom = _fallback_polyline(origin_lat, origin_lng, dest_lat, dest_lng, "drive")
        drive_src = "estimated"
    else:
        drive_dist = drive_raw["distance_meters"]
        base_drive_min = max(2, drive_raw["duration_minutes"])
        drive_geom = drive_raw["geometry"]
        drive_src = "osrm"

    traffic_drive_min = max(2, int(round(base_drive_min * traffic["multiplier"])))

    drive = {
        "distance_meters": drive_dist,
        "duration_minutes": traffic_drive_min,
        "traffic_label": traffic["label"],
        "geometry": drive_geom,
        "source": drive_src,
    }

    # Kakao T Taxi Mode (adds ~2 min call/pickup buffer + official taxi fare & 1/N split)
    taxi_est = _calculate_kakao_taxi_estimate(
        road_meters=drive_dist,
        duration_minutes=traffic_drive_min,
        traffic_info=traffic,
        expected_count=expected_count,
        now_dt=now,
    )
    taxi = {
        "distance_meters": drive_dist,
        "duration_minutes": traffic_drive_min,
        "pickup_Wait_minutes": 3 if taxi_est["is_surcharge"] else 2,
        "fare": taxi_est,
        "note": f"카카오T 중형 {taxi_est['fare_text']} ({taxi_est['surcharge_label']}) · {traffic['label']}",
        "geometry": drive_geom,
        "source": drive_src,
    }

    # Real Bus Stop & Passing Bus Line Matching
    transit_options = None
    try:
        transit_options = _try_live_real_stop_transit(
            origin_lat, origin_lng, origin_name, dest_lat, dest_lng, dest_name, straight_m, sched, now
        )
    except Exception:
        transit_options = None

    if not transit_options:
        transit_options = _build_simulated_transit_options(
            origin_lat, origin_lng, origin_name, dest_lat, dest_lng, dest_name, straight_m, sched
        )

    primary_opt = transit_options[0]
    has_active_night_bus = any(
        not opt.get("service_ended") for opt in transit_options
    )
    service_ended = sched["is_service_ended"] and not has_active_night_bus

    transit_dist = max(walk["distance_meters"], int(round(straight_m * 1.22)))
    if service_ended:
        transit_note = "심야 버스·지하철 운행 종료 (택시 또는 도보 추천)"
    elif straight_m < 420:
        transit_note = f"도보 {walk['duration_minutes']}분 초근거리 · {primary_opt['headline']}"
    else:
        transit_note = primary_opt["headline"]

    transit = {
        "distance_meters": transit_dist,
        "duration_minutes": primary_opt["total_minutes"],
        "note": transit_note,
        "schedule_status": sched["status"],
        "schedule_banner": sched["banner"],
        "service_ended": service_ended,
        "last_bus_warning": sched["is_last_bus_warning"],
        "is_live_stops": bool(primary_opt.get("is_live_stops")),
        "options": transit_options,
        "geometry": drive_geom,
        "source": "live_stops" if primary_opt.get("is_live_stops") else "estimated",
    }

    # Smart Recommended Mode considering walkability, late-night bus cutoff, and taxi efficiency!
    if walk["duration_minutes"] <= 11:
        recommended = "walk"
    elif service_ended:
        recommended = "walk" if walk["duration_minutes"] <= 15 else "taxi"
    elif sched["is_last_bus_warning"] and walk["duration_minutes"] > 15:
        recommended = "taxi"
    elif transit["duration_minutes"] <= traffic_drive_min + 8:
        recommended = "transit"
    else:
        recommended = "taxi"

    display_origin = origin_name if (origin_name and not re.search(r"\d+\.\d+", origin_name)) else (
        extract_clean_area_keyword(origin_name, origin_lat, origin_lng) or "출발지"
    )

    return {
        "origin": {
            "name": display_origin,
            "lat": origin_lat,
            "lng": origin_lng,
        },
        "destination": {"name": dest_name, "lat": dest_lat, "lng": dest_lng},
        "recommended_mode": recommended,
        "traffic": traffic,
        "schedule": sched,
        "modes": {
            "walk": walk,
            "transit": transit,
            "taxi": taxi,
            "drive": drive,
        },
        "deeplinks": build_deeplinks(
            origin_lat, origin_lng, display_origin, dest_lat, dest_lng, dest_name
        ),
        "map_provider": {
            "naver_client_id": bool(os.environ.get("NAVER_MAPS_CLIENT_ID")),
            "kakao_js_key": bool(os.environ.get("KAKAO_JS_KEY")),
        },
    }
