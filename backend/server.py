#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
📝 펀드 모의고사 서버 (펀드투자권유자문인력 실전 4회분 400제)
============================================================
- 표준 라이브러리 http.server 기반 초경량 서버 (의존성 없음)
- 정적 프론트엔드 + 문제은행 + AI 유사문제 생성 중계
- 개인 학습 기록은 브라우저 localStorage(fundExam.v1)에만 저장 (서버 저장·로그 없음)
- Gemini 키: 서버는 환경변수 GEMINI_API_KEY 를 쓰고 **존재 여부만** 알려 준다.
  키 자체는 어떤 응답에도 담지 않는다.
"""

from __future__ import annotations

import asyncio
import hashlib
import html as html_lib
import json
import os
import re
import threading
import time
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

import gemini_client

try:  # 음성 합성(서버 MP3) — 설치되지 않아도 서버는 뜨고, 프론트가 클라이언트 TTS로 폴백한다
    import edge_tts
    EDGE_TTS_OK = True
    EDGE_TTS_ERR = ""
except Exception as _exc:  # pragma: no cover
    edge_tts = None
    EDGE_TTS_OK = False
    EDGE_TTS_ERR = str(_exc)

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FRONTEND_DIR = os.path.join(BASE_DIR, "frontend")
DATA_DIR = os.path.join(BASE_DIR, "data")
QUESTIONS_PATH = os.path.join(DATA_DIR, "questions.json")
GAP_PATH = os.path.join(DATA_DIR, "gap_questions.json")
PORT = int(os.environ.get("PORT") or 8770)
SERVER_KEY = (os.environ.get("GEMINI_API_KEY") or "").strip()
APP_VERSION = "1.1.4"
TTS_VOICE = (os.environ.get("TTS_VOICE") or "ko-KR-SunHiNeural").strip()
TTS_RATES = {"-10", "+0", "+10", "+20", "+30", "+40"}

_questions_cache = {"mtime": 0, "data": None, "lock": threading.Lock()}
_gap_cache = {"mtime": 0, "data": None, "lock": threading.Lock()}

MIME = {
    ".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8", ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml", ".png": "image/png", ".ico": "image/x-icon",
    ".webmanifest": "application/manifest+json", ".woff2": "font/woff2",
}


class RateLimiter:
    def __init__(self, limit=30, window=60):
        self.limit = limit
        self.window = window
        self.hits: "OrderedDict[str, list]" = OrderedDict()
        self.lock = threading.Lock()

    def allow(self, key: str) -> bool:
        now = time.time()
        with self.lock:
            arr = [t for t in self.hits.get(key, []) if now - t < self.window]
            if len(arr) >= self.limit:
                self.hits[key] = arr
                return False
            arr.append(now)
            self.hits[key] = arr
            return True


AI_LIMIT = RateLimiter(limit=20, window=60)
SCRIPT_LIMIT = RateLimiter(limit=60, window=60)
TTS_LIMIT = RateLimiter(limit=120, window=60)

# ── 음성 듣기 캐시 (메모리 LRU) ────────────────────────────────────────
_tts_cache: "OrderedDict[str, bytes]" = OrderedDict()
_tts_lock = threading.Lock()
TTS_CACHE_MAX = 160
_script_cache: "OrderedDict[str, dict]" = OrderedDict()
_script_lock = threading.Lock()
SCRIPT_CACHE_MAX = 400


def _lru_get(cache, lock, key):
    with lock:
        v = cache.get(key)
        if v is not None:
            cache.move_to_end(key)
        return v


def _lru_put(cache, lock, key, value, limit):
    with lock:
        cache[key] = value
        cache.move_to_end(key)
        while len(cache) > limit:
            cache.popitem(last=False)


def _clean_text(raw) -> str:
    """해설 HTML을 읽기 좋은 평문으로."""
    txt = str(raw or "")
    txt = re.sub(r"<br\s*/?>", " ", txt, flags=re.I)
    txt = re.sub(r"</(p|div|li|tr)>", ". ", txt, flags=re.I)
    txt = re.sub(r"<[^>]+>", "", txt)
    txt = html_lib.unescape(txt)
    txt = txt.replace("\u00a0", " ")
    txt = re.sub(r"\s+", " ", txt).strip()
    txt = re.sub(r"\s*\.\s*\.+", ". ", txt)
    return txt


def _speakable(txt: str) -> str:
    """음성으로 읽기 좋게 — 괄호·기호·특수문자를 말로 풀어 쓴다."""
    t = str(txt or "")
    t = re.sub(r"양\s*\(\s*\+\s*\)", "양", t)
    t = re.sub(r"음\s*\(\s*-\s*\)", "음", t)
    t = t.replace("(+)", " 플러스 ").replace("(＋)", " 플러스 ")
    t = t.replace("(-)", " 마이너스 ").replace("(－)", " 마이너스 ")
    t = re.sub(r"\(([^)]{1,20})\)", r" \1 ", t)
    t = t.replace("→", " 는 ").replace("←", " 에서 ").replace("↔", " 와 ")
    t = t.replace("~", " 에서 ").replace("&", " 그리고 ")
    t = re.sub(r"([0-9])\s*%", r"\1퍼센트", t)
    t = t.replace("—", ", ").replace("–", ", ").replace("·", " ").replace("/", " 또는 ")
    t = t.replace("‘", "").replace("’", "").replace("“", "").replace("”", "")
    t = re.sub(r"[<>*_\[\]{}|]", " ", t)
    t = re.sub(r"\s*,\s*", ", ", t)
    t = re.sub(r"\s+", " ", t)
    t = re.sub(r"\s+([.,!?])", r"\1", t)
    t = re.sub(r"([.!?])(?=[^\s.!?0-9])", r"\1 ", t)
    return t.strip(" ,")


def _sentences(txt: str) -> list:
    parts = re.split(r"(?<=[.!?])\s+", txt)
    return [p.strip() for p in parts if p.strip()]


def fallback_script(q: dict) -> str:
    """AI 없이도 바로 들을 수 있는 2~3문장 — 해설을 구어체로 다듬는다."""
    subject = q.get("subject") or ""
    unit = q.get("unit") or ""
    head = (subject.replace("제1과목", "1과목").replace("제2과목", "2과목")
            .replace("제3과목", "3과목").replace("펀드일반", "펀드일반").strip())
    where = " ".join([x for x in (head, unit) if x]).strip()
    sents = _sentences(_clean_text(q.get("explanation")))
    body = ""
    for s in sents:
        if len(body) + len(s) > 210:
            break
        body += (" " if body else "") + s
    if not body and sents:
        body = sents[0][:210]
    if not body:
        body = _clean_text(q.get("stem"))[:160]
    if body and not re.search(r"[.!?]$", body):
        body += "."
    answer_text = _speakable(_clean_text(q.get("answer_text")))
    opening = (where + " 문제입니다.") if where else "다음 문제입니다."
    lines = [opening, body]
    if answer_text:
        a = answer_text[:90].rstrip()
        lines.append("정답은 " + a + ("" if a.endswith("입니다") else " 입니다."))
    lines.append("시험에서는 이 개념의 표현을 그대로 기억해 두세요.")
    return _speakable(" ".join([x for x in lines if x]).strip())


def _tts_bytes(text: str, rate: str) -> bytes:
    if not (EDGE_TTS_OK and edge_tts):
        raise RuntimeError("edge-tts 미설치")

    async def run() -> bytes:
        comm = edge_tts.Communicate(text, TTS_VOICE, rate=rate)
        buf = bytearray()
        async for ch in comm.stream():
            if ch.get("type") == "audio":
                buf.extend(ch.get("data") or b"")
        return bytes(buf)

    last = None
    for _ in range(2):  # 토큰·연결 오류 1회 재시도
        try:
            data = asyncio.run(run())
            if data:
                return data
            last = RuntimeError("빈 오디오")
        except Exception as exc:  # noqa: BLE001
            last = exc
            time.sleep(0.4)
    raise RuntimeError(str(last or "음성 생성 실패"))


def norm_rate(raw) -> str:
    r = str(raw or "+0%").strip().replace("%", "")
    if not r.startswith("+") and not r.startswith("-"):
        r = "+" + r
    return r if r in TTS_RATES else "+0"


def load_questions():
    with _questions_cache["lock"]:
        try:
            mtime = os.path.getmtime(QUESTIONS_PATH)
        except OSError:
            return []
        if _questions_cache["data"] is None or mtime != _questions_cache["mtime"]:
            with open(QUESTIONS_PATH, encoding="utf-8") as f:
                _questions_cache["data"] = json.load(f)
            _questions_cache["mtime"] = mtime
        return _questions_cache["data"]


def load_gap_questions():
    """틈새문제 300제 — 모의고사 1~4회와 분리된 문제은행."""
    with _gap_cache["lock"]:
        try:
            mtime = os.path.getmtime(GAP_PATH)
        except OSError:
            return []
        if _gap_cache["data"] is None or mtime != _gap_cache["mtime"]:
            try:
                with open(GAP_PATH, encoding="utf-8") as f:
                    _gap_cache["data"] = json.load(f)
            except (OSError, ValueError):
                return []
            _gap_cache["mtime"] = mtime
        return _gap_cache["data"]


class Handler(BaseHTTPRequestHandler):
    server_version = "FundExam/" + APP_VERSION
    protocol_version = "HTTP/1.1"

    # ------------------------------------------------------------------ util
    def log_message(self, fmt, *args):  # 로그에 개인정보·키를 남기지 않는다
        pass

    def _json(self, obj, status=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _fail(self, message, status=400, **extra):
        payload = {"ok": False, "error": message}
        payload.update(extra)
        self._json(payload, status)

    def _read_json(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except Exception:
            return {}
        try:
            if length <= 0:
                return {}
            raw = self.rfile.read(length)
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return {}

    def _serve_file(self, path):
        safe = os.path.normpath(path).lstrip("/")
        full = os.path.join(FRONTEND_DIR, safe)
        if not os.path.abspath(full).startswith(os.path.abspath(FRONTEND_DIR)):
            self._fail("잘못된 경로입니다.", 403)
            return
        if not os.path.isfile(full):
            self._fail("파일을 찾을 수 없습니다.", 404)
            return
        ext = os.path.splitext(full)[1].lower()
        ctype = MIME.get(ext, "application/octet-stream")
        with open(full, "rb") as f:
            body = f.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache" if ext in (".html", ".js", ".css") else "public, max-age=3600")
        self.end_headers()
        self.wfile.write(body)

    # ------------------------------------------------------------------ routes
    def do_GET(self):  # noqa: N802
        path = urlparse(self.path).path
        if path == "/api/health":
            self._json({
                "ok": True,
                "hasServerKey": bool(SERVER_KEY),
                "version": APP_VERSION,
                "questions": len(load_questions()),
                "gapQuestions": len(load_gap_questions()),
                "tts": EDGE_TTS_OK,
                "ttsVoice": TTS_VOICE,
                "time": time.strftime("%Y-%m-%dT%H:%M:%S"),
            })
            return
        if path == "/api/questions":
            qs = load_questions()
            if not qs:
                self._fail("문제은행을 불러오지 못했습니다.", 500)
                return
            self._json({"ok": True, "count": len(qs), "questions": qs})
            return
        if path == "/api/gap-questions":
            gq = load_gap_questions()
            if not gq:
                self._fail("틈새문제를 불러오지 못했습니다.", 500)
                return
            self._json({"ok": True, "count": len(gq), "questions": gq})
            return
        if path == "/api/ai/check":
            key = (self.headers.get("X-Gemini-Key") or "").strip() or SERVER_KEY
            if not key:
                self._json({"ok": False, "error": "키가 없습니다."}, 400)
                return
            try:
                self._json({"ok": True, "info": gemini_client.check_key(key)})
            except Exception:
                self._fail("키를 확인하지 못했습니다.", 400)
            return
        if path.startswith("/api/"):
            self._fail("없는 API 주소입니다.", 404)
            return
        if path in ("", "/"):
            path = "/index.html"
        self._serve_file(path)

    def _send_audio(self, body: bytes, hit: bool):
        self.send_response(200)
        self.send_header("Content-Type", "audio/mpeg")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "public, max-age=86400")
        self.send_header("X-TTS-Cache", "hit" if hit else "miss")
        self.end_headers()
        self.wfile.write(body)

    def _post_tts(self):
        """텍스트 → MP3(edge-tts). 같은 문항·배속은 메모리 캐시에서 즉시 반환."""
        if not TTS_LIMIT.allow(self.client_address[0]):
            self._fail("음성 요청이 너무 많습니다. 잠시 후 다시 시도해 주세요.", 429)
            return
        if not EDGE_TTS_OK:
            self._fail("서버 음성 합성을 쓸 수 없습니다.", 503, needsClientTts=True)
            return
        data = self._read_json()
        text = _speakable(_clean_text(data.get("text")))[:1400].strip()
        if len(text) < 2:
            self._fail("읽을 텍스트가 없습니다.", 400)
            return
        rate = norm_rate(data.get("rate"))
        ck = hashlib.sha1((TTS_VOICE + "|" + rate + "|" + text).encode("utf-8")).hexdigest()
        cached = _lru_get(_tts_cache, _tts_lock, ck)
        if cached:
            self._send_audio(cached, True)
            return
        try:
            body = _tts_bytes(text, rate + "%")
        except Exception:
            self._fail("음성을 생성하지 못했습니다. 잠시 후 다시 시도해 주세요.", 502,
                       needsClientTts=True)
            return
        _lru_put(_tts_cache, _tts_lock, ck, body, TTS_CACHE_MAX)
        self._send_audio(body, False)

    def _post_concept(self):
        """문항 → 운전용 2~3문장 개념 스크립트 (Gemini 폴백 체인 → 해설 정리 폴백)."""
        if not SCRIPT_LIMIT.allow(self.client_address[0]):
            self._fail("요청이 너무 많습니다. 잠시 후 다시 시도해 주세요.", 429)
            return
        data = self._read_json()
        q = {k: str(data.get(k) or "") for k in
             ("id", "subject", "unit", "stem", "answer_text", "explanation")}
        if not (q["stem"] or q["explanation"]):
            self._fail("문항 정보가 없습니다.", 400)
            return
        ck = hashlib.sha1(("v1|" + q["id"] + "|" + q["stem"][:100] + "|"
                           + q["explanation"][:160]).encode("utf-8")).hexdigest()
        cached = _lru_get(_script_cache, _script_lock, ck)
        if cached:
            self._json(cached)
            return
        client_key = (self.headers.get("X-Gemini-Key") or data.get("api_key") or "").strip()
        ai_key = SERVER_KEY or client_key
        payload = None
        if ai_key:
            try:
                res = gemini_client.concept_script(ai_key, q)
                payload = {"ok": True, "script": res["script"], "source": "ai",
                           "model": res["model"]}
            except Exception:
                payload = None
        if payload is None:
            payload = {"ok": True, "script": fallback_script(q), "source": "fallback"}
        _lru_put(_script_cache, _script_lock, ck, payload, SCRIPT_CACHE_MAX)
        self._json(payload)

    def do_POST(self):  # noqa: N802
        path = urlparse(self.path).path
        if path == "/api/tts":
            self._post_tts()
            return
        if path == "/api/wrong-concept-script":
            self._post_concept()
            return
        if path != "/api/generate-similar":
            self._fail("없는 API 주소입니다.", 404)
            return
        if not AI_LIMIT.allow(self.client_address[0]):
            self._fail("AI 요청이 너무 많습니다. 잠시 후 다시 시도해 주세요.", 429)
            return
        data = self._read_json()
        client_key = (self.headers.get("X-Gemini-Key") or data.get("api_key") or "").strip()
        key = SERVER_KEY or client_key
        if not key:
            self._fail("AI 키가 설정되지 않았습니다. 설정에서 본인 키를 입력해 주세요.", 401,
                       needsKey=True)
            return
        q = data.get("question") or {}
        if not isinstance(q, dict) or not q.get("stem"):
            self._fail("문제 정보가 없습니다.", 400)
            return
        try:
            result = gemini_client.generate_similar(key, q, int(data.get("count") or 3))
        except gemini_client.AIError as exc:
            self._fail(str(exc), exc.status)
            return
        except Exception:
            self._fail("AI 생성에 실패했습니다. 잠시 후 다시 시도해 주세요.", 502)
            return
        self._json({"ok": True, "count": len(result["items"]), "items": result["items"],
                    "model": result["model"]})


def main():
    qs = load_questions()
    print(f"📝 펀드 모의고사 서버 v{APP_VERSION} — 모의고사 {len(qs)}문항, "
          f"틈새문제 {len(load_gap_questions())}문항, 포트 {PORT}, "
          f"서버 키 {'있음' if SERVER_KEY else '없음'}")
    httpd = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    httpd.daemon_threads = True
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n종료합니다.")


if __name__ == "__main__":
    main()
