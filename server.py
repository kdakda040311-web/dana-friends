#!/usr/bin/env python3
"""Zero-dependency HTTP + SSE server for '단아와 친구들' with full input & concurrency hardening."""
import json
import mimetypes
import os
import queue
import re
import sys
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
PUBLIC_DIR = BASE_DIR / "public"
MAX_BODY_BYTES = 65536

sys.path.insert(0, str(BASE_DIR))

from adapters.env_loader import load_env  # noqa: E402
from adapters.geocode import (  # noqa: E402
    extract_clean_area_keyword,
    is_valid_coord,
    reverse_geocode_detail,
    reverse_geocode_label,
    search_locations,
)
from adapters.routing import compute_routes  # noqa: E402
import db  # noqa: E402
import engine  # noqa: E402

load_env()
db.init_db()


def _sanitize_text(val, max_len=50):
    text = str(val or "")
    # Remove control chars
    text = re.sub(r"[\x00-\x1f\x7f]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:max_len]


def _refresh_active_session_on_boot():
    """Upgrade any active/finished session on boot so clean location names & accurate categories apply immediately."""
    try:
        sess = db.get_session()
        if not sess:
            return
        if is_valid_coord(sess.get("origin_lat"), sess.get("origin_lng")):
            clean_area = extract_clean_area_keyword(
                sess.get("origin_name"), sess["origin_lat"], sess["origin_lng"]
            )
            if clean_area and sess.get("status") == "result":
                subs = db.get_all_submissions(sess["round_num"])
                if subs:
                    updated_res = engine.tally_and_decide(
                        all_submissions=subs,
                        origin_lat=sess["origin_lat"],
                        origin_lng=sess["origin_lng"],
                        origin_name=clean_area,
                        max_radius_km=sess["max_radius_km"],
                    )
                    db.save_result(updated_res)
    except Exception:
        pass


_refresh_active_session_on_boot()


class EventBroker:
    """Thread-safe SSE broadcaster for real-time updates across tabs/devices."""

    def __init__(self):
        self._lock = threading.Lock()
        self._clients = set()

    def subscribe(self):
        q = queue.Queue(maxsize=32)
        with self._lock:
            self._clients.add(q)
        return q

    def unsubscribe(self, q):
        with self._lock:
            self._clients.discard(q)

    def publish(self, event_type, payload):
        msg = f"event: {event_type}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
        with self._lock:
            dead = []
            for q in self._clients:
                try:
                    q.put_nowait(msg)
                except queue.Full:
                    dead.append(q)
            for q in dead:
                self._clients.discard(q)


BROKER = EventBroker()
_CLOSE_LOCK = threading.Lock()


def build_public_state(voter_id=None, host_token=None):
    session = db.get_session()
    submission_count = db.get_submission_count(session["round_num"])
    my_sub = db.get_voter_submission(session["round_num"], voter_id) if voter_id else None
    is_host = bool(
        host_token and session.get("host_token") and host_token == session.get("host_token")
    )
    origin_display = session["origin_name"]
    if origin_display and is_valid_coord(session.get("origin_lat"), session.get("origin_lng")):
        clean_area = extract_clean_area_keyword(origin_display, session["origin_lat"], session["origin_lng"])
        if clean_area and re.search(r"\d+\.\d+", origin_display):
            origin_display = clean_area

    return {
        "app_name": session["app_name"],
        "status": session["status"],
        "expected_count": session["expected_count"],
        "max_choices": session["max_choices"] or 3,
        "origin_name": origin_display,
        "origin_lat": session["origin_lat"],
        "origin_lng": session["origin_lng"],
        "max_radius_km": session["max_radius_km"],
        "round_num": session["round_num"],
        "submission_count": submission_count,
        "my_submission": my_sub,
        "is_host": is_host,
        "result": session["result"] if session["status"] == "result" else None,
        "updated_at": session["updated_at"],
        "api_config": {
            "naver_maps_client_id": os.environ.get("NAVER_MAPS_CLIENT_ID", ""),
            "kakao_js_key": os.environ.get("KAKAO_JS_KEY", ""),
            "has_live_place_api": bool(
                os.environ.get("KAKAO_REST_API_KEY")
                or (os.environ.get("NAVER_CLIENT_ID") and os.environ.get("NAVER_CLIENT_SECRET"))
            ),
        },
    }


def broadcast_state(reason="update"):
    session = db.get_session()
    BROKER.publish(
        "state",
        {
            "reason": reason,
            "status": session["status"],
            "round_num": session["round_num"],
            "submission_count": db.get_submission_count(session["round_num"]),
            "expected_count": session["expected_count"],
            "updated_at": session["updated_at"],
        },
    )


class AppHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        if os.environ.get("QUIET_LOGS") == "1":
            return
        sys.stderr.write(f"[menu-vote] {self.address_string()} - {fmt % args}\n")

    def _safe_write(self, data_bytes):
        try:
            self.wfile.write(data_bytes)
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def _send_json(self, data, status=200):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self._safe_write(body)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def _read_json(self):
        raw_len = self.headers.get("Content-Length", "0") or "0"
        length = int(raw_len)
        if length <= 0:
            return {}
        if length > MAX_BODY_BYTES:
            raise ValueError("요청 크기가 너무 큽니다.")
        raw = self.rfile.read(length)
        parsed = json.loads(raw.decode("utf-8"))
        if not isinstance(parsed, dict):
            raise ValueError("JSON 객체 형식이 필요합니다.")
        return parsed

    def _serve_file(self, path):
        if not path.exists() or not path.is_file():
            self.send_error(404, "Not found")
            return
        ctype, _ = mimetypes.guess_type(str(path))
        if path.suffix == ".js":
            ctype = "application/javascript; charset=utf-8"
        elif path.suffix == ".css":
            ctype = "text/css; charset=utf-8"
        elif path.suffix == ".html":
            ctype = "text/html; charset=utf-8"
        data = path.read_bytes()
        try:
            self.send_response(200)
            self.send_header("Content-Type", ctype or "application/octet-stream")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self._safe_write(data)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def _handle_sse(self):
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache, no-transform")
            self.send_header("Connection", "keep-alive")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
        except (BrokenPipeError, ConnectionResetError, OSError):
            return

        q = BROKER.subscribe()
        try:
            self.wfile.write(b": connected\n\n")
            self.wfile.flush()
            while True:
                try:
                    msg = q.get(timeout=15)
                    self.wfile.write(msg.encode("utf-8"))
                    self.wfile.flush()
                except queue.Empty:
                    self.wfile.write(b": heartbeat\n\n")
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            BROKER.unsubscribe(q)

    def do_HEAD(self):
        """Support cloud load-balancer & uptime-monitor HEAD health probes cleanly."""
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path == "/healthz":
            self._send_json({"ok": True, "app": "dana-and-friends"})
            return

        if path == "/api/events":
            self._handle_sse()
            return

        if path == "/api/state":
            voter_id = _sanitize_text((qs.get("voter_id") or [""])[0], 80)
            host_token = _sanitize_text((qs.get("host_token") or [""])[0], 80)
            self._send_json(build_public_state(voter_id=voter_id, host_token=host_token))
            return

        if path == "/api/locations/search":
            q = _sanitize_text((qs.get("q") or [""])[0], 80)
            results = search_locations(q, limit=8)
            self._send_json({"results": results})
            return

        if path == "/api/locations/reverse":
            lat_raw = (qs.get("lat") or [""])[0]
            lng_raw = (qs.get("lng") or [""])[0]
            if not is_valid_coord(lat_raw, lng_raw):
                self._send_json({"error": "유효하지 않은 좌표입니다."}, status=400)
                return
            lat, lng = float(lat_raw), float(lng_raw)
            det = reverse_geocode_detail(lat, lng)
            self._send_json(
                {
                    "name": det["name"],
                    "road_address": det.get("road_address", ""),
                    "dong": det.get("dong", ""),
                    "nearest_stop": det.get("nearest_stop", ""),
                    "lat": lat,
                    "lng": lng,
                }
            )
            return

        if path == "/api/route":
            olat_r = (qs.get("origin_lat") or [""])[0]
            olng_r = (qs.get("origin_lng") or [""])[0]
            dlat_r = (qs.get("dest_lat") or [""])[0]
            dlng_r = (qs.get("dest_lng") or [""])[0]
            if not (is_valid_coord(olat_r, olng_r) and is_valid_coord(dlat_r, dlng_r)):
                self._send_json({"error": "출발지/도착지 좌표가 올바르지 않습니다."}, status=400)
                return
            oname = _sanitize_text((qs.get("origin_name") or ["출발지"])[0], 80) or "출발지"
            dname = _sanitize_text((qs.get("dest_name") or ["도착지"])[0], 80) or "도착지"
            sess = db.get_session()
            pax = (sess.get("expected_count") if sess else None) or 4
            try:
                if (qs.get("pax") or [""])[0]:
                    pax = max(1, min(30, int((qs.get("pax") or ["4"])[0])))
            except ValueError:
                pass
            route_data = compute_routes(
                float(olat_r),
                float(olng_r),
                oname,
                float(dlat_r),
                float(dlng_r),
                dname,
                expected_count=pax,
            )
            self._send_json(route_data)
            return

        if path in ("/", "/index.html"):
            self._serve_file(PUBLIC_DIR / "index.html")
            return

        safe_rel = path.lstrip("/")
        target = (PUBLIC_DIR / safe_rel).resolve()
        if str(target).startswith(str(PUBLIC_DIR.resolve())) and target.is_file():
            self._serve_file(target)
            return

        self._serve_file(PUBLIC_DIR / "index.html")

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        try:
            body = self._read_json()
        except Exception as exc:
            self._send_json({"error": f"잘못된 요청 형식입니다: {exc}"}, status=400)
            return

        if path == "/api/start":
            try:
                expected_count = int(body.get("expected_count"))
            except (TypeError, ValueError):
                self._send_json({"error": "모임 인원수를 숫자로 설정해 주세요."}, status=400)
                return
            if expected_count < 2 or expected_count > 30:
                self._send_json({"error": "모임 인원수는 2명~30명 사이로 설정해 주세요."}, status=400)
                return

            origin_lat = body.get("origin_lat")
            origin_lng = body.get("origin_lng")
            if not is_valid_coord(origin_lat, origin_lng):
                self._send_json({"error": "현재 위치(출발지)를 정확히 선택해 주세요."}, status=400)
                return

            raw_origin_name = _sanitize_text(body.get("origin_name"), 80)
            if not raw_origin_name or re.search(r"\d+\.\d+", raw_origin_name):
                clean_origin = reverse_geocode_label(float(origin_lat), float(origin_lng))
            else:
                clean_origin = raw_origin_name

            try:
                max_radius_km = float(body.get("max_radius_km"))
            except (TypeError, ValueError):
                self._send_json({"error": "탐색 반경(km)을 설정해 주세요."}, status=400)
                return
            if not (0.2 <= max_radius_km <= 30.0):
                self._send_json({"error": "탐색 반경은 0.2km~30km 사이로 설정해 주세요."}, status=400)
                return

            max_choices = 3
            try:
                if body.get("max_choices") is not None:
                    max_choices = max(1, min(3, int(body.get("max_choices"))))
            except (TypeError, ValueError):
                max_choices = 3

            session = db.start_session(
                expected_count=expected_count,
                origin_name=clean_origin,
                origin_lat=float(origin_lat),
                origin_lng=float(origin_lng),
                max_radius_km=max_radius_km,
                max_choices=max_choices,
            )
            broadcast_state("started")
            state = build_public_state(host_token=session["host_token"])
            state["host_token"] = session["host_token"]
            self._send_json(state)
            return

        if path == "/api/reset":
            db.reset_session()
            broadcast_state("reset")
            self._send_json(build_public_state())
            return

        if path == "/api/vote":
            session = db.get_session()
            if session["status"] != "voting":
                self._send_json({"error": "현재 투표 진행 중이 아닙니다."}, status=409)
                return
            voter_id = _sanitize_text(body.get("voter_id"), 80)
            raw_choices = body.get("choices")
            if not voter_id:
                self._send_json({"error": "익명 세션 ID가 필요합니다."}, status=400)
                return
            if not isinstance(raw_choices, list):
                self._send_json({"error": "후보 목록 형식이 올바르지 않습니다."}, status=400)
                return

            max_c = session["max_choices"] or 3
            dedup_by_key = {}
            ordered_keys = []
            for idx, item in enumerate(raw_choices[:max_c], start=1):
                if not isinstance(item, dict):
                    continue
                r_name = _sanitize_text(item.get("restaurant"), 50)
                m_name = _sanitize_text(item.get("menu"), 50)
                if not r_name and m_name:
                    self._send_json(
                        {"error": f"후보 {idx}의 메뉴만 입력되었어요. 식당 이름도 함께 적어주세요."},
                        status=400,
                    )
                    return
                if not r_name:
                    continue
                norm_key = engine.normalize_restaurant_name(r_name)
                if not norm_key:
                    continue
                if norm_key not in dedup_by_key:
                    dedup_by_key[norm_key] = {"restaurant": r_name, "menus": []}
                    ordered_keys.append(norm_key)
                if m_name and m_name not in dedup_by_key[norm_key]["menus"]:
                    dedup_by_key[norm_key]["menus"].append(m_name)

            cleaned = [
                {
                    "restaurant": dedup_by_key[k]["restaurant"],
                    "menu": ", ".join(dedup_by_key[k]["menus"])[:60],
                }
                for k in ordered_keys
            ]

            if not cleaned:
                self._send_json({"error": "가고 싶은 식당 이름을 최소 1곳 입력해 주세요."}, status=400)
                return

            count = db.upsert_submission(session["round_num"], voter_id, cleaned)
            broadcast_state("voted")
            self._send_json(
                {
                    "ok": True,
                    "submission_count": count,
                    "expected_count": session["expected_count"],
                    "my_submission": {"choices": cleaned},
                }
            )
            return

        if path == "/api/close":
            voter_id = _sanitize_text(body.get("voter_id"), 80)
            host_token = _sanitize_text(body.get("host_token"), 80)
            with _CLOSE_LOCK:
                session = db.get_session()
                # Idempotent close: if already closed simultaneously by another click, return current result
                if session["status"] == "result" and session.get("result"):
                    self._send_json(build_public_state(voter_id=voter_id, host_token=host_token))
                    return
                if session["status"] != "voting":
                    self._send_json({"error": "마감할 투표가 진행 중이 아닙니다."}, status=409)
                    return

                submissions = db.get_all_submissions(session["round_num"])
                if not submissions:
                    self._send_json({"error": "아직 제출된 투표가 없습니다. 최소 1명 이상 제출해 주세요."}, status=400)
                    return

                result = engine.tally_and_decide(
                    all_submissions=submissions,
                    origin_lat=session["origin_lat"],
                    origin_lng=session["origin_lng"],
                    origin_name=session["origin_name"],
                    max_radius_km=session["max_radius_km"],
                )
                db.save_result(result)

            broadcast_state("closed")
            self._send_json(build_public_state(voter_id=voter_id, host_token=host_token))
            return

        if path == "/api/revote":
            voter_id = _sanitize_text(body.get("voter_id"), 80)
            host_token = _sanitize_text(body.get("host_token"), 80)
            session = db.get_session()
            if not session.get("origin_name") or not is_valid_coord(session.get("origin_lat"), session.get("origin_lng")):
                db.reset_session()
                broadcast_state("reset")
                self._send_json(build_public_state())
                return
            db.revote_keep_settings()
            broadcast_state("revote")
            self._send_json(build_public_state(voter_id=voter_id, host_token=host_token))
            return

        self._send_json({"error": "지원하지 않는 API 경로입니다."}, status=404)


def run_server():
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8765"))
    server = ThreadingHTTPServer((host, port), AppHandler)
    server.daemon_threads = True
    print(f"단아와 친구들 서버 실행 중: http://localhost:{port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n서버를 종료합니다.", flush=True)
        server.shutdown()


if __name__ == "__main__":
    run_server()
