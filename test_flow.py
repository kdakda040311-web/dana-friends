#!/usr/bin/env python3
"""Comprehensive edge-case, concurrency, classification, transit, and E2E simulation suite."""
from concurrent.futures import ThreadPoolExecutor
import datetime
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import re
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request

BASE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR))

from adapters.geocode import extract_clean_area_keyword, is_valid_coord, reverse_geocode_label  # noqa: E402
from adapters.restaurant import _evaluate_open_status, classify_restaurant_category, KNOWN_PROFILES, lookup_restaurant  # noqa: E402
from adapters.routing import compute_routes  # noqa: E402
import db  # noqa: E402
import engine  # noqa: E402
from server import AppHandler, AppHTTPServer  # noqa: E402


def req_json(url, method="GET", payload=None, raw_body=None, extra_headers=None):
    if raw_body is not None:
        data = raw_body
    elif payload is not None:
        data = json.dumps(payload).encode("utf-8")
    else:
        data = None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    if extra_headers:
        headers.update(extra_headers)
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=6) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode("utf-8"))


def test_category_classification_and_collisions():
    assert "버거" in classify_restaurant_category("버거킹"), "버거킹 must be 버거 · 패스트푸드"
    assert "버거" in classify_restaurant_category("맥도날드 백석점")
    assert "버거" in classify_restaurant_category("맘스터치")
    assert "일식" in classify_restaurant_category("아비꼬")
    assert "치킨" in classify_restaurant_category("교촌치킨")
    assert "피자" in classify_restaurant_category("도미노피자")
    assert "분식" in classify_restaurant_category("동대문엽기떡볶이")
    assert "중식" in classify_restaurant_category("하이디라오")
    assert "카페" in classify_restaurant_category("스타벅스")

    # Collision / false-positive tests
    assert classify_restaurant_category("새로운식당") == "일반 음식점", "'로운' substring must not misclassify"
    assert classify_restaurant_category("남산회관") == "일반 음식점", "'회' substring must not misclassify"
    assert classify_restaurant_category("대죽리식당") == "일반 음식점", "'죽' substring must not misclassify"
    assert classify_restaurant_category("한강가든") == "일반 음식점", "'강가' substring must not misclassify"

    # Menu-based inference when restaurant name is generic
    assert "고기" in classify_restaurant_category("단아네맛집", menus=[{"name": "숙성 삼겹살"}])
    assert "양식" in classify_restaurant_category("단아키친", menus=[{"name": "알리오올리오 파스타"}])

    # Overnight operating hours check (역전할머니맥주: 17:00 ~ 익일 02:00)
    pub_prof = KNOWN_PROFILES["역전할머니맥주"]
    st_1am = _evaluate_open_status(pub_prof, datetime.datetime(2026, 12, 19, 1, 0))
    st_1pm = _evaluate_open_status(pub_prof, datetime.datetime(2026, 12, 18, 13, 0))
    assert st_1am["is_open"] is True, "17:00~26:00 pub must be open at 01:00 AM"
    assert st_1pm["is_open"] is False, "17:00~26:00 pub must be closed at 01:00 PM"
    print("✓ Category classification, collision safety, and overnight hours tests passed")


def test_gps_coordinate_sanitization_and_naver_links():
    # Exact reproduction of user's screenshot scenario: GPS at (37.6508, 126.7874) in Ilsan Baekseok
    area = extract_clean_area_keyword("현재 위치 (37.6508, 126.7874)", 37.6508, 126.7874)
    assert area, "Should recover Korean area name from Ilsan coordinates"
    assert not re.search(r"\d+\.\d+", area), f"Area keyword must not contain decimal coordinates, got: {area}"

    abiko = lookup_restaurant(
        name="아비꼬",
        origin_lat=37.6508,
        origin_lng=126.7874,
        origin_name="현재 위치 (37.6508, 126.7874)",
        max_radius_km=2.0,
    )
    decoded_naver = urllib.parse.unquote(abiko["naver_url"])
    assert "37.6508" not in decoded_naver, f"Raw lat leaked into Naver URL: {decoded_naver}"
    assert "map.naver.com/p/search" not in abiko["naver_url"], "Should avoid rate-limited map.naver.com/p/search"
    assert (
        "m.place.naver.com/restaurant/" in abiko["naver_url"]
        or "search.naver.com/search.naver" in abiko["naver_url"]
    )

    bk = lookup_restaurant(
        name="버거킹",
        origin_lat=37.6508,
        origin_lng=126.7874,
        origin_name="현재 위치 (37.6508, 126.7874)",
        max_radius_km=2.0,
    )
    assert "버거" in bk["category"], f"Burger King got wrong category: {bk['category']}"
    assert "37.6508" not in bk["address"], f"Raw coordinates leaked into address: {bk['address']}"
    print(f"✓ GPS sanitization & direct restaurant link test passed (resolved area='{area}', BurgerKing='{bk['category']}')")


def test_transit_bus_arrival_and_transfer_routes():
    day_dt = datetime.datetime(2026, 12, 18, 14, 0)
    night_dt = datetime.datetime(2026, 12, 19, 1, 15)  # 01:15 AM (late-night bus ended + 40% taxi surcharge)

    # Daytime route
    r_ilsan = compute_routes(
        37.6508, 126.7874, "백석1동 강촌로", 37.65857, 126.77310, "포폴로피자", expected_count=4, now_dt=day_dt
    )
    opts = r_ilsan["modes"]["transit"]["options"]
    assert len(opts) >= 2, "Should return direct + transfer options"
    assert r_ilsan["modes"]["transit"]["service_ended"] is False
    day_taxi = r_ilsan["modes"]["taxi"]["fare"]
    assert day_taxi["is_surcharge"] is False and day_taxi["estimated_fare"] >= 4800

    # Late-night route (01:15 AM): buses ended -> recommends taxi + applies 40% late-night surcharge!
    r_night = compute_routes(
        37.6508, 126.7874, "백석1동 강촌로", 37.65857, 126.77310, "역전할머니맥주", expected_count=5, now_dt=night_dt
    )
    assert r_night["recommended_mode"] == "taxi", f"Expected taxi at 01:15 AM, got {r_night['recommended_mode']}"
    night_taxi = r_night["modes"]["taxi"]["fare"]
    assert night_taxi["is_surcharge"] is True and night_taxi["estimated_fare"] >= 6700
    assert night_taxi["estimated_fare"] > day_taxi["estimated_fare"], "Night surcharge fare must exceed daytime fare"
    assert night_taxi["taxis_needed"] == 2 and "벤티" in night_taxi["passenger_note"]
    print(
        f"✓ Transit, night bus cutoff, and Kakao T taxi fare test passed "
        f"(day={day_taxi['fare_text']}, night_40%={night_taxi['fare_text']})"
    )


def test_tie_breaker_edge_cases():
    lunch_dt = datetime.datetime(2026, 12, 18, 13, 0)
    dinner_peak_dt = datetime.datetime(2026, 12, 18, 18, 35)
    monday_dt = datetime.datetime(2026, 12, 21, 13, 0)  # Monday (포폴로피자 정기휴무)

    # Edge case 0: 포폴로피자 must NEVER show '대기 없음' (0m), must flag early cutoff at dinner, and be closed on Monday!
    popolo_dinner = lookup_restaurant("포폴로피자", 37.6508, 126.7874, "일산 백석동", max_radius_km=3.0, now_dt=dinner_peak_dt)
    assert popolo_dinner["wait_minutes"] >= 90, f"Popolo Pizza must have high wait, got {popolo_dinner}"
    assert popolo_dinner["waiting_cutoff_likely"] is True, "Popolo Pizza at 18:35 Friday must flag waiting_cutoff_likely"
    assert "pizzeria_popolo" in popolo_dinner["catchtable_url"], "Should link directly to CatchTable shop"

    popolo_mon = lookup_restaurant("포폴로피자", 37.6508, 126.7874, "일산 백석동", max_radius_km=3.0, now_dt=monday_dt)
    assert popolo_mon["is_open"] is False and popolo_mon["status_label"] == "오늘 휴무"

    # Edge case 1: Closed restaurant MUST BE EXCLUDED even if it has MORE votes than an open restaurant!
    subs_closed_majority = [
        [{"restaurant": "교촌치킨 휴무", "menu": "허니콤보"}],
        [{"restaurant": "교촌치킨 휴무", "menu": "허니콤보"}],
        [{"restaurant": "교촌치킨 휴무", "menu": "레드콤보"}],
        [{"restaurant": "윤냉삼", "menu": "냉삼"}],
    ]
    res_excl = engine.tally_and_decide(subs_closed_majority, 37.6508, 126.7874, "일산 백석동", max_radius_km=2.5, now_dt=dinner_peak_dt)
    assert res_excl["all_closed"] is False
    assert res_excl["winner"]["name"] == "윤냉삼", f"Closed restaurant won! {res_excl['winner']}"
    assert res_excl["winner"]["is_open"] is True
    assert len(res_excl["excluded_candidates"]) == 1
    assert res_excl["excluded_candidates"][0]["is_open"] is False

    # Edge case 1b: Tie between early-cutoff restaurant ('포폴로피자') and normal open spot ('윤냉삼') -> '윤냉삼' wins!
    res_cutoff_tie = engine.tally_and_decide(
        [[{"restaurant": "포폴로피자", "menu": "마르게리따"}], [{"restaurant": "윤냉삼", "menu": "냉삼"}]],
        37.6508,
        126.7874,
        "일산 백석동",
        max_radius_km=3.0,
        now_dt=dinner_peak_dt,
    )
    assert res_cutoff_tie["winner"]["name"] == "윤냉삼", "Spot without waiting cutoff risk should win tie"

    # Edge case 2: 3-way tie with closed restaurant + spacing alias
    subs = [
        [{"restaurant": "홍콩반점", "menu": "짬뽕"}],
        [{"restaurant": "홍콩 반점", "menu": "탕수육"}],
        [{"restaurant": "몽탄", "menu": "우대갈비"}],
        [{"restaurant": "몽탄", "menu": "냉면"}],
        [{"restaurant": "금돼지식당 휴무", "menu": "본삼겹"}],
        [{"restaurant": "금돼지식당 휴무", "menu": "김치찌개"}],
    ]
    res = engine.tally_and_decide(subs, 37.497942, 127.027621, "강남역", max_radius_km=2.0, now_dt=lunch_dt)
    assert res["is_tie"] is True
    assert res["winner"]["name"] in ("홍콩반점", "홍콩 반점")
    assert res["candidates"][-1]["is_open"] is False

    # Edge case 3: All tied candidates exceed tiny radius (0.2km) -> still picks open winner cleanly
    res_far = engine.tally_and_decide(
        [[{"restaurant": "홍콩반점", "menu": "짬뽕"}], [{"restaurant": "몽탄", "menu": "갈비"}]],
        37.497942,
        127.027621,
        "강남역",
        max_radius_km=0.2,
        now_dt=lunch_dt,
    )
    assert res_far["is_tie"] is True
    assert res_far["winner"] is not None

    # Edge case 4: ALL candidates closed (3:30 AM) -> winner MUST be None and all_closed MUST be True!
    dawn_dt = datetime.datetime(2026, 12, 18, 3, 30)
    res_dawn = engine.tally_and_decide(
        [[{"restaurant": "아비꼬", "menu": "카레"}], [{"restaurant": "홍콩반점", "menu": "짬뽕"}]],
        37.497942,
        127.027621,
        "강남역",
        max_radius_km=2.0,
        now_dt=dawn_dt,
    )
    assert res_dawn["all_closed"] is True, "When all candidates are closed, all_closed must be True"
    assert res_dawn["winner"] is None, "Closed restaurant must NEVER be returned as winner!"
    print("✓ Tie-breaker edge cases (Popolo cutoff, strict holiday exclusion, all-closed guard) passed")


def test_http_validation_3choices_and_concurrency():
    # Disable live external web fetches during high-concurrency unit test so it runs in <1s deterministically
    import os
    os.environ["DISABLE_LIVE_WEB_LOOKUP"] = "1"
    db.init_db()
    server = AppHTTPServer(("127.0.0.1", 0), AppHandler)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{port}"

    try:
        # 1. Reset clears everything
        code, st = req_json(f"{base}/api/reset", "POST")
        assert code == 200 and st["status"] == "setup" and st["max_choices"] == 3

        # 2. Validation edge cases
        code, _ = req_json(f"{base}/api/start", "POST", {"expected_count": 1, "origin_name": "강남역", "origin_lat": 37.5, "origin_lng": 127.0, "max_radius_km": 2})
        assert code == 400, "Headcount < 2 must return 400"

        code, _ = req_json(f"{base}/api/start", "POST", {"expected_count": 4, "origin_name": "강남역", "origin_lat": 999, "origin_lng": 127.0, "max_radius_km": 2})
        assert code == 400, "Invalid lat 999 must return 400"

        code, _ = req_json(f"{base}/api/locations/reverse?lat=abc&lng=127")
        assert code == 400, "Non-numeric GPS must return 400"

        code, _ = req_json(f"{base}/api/start", "POST", raw_body=b"{invalid json")
        assert code == 400, "Malformed JSON must return 400"

        # 3. Valid start with expected_count=10 (for 2 initial + 8 concurrent voters, then 11th rejected!)
        code, started = req_json(
            f"{base}/api/start",
            "POST",
            {
                "expected_count": 10,
                "origin_name": "현재 위치 (37.6508, 126.7874)",
                "origin_lat": 37.6508,
                "origin_lng": 126.7874,
                "max_radius_km": 2.0,
            },
        )
        assert code == 200
        assert started["max_choices"] == 3
        assert "37.6508" not in started["origin_name"], f"Expected clean origin_name, got {started['origin_name']}"

        # 4. Closing with 0 votes must fail cleanly with 400
        code, _ = req_json(f"{base}/api/close", "POST", {})
        assert code == 400

        # 5. Orphan menu without restaurant name in slot 2 -> 400 error
        code, err = req_json(
            f"{base}/api/vote",
            "POST",
            {
                "voter_id": "v_orphan",
                "choices": [
                    {"restaurant": "아비꼬", "menu": "카레"},
                    {"restaurant": "", "menu": "와퍼"},
                ],
            },
        )
        assert code == 400 and "식당 이름" in err["error"]

        # 6. 3 distinct restaurants per person + self-duplicate deduplication test
        code, v_three = req_json(
            f"{base}/api/vote",
            "POST",
            {
                "voter_id": "voter_1",
                "choices": [
                    {"restaurant": "아비꼬", "menu": "허브치킨카레"},
                    {"restaurant": "버거킹", "menu": "콰트로치즈와퍼"},
                    {"restaurant": "홍콩반점", "menu": "짬뽕"},
                ],
            },
        )
        assert code == 200 and len(v_three["my_submission"]["choices"]) == 3

        # Duplicate restaurant in same ballot merges menus instead of double-counting
        code, v_dedup = req_json(
            f"{base}/api/vote",
            "POST",
            {
                "voter_id": "voter_2",
                "choices": [
                    {"restaurant": "버거킹", "menu": "와퍼"},
                    {"restaurant": "버거 킹", "menu": "감자튀김"},
                    {"restaurant": "아비꼬", "menu": "돈까스카레"},
                ],
            },
        )
        assert code == 200 and len(v_dedup["my_submission"]["choices"]) == 2
        assert "감자튀김" in v_dedup["my_submission"]["choices"][0]["menu"]

        # 6b. Cookie-based anti-refresh-stuffing test: same Cookie with different client voter_id MUST NOT add a 2nd vote!
        code, c1 = req_json(
            f"{base}/api/vote",
            "POST",
            {"voter_id": "client_a", "choices": [{"restaurant": "버거킹", "menu": "와퍼"}]},
            extra_headers={"Cookie": "dana_voter_id=voter_1"},
        )
        assert code == 200 and c1["submission_count"] == 2 and c1["updated"] is True, f"Cookie dedup failed: {c1}"

        # 7. Concurrent multi-thread voting (8 voters submitting 3 restaurants simultaneously -> reaches cap 10/10)
        def _cast(i):
            return req_json(
                f"{base}/api/vote",
                "POST",
                {
                    "voter_id": f"concurrent_{i}",
                    "choices": [
                        {"restaurant": "아비꼬", "menu": "카레"},
                        {"restaurant": "버거킹", "menu": "와퍼"},
                        {"restaurant": f"동네맛집{i}", "menu": "삼겹살"},
                    ],
                },
            )

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(_cast, range(8)))
        assert all(c == 200 for c, _ in results)

        # 7b. 11th brand-new voter MUST be rejected with 409 because expected_count=10 is full!
        code, full_err = req_json(
            f"{base}/api/vote",
            "POST",
            {"voter_id": "extra_11th_voter", "choices": [{"restaurant": "아비꼬", "menu": "카레"}]},
        )
        assert code == 409 and "모두 투표를 마쳤어요" in full_err["error"], f"Headcount cap failed: {code} {full_err}"

        # 7c. Existing voter editing their vote when room is full (10/10) MUST STILL SUCCEED!
        code, edit_ok = req_json(
            f"{base}/api/vote",
            "POST",
            {"voter_id": "voter_1", "choices": [{"restaurant": "아비꼬", "menu": "허브치킨카레"}, {"restaurant": "홍콩반점", "menu": "짬뽕"}]},
        )
        assert code == 200 and edit_ok["submission_count"] == 10 and edit_ok["updated"] is True

        # 8. Simultaneous double/quadruple /api/close race test -> all must succeed idempotently (200)!
        with ThreadPoolExecutor(max_workers=4) as pool:
            close_res = list(pool.map(lambda _: req_json(f"{base}/api/close", "POST", {}), range(4)))
        assert all(c == 200 for c, _ in close_res), f"Concurrent close failed: {close_res}"
        final_state = close_res[0][1]
        assert final_state["status"] == "result"
        assert len(final_state["result"]["candidates"]) == 11  # 아비꼬, 버거킹, 홍콩반점 + 8 동네맛집 (0..7)

        # Verify Burger King & Abiko in final result
        by_name = {c["name"]: c for c in final_state["result"]["candidates"]}
        assert "버거" in by_name["버거킹"]["category"]
        assert "37.6508" not in urllib.parse.unquote(by_name["아비꼬"]["naver_url"])

        # 9. Reset returns cleanly to setup
        code, rst = req_json(f"{base}/api/reset", "POST")
        assert code == 200 and rst["status"] == "setup" and rst["origin_name"] is None
        print("✓ HTTP validation, 3-choices-per-person, ballot dedup, and concurrency race tests passed")
    finally:
        server.shutdown()


def test_poll_mode_and_restaurant_autocomplete():
    import os
    os.environ["DISABLE_LIVE_WEB_LOOKUP"] = "1"
    db.init_db()
    server = AppHTTPServer(("127.0.0.1", 0), AppHandler)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{port}"

    try:
        # 1. Restaurant autocomplete endpoint works with partial name (even with offline local fallback)
        code, ac = req_json(
            f"{base}/api/restaurants/search?q={urllib.parse.quote('버거')}&lat=37.6508&lng=126.7874&radius_km=2&origin_name={urllib.parse.quote('일산 백석동')}"
        )
        assert code == 200 and len(ac["results"]) >= 1, f"Autocomplete failed: {code} {ac}"
        assert any("버거" in r["name"] for r in ac["results"])

        # Empty query returns empty results cleanly (200)
        code, ac_empty = req_json(f"{base}/api/restaurants/search?q=")
        assert code == 200 and ac_empty["results"] == []

        # 2. Poll Mode validation: < 2 options must return 400
        code, _ = req_json(
            f"{base}/api/start",
            "POST",
            {
                "mode": "poll",
                "expected_count": 2,
                "origin_name": "일산 백석동",
                "origin_lat": 37.6508,
                "origin_lng": 126.7874,
                "max_radius_km": 2.0,
                "poll_options": [{"restaurant": "버거킹", "menu": "와퍼"}],
            },
        )
        assert code == 400, "Poll mode with <2 options must return 400"

        # 3. Poll Mode valid start with 6 options -> capped to 5, duplicates deduped
        code, started = req_json(
            f"{base}/api/start",
            "POST",
            {
                "mode": "poll",
                "expected_count": 2,
                "origin_name": "일산 백석동",
                "origin_lat": 37.6508,
                "origin_lng": 126.7874,
                "max_radius_km": 2.0,
                "poll_options": [
                    {"restaurant": "버거킹", "menu": "콰트로치즈와퍼"},
                    {"restaurant": "버거 킹", "menu": "와퍼"},  # duplicate -> skipped
                    {"restaurant": "아비꼬", "menu": "허브치킨카레"},
                    {"restaurant": "윤냉삼", "menu": "냉삼"},
                    {"restaurant": "홍콩반점", "menu": "짬뽕"},
                    {"restaurant": "스타벅스", "menu": "아메리카노"},
                    {"restaurant": "교촌치킨", "menu": "허니콤보"},  # 6th distinct -> truncated to 5
                ],
            },
        )
        assert code == 200
        assert started["mode"] == "poll"
        assert started["max_choices"] == 2
        assert len(started["poll_options"]) == 5, f"Expected 5 deduped options, got {started['poll_options']}"
        opt_ids = [o["id"] for o in started["poll_options"]]

        # 4. Poll Mode vote validation: 0 selections -> 400, 3 selections -> 400, invalid ID -> 400
        code, _ = req_json(f"{base}/api/vote", "POST", {"voter_id": "poll_voter_1", "selected_option_ids": []})
        assert code == 400
        code, _ = req_json(f"{base}/api/vote", "POST", {"voter_id": "poll_voter_1", "selected_option_ids": opt_ids[:3]})
        assert code == 400, "Poll mode must reject >2 selections"
        code, _ = req_json(f"{base}/api/vote", "POST", {"voter_id": "poll_voter_1", "selected_option_ids": ["nonexistent"]})
        assert code == 400

        # 5. Valid 2-pick vote by voter 1 + cookie dedup on refresh
        code, v1 = req_json(
            f"{base}/api/vote",
            "POST",
            {"voter_id": "poll_voter_1", "selected_option_ids": [opt_ids[0], opt_ids[1]]},
        )
        assert code == 200 and v1["submission_count"] == 1 and len(v1["my_submission"]["choices"]) == 2
        assert v1["my_submission"]["choices"][0]["option_id"] == opt_ids[0]

        code, v1_refresh = req_json(
            f"{base}/api/vote",
            "POST",
            {"voter_id": "poll_voter_1_after_refresh", "selected_option_ids": [opt_ids[0], opt_ids[2]]},
            extra_headers={"Cookie": "dana_voter_id=poll_voter_1"},
        )
        assert code == 200 and v1_refresh["submission_count"] == 1 and v1_refresh["updated"] is True

        # 6. Voter 2 picks opt_ids[0] -> reaches headcount 2/2, 3rd voter rejected with 409
        code, v2 = req_json(
            f"{base}/api/vote",
            "POST",
            {"voter_id": "poll_voter_2", "selected_option_ids": [opt_ids[0]]},
        )
        assert code == 200 and v2["submission_count"] == 2

        code, v3_full = req_json(
            f"{base}/api/vote",
            "POST",
            {"voter_id": "poll_voter_3_extra", "selected_option_ids": [opt_ids[1]]},
        )
        assert code == 409

        # 7. Close poll -> verify vote tally (버거킹 got 2 votes, 윤냉삼 got 1 vote)
        code, closed = req_json(f"{base}/api/close", "POST", {})
        assert code == 200 and closed["status"] == "result" and closed["mode"] == "poll"
        cands_by_name = {c["name"]: c for c in closed["result"]["candidates"]}
        assert cands_by_name["버거킹"]["votes"] == 2
        assert cands_by_name["윤냉삼"]["votes"] == 1
        if cands_by_name["버거킹"]["is_open"]:
            assert closed["result"]["winner"]["name"] == "버거킹"

        # 8. Revote keeps mode="poll" and poll_options!
        code, rev = req_json(f"{base}/api/revote", "POST", {})
        assert code == 200 and rev["status"] == "voting" and rev["mode"] == "poll"
        assert len(rev["poll_options"]) == 5 and rev["submission_count"] == 0

        # 9. Reset restores default fortune mode and clears poll_options
        code, rst = req_json(f"{base}/api/reset", "POST", {})
        assert code == 200 and rst["status"] == "setup" and rst["mode"] == "fortune" and rst["poll_options"] == []
        print("✓ Poll mode (2~5 options, max 2 picks, tally, revote, reset) & restaurant autocomplete tests passed")
    finally:
        server.shutdown()


if __name__ == "__main__":
    assert is_valid_coord(37.5, 127.0) and not is_valid_coord("nan", 127.0)
    assert "백석" in reverse_geocode_label(37.6508, 126.7874)
    test_category_classification_and_collisions()
    test_gps_coordinate_sanitization_and_naver_links()
    test_transit_bus_arrival_and_transfer_routes()
    test_tie_breaker_edge_cases()
    test_http_validation_3choices_and_concurrency()
    test_poll_mode_and_restaurant_autocomplete()
    print("\nALL SIMULATION & EDGE-CASE TESTS PASSED!")
