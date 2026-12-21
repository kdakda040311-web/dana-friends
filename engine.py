"""Vote normalization, concurrent restaurant lookup, strict closed-restaurant exclusion,
and tie-breaker decision engine."""
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
import re

from adapters.geocode import extract_clean_area_keyword
from adapters.restaurant import lookup_restaurant


def normalize_restaurant_name(name):
    text = (name or "").strip().lower()
    text = re.sub(r"[\s\-_·.,!?'\"()\[\]~/]+", "", text)
    return text


def format_distance(meters):
    if meters is None:
        return "거리 미상"
    if meters < 1000:
        return f"{int(round(meters))}m"
    return f"{meters / 1000:.1f}km"


def estimate_walk_minutes(meters):
    if meters is None:
        return None
    return max(1, int(round((meters * 1.18) / 72.0)))


def tally_and_decide(
    all_submissions,
    origin_lat,
    origin_lng,
    origin_name,
    max_radius_km=None,
    now_dt=None,
):
    """Aggregate anonymous submissions, enrich concurrently, STRICTLY exclude closed restaurants,
    and pick the optimal visitable winner."""
    groups = defaultdict(
        lambda: {
            "raw_names": Counter(),
            "menus": Counter(),
            "votes": 0,
        }
    )

    total_voters = len(all_submissions)
    total_votes = 0

    for voter_choices in all_submissions:
        seen_in_ballot = set()
        for item in voter_choices:
            raw_name = (item.get("restaurant") or "").strip()
            raw_menu = (item.get("menu") or "").strip()
            if not raw_name:
                continue
            key = normalize_restaurant_name(raw_name)
            if not key:
                continue
            grp = groups[key]
            grp["raw_names"][raw_name] += 1
            if raw_menu:
                for sub_m in [m.strip() for m in raw_menu.split(",") if m.strip()]:
                    grp["menus"][sub_m] += 1
            if key not in seen_in_ballot:
                grp["votes"] += 1
                total_votes += 1
                seen_in_ballot.add(key)

    if not groups:
        return {
            "empty": True,
            "all_closed": False,
            "total_voters": total_voters,
            "total_votes": 0,
            "is_tie": False,
            "winner": None,
            "candidates": [],
            "excluded_candidates": [],
            "reason_title": "제출된 식당이 없습니다",
            "reason_summary": "최소 1명 이상 식당을 제출한 뒤 마감해 주세요.",
            "tie_breakdown": [],
        }

    max_radius_m = float(max_radius_km) * 1000.0 if max_radius_km else None
    clean_area = extract_clean_area_keyword(origin_name, origin_lat, origin_lng)
    if origin_name and not re.search(r"\d+\.\d+", origin_name):
        clean_origin_display = origin_name
    else:
        clean_origin_display = clean_area or "출발지"

    prepared = []
    for key, grp in groups.items():
        display_name = sorted(
            grp["raw_names"].items(), key=lambda kv: (-kv[1], len(kv[0]))
        )[0][0]
        menus = [{"name": m, "count": c} for m, c in grp["menus"].most_common()]
        prepared.append((key, grp, display_name, menus))

    def _enrich_one(entry):
        key, grp, display_name, menus = entry
        meta = lookup_restaurant(
            name=display_name,
            origin_lat=origin_lat,
            origin_lng=origin_lng,
            origin_name=clean_origin_display,
            max_radius_km=max_radius_km,
            now_dt=now_dt,
            menus=menus,
            clean_area=clean_area,
        )
        dist_m = meta["distance_meters"]
        within_radius = True if max_radius_m is None else (dist_m <= max_radius_m)
        walk_min = estimate_walk_minutes(dist_m)
        is_open = bool(meta["is_open"])
        return {
            "key": key,
            "name": display_name,
            "branch_name": meta.get("branch_name", display_name),
            "aliases": list(grp["raw_names"].keys()),
            "votes": grp["votes"],
            "menus": menus,
            "is_open": is_open,
            "is_excluded": not is_open,
            "exclude_reason": "" if is_open else f"{meta['status_label']} ({meta['hours_text']})",
            "status_code": meta["status_code"],
            "status_label": meta["status_label"],
            "hours_text": meta["hours_text"],
            "holiday_text": meta["holiday_text"],
            "wait_minutes": meta["wait_minutes"],
            "wait_label": meta["wait_label"],
            "wait_detail": meta.get("wait_detail", ""),
            "waiting_cutoff_likely": bool(meta.get("waiting_cutoff_likely")),
            "early_cutoff_risk": bool(meta.get("early_cutoff_risk")),
            "has_catchtable": bool(meta.get("catchtable_slug")),
            "distance_meters": dist_m,
            "distance_label": format_distance(dist_m),
            "walk_minutes": walk_min,
            "within_radius": within_radius,
            "lat": meta["lat"],
            "lng": meta["lng"],
            "address": meta["address"],
            "category": meta["category"],
            "data_source": meta["data_source"],
            "data_source_label": meta["data_source_label"],
            "naver_url": meta["naver_url"],
            "kakao_url": meta.get("kakao_url", ""),
            "catchtable_url": meta["catchtable_url"],
            "search_query": meta.get("search_query", display_name),
            "is_tied_top": False,
            "tie_note": "",
        }

    workers = min(3, max(1, len(prepared)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        all_cands = list(pool.map(_enrich_one, prepared))

    # HARD RULE: Closed / holiday / break-time restaurants are STRICTLY EXCLUDED from winning,
    # regardless of vote count! You cannot go eat at a closed restaurant right now.
    open_cands = [c for c in all_cands if c["is_open"]]
    closed_cands = [c for c in all_cands if not c["is_open"]]

    def open_rank_key(c):
        return (
            -c["votes"],
            1 if c["waiting_cutoff_likely"] else 0,  # Prefer restaurants not at risk of CatchTable early cutoff
            1 if c["status_code"] == "CLOSING_SOON" else 0,  # Prefer full '영업 중' over '곧 영업 종료'
            0 if c["within_radius"] else 1,
            c["wait_minutes"],
            c["distance_meters"],
            c["name"],
        )

    def closed_rank_key(c):
        return (-c["votes"], c["distance_meters"], c["name"])

    open_cands.sort(key=open_rank_key)
    closed_cands.sort(key=closed_rank_key)

    ordered = open_cands + closed_cands
    for idx, c in enumerate(ordered):
        c["rank"] = idx + 1
        if not c["is_open"]:
            c["tie_note"] = f"방문 불가 제외 · {c['status_label']}"
        elif c["waiting_cutoff_likely"]:
            c["tie_note"] = f"웨이팅 조기마감 주의 · {c['distance_label']}"
        elif not c["within_radius"] and max_radius_km:
            c["tie_note"] = f"반경 {max_radius_km:g}km 초과 ({c['distance_label']})"
        else:
            c["tie_note"] = f"웨이팅 {c['wait_label']} · 도보 {c['walk_minutes']}분"

    # Case A: ALL voted restaurants are closed right now -> DO NOT pick a closed winner!
    if not open_cands:
        closed_desc = ", ".join(f"'{c['name']}'({c['status_label']})" for c in closed_cands)
        return {
            "empty": False,
            "all_closed": True,
            "total_voters": total_voters,
            "total_votes": total_votes,
            "is_tie": False,
            "tied_count": 0,
            "max_radius_km": max_radius_km,
            "origin": {
                "name": clean_origin_display,
                "lat": origin_lat,
                "lng": origin_lng,
            },
            "winner": None,
            "candidates": ordered,
            "excluded_candidates": closed_cands,
            "reason_title": "현재 영업 중인 후보 식당이 없습니다",
            "reason_summary": (
                f"제출된 식당({closed_desc})이 모두 현재 휴무이거나 영업시간 외 상태여서 자동 제외되었습니다. "
                "헛걸음하지 않도록 지금 영업 중인 식당으로 재투표해 주세요!"
            ),
            "tie_breakdown": [
                f"{c['name']} ({c['votes']}표): {c['hours_text']}" for c in closed_cands
            ],
        }

    # Case B: At least 1 open candidate exists!
    top_open_votes = open_cands[0]["votes"]
    tied_open_top = [c for c in open_cands if c["votes"] == top_open_votes]
    # Also check if any closed candidate had >= top_open_votes so we explain why it was excluded!
    higher_or_tied_closed = [c for c in closed_cands if c["votes"] >= top_open_votes]

    is_tie = (len(tied_open_top) >= 2) or (
        len(higher_or_tied_closed) >= 1 and higher_or_tied_closed[0]["votes"] == top_open_votes
    )
    for c in tied_open_top:
        c["is_tied_top"] = len(tied_open_top) >= 2

    winner = open_cands[0]
    reason_title, reason_summary, tie_breakdown = _build_reason(
        winner=winner,
        tied_open_top=tied_open_top,
        excluded_high_vote=higher_or_tied_closed,
        all_excluded=closed_cands,
        total_votes=total_votes,
        total_voters=total_voters,
        max_radius_km=max_radius_km,
    )

    return {
        "empty": False,
        "all_closed": False,
        "total_voters": total_voters,
        "total_votes": total_votes,
        "is_tie": is_tie,
        "tied_count": len(tied_open_top) + len(higher_or_tied_closed) if is_tie else 0,
        "max_radius_km": max_radius_km,
        "origin": {
            "name": clean_origin_display,
            "lat": origin_lat,
            "lng": origin_lng,
        },
        "winner": winner,
        "candidates": ordered,
        "excluded_candidates": closed_cands,
        "reason_title": reason_title,
        "reason_summary": reason_summary,
        "tie_breakdown": tie_breakdown,
    }


def _build_reason(
    winner,
    tied_open_top,
    excluded_high_vote,
    all_excluded,
    total_votes,
    total_voters,
    max_radius_km,
):
    breakdown = []
    clauses = []

    # 1. Explain any higher-voted or tied CLOSED restaurants that were excluded!
    if excluded_high_vote:
        higher_closed = [c for c in excluded_high_vote if c["votes"] > winner["votes"]]
        equal_closed = [c for c in excluded_high_vote if c["votes"] == winner["votes"]]
        if higher_closed:
            hc_desc = ", ".join(f"'{c['name']}'({c['votes']}표 · {c['status_label']})" for c in higher_closed)
            clauses.append(f"최다 득표인 {hc_desc}은(는) 현재 미영업 상태여서 방문 불가로 자동 제외했습니다.")
            breakdown.append(f"휴무·영업종료 제외: {hc_desc} 제외")
        if equal_closed:
            ec_desc = ", ".join(f"'{c['name']}'({c['status_label']})" for c in equal_closed)
            clauses.append(f"동점 후보 중 {ec_desc}은(는) 현재 미영업 상태여서 제외했습니다.")
            breakdown.append(f"휴무·영업종료 제외: {ec_desc} 제외")
    elif all_excluded:
        ex_desc = ", ".join(f"'{c['name']}'({c['status_label']})" for c in all_excluded)
        breakdown.append(f"미영업 후보 자동 제외: {ex_desc}")

    # 2. Single open top-scorer
    if len(tied_open_top) == 1:
        if excluded_high_vote:
            title = f"미영업 후보 제외 · 영업 중인 '{winner['name']}' 최종 선정"
            clauses.append(
                f"현재 바로 방문 가능한 영업 중 매장 가운데 최다 득표인 '{winner['name']}'({winner['votes']}표)이(가) 최종 선정되었습니다."
            )
        else:
            title = f"다수결 1위 · '{winner['name']}' 선정"
            clauses.append(
                f"참여자 {total_voters}명(총 {total_votes}표) 중 현재 영업 중인 '{winner['name']}'이(가) "
                f"{winner['votes']}표로 최다 득표를 받아 선정되었습니다."
            )

        if winner["waiting_cutoff_likely"]:
            clauses.append(
                "⚠️ 단, 인기 매장으로 현재 시간대 캐치테이블·현장 웨이팅이 조기 마감되었을 수 있으니 출발 전 캐치테이블 버튼을 눌러 대기 마감 여부를 꼭 확인하세요!"
            )
            breakdown.append("주의: 피크타임 캐치테이블·현장 웨이팅 조기마감 빈번 매장")
        return title, " ".join(clauses), breakdown

    # 3. Tie among 2+ OPEN restaurants
    tied_names = ", ".join(f"'{c['name']}'" for c in tied_open_top)
    title = f"{winner['votes']}표 동점 · 실시간 대기·거리 분석으로 '{winner['name']}' 선정"
    clauses.append(f"현재 영업 중인 {tied_names}이(가) 각각 {winner['votes']}표로 동점이었습니다.")

    others = tied_open_top[1:]

    # Stage A: Waiting early-cutoff check
    cutoff_others = [c for c in others if c["waiting_cutoff_likely"]]
    safe_others = [c for c in others if not c["waiting_cutoff_likely"]]
    if not winner["waiting_cutoff_likely"] and cutoff_others:
        co_desc = ", ".join(f"'{c['name']}'" for c in cutoff_others)
        clauses.append(
            f"{co_desc}은(는) 피크타임 웨이팅 조기마감 위험이 높아 헛걸음 방지를 위해 후순위로 조정했습니다."
        )
        breakdown.append(f"웨이팅 마감 위험 필터: {co_desc} 조기마감 주의")
        pool = safe_others
    else:
        pool = others

    # Stage B: Radius check
    if max_radius_km and pool:
        out_rad = [c for c in pool if not c["within_radius"]]
        in_rad = [c for c in pool if c["within_radius"]]
        if winner["within_radius"] and out_rad:
            far_desc = ", ".join(f"'{c['name']}'({c['distance_label']})" for c in out_rad)
            clauses.append(f"설정한 {max_radius_km:g}km 반경을 벗어난 {far_desc}보다 반경 내 매장을 우선했습니다.")
            breakdown.append(f"반경({max_radius_km:g}km) 필터: {far_desc} 반경 초과")
            pool = in_rad
        elif not winner["within_radius"]:
            pool = pool

    # Stage C: Wait minutes & Distance
    if pool:
        runner_up = pool[0]
        if winner["wait_minutes"] < runner_up["wait_minutes"]:
            clauses.append(
                f"네이버 플레이스 방문자 대기 기준 '{winner['name']}'({winner['wait_label']})이(가) "
                f"'{runner_up['name']}'({runner_up['wait_label']})보다 대기 부담이 적고 "
                f"거리도 {winner['distance_label']}(도보 약 {winner['walk_minutes']}분)여서 최종 선정되었습니다."
            )
            breakdown.append(
                f"웨이팅 비교: {winner['name']}({winner['wait_label']}) < {runner_up['name']}({runner_up['wait_label']})"
            )
        else:
            clauses.append(
                f"예상 대기 수준이 비슷한 가운데 출발지에서 {winner['distance_label']}(도보 약 {winner['walk_minutes']}분)로 "
                f"'{runner_up['name']}'({runner_up['distance_label']})보다 가까워 최종 선정되었습니다."
            )
            breakdown.append(
                f"거리 비교: {winner['name']}({winner['distance_label']}) < {runner_up['name']}({runner_up['distance_label']})"
            )
    else:
        clauses.append(
            f"이에 따라 대기 {winner['wait_label']} · 거리 {winner['distance_label']}인 '{winner['name']}'을(를) 최종 선정했습니다."
        )

    return title, " ".join(clauses), breakdown
