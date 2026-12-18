"""Google Gemini Decision Models (gemini-decision-2) visual screen classifier & QA helper.

Downscales captured game frames to compact 512x288 JPEG and queries Google's
zero-output-token Decisions API (`POST /v1beta/decisions`) to classify menus,
verify highlighted options, and check rendering cleanliness without loading
large screenshots into an LLM coding agent's context window.

Safety invariants:
- Never logs or prints API keys.
- Never presses buttons when confidence < min_confidence (default 0.85).
- Explicitly detects and refuses to confirm save/sign-in/online/agreement menus.
- Supports offline mock mode for deterministic unit tests.
"""
import base64
import http.client
import json
import os
import subprocess
import tempfile
import time
from pathlib import Path

API_HOST = "generativelanguage.googleapis.com"
API_PATH = "/v1beta/decisions"
DEFAULT_MODEL = "gemini-decision-2"
DEFAULT_MIN_CONFIDENCE = 0.85
DEFAULT_JPEG_WIDTH = 512
DEFAULT_JPEG_HEIGHT = 288
DEFAULT_JPEG_QUALITY = 70

SCREEN_CRITERIA = {
    "title_screen": "FIFA Street title screen or 'Press Start' / 'Press Any Button' screen.",
    "autosave_or_save_prompt": "Save settings, autosave notice, storage device, or overwrite save prompt.",
    "sign_in_or_online_prompt": "Xbox Live sign-in, EA servers, terms/agreement, or online connection prompt.",
    "main_menu": "Main menu showing options like Hit the Streets, World Tour, My Squad, Customize, Online.",
    "hit_the_streets_menu": "Hit the Streets submenu showing Quick Match, Custom Match, Five-a-Side, Panna, Futsal, Last Man Standing.",
    "select_sides": "Select Sides screen where player controllers move left (home/red) or right (away/blue).",
    "select_teams": "Select Teams / kit selection screen showing club crests and team names.",
    "match_settings": "Match settings / venue / half length / ready-to-play pre-match screen.",
    "loading_or_transition": "Loading screen, black transition, intro cutscene, stadium flyover, or squad walkout.",
    "active_gameplay": "Live 5v5 street football gameplay on the pitch with players, ball, and scoreboard HUD.",
    "match_menu": "Halftime menu, pause menu, or full-time / end-of-regulation match menu (Resume Match, Restart Match, Match Stats).",
    "other": "Any screen not matching the above categories.",
}


def load_api_key(api_key=None, api_key_file=None):
    """Load Gemini API key from explicit arg, file path, or environment without logging."""
    if api_key:
        val = str(api_key).strip()
        if val:
            return val
    if api_key_file:
        p = Path(api_key_file)
        if p.exists():
            val = p.read_text(encoding="utf-8").strip()
            if val:
                return val
    for env_name in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
        val = os.environ.get(env_name, "").strip()
        if val:
            return val
    return None


def encode_frame_jpeg_b64(image_path, width=DEFAULT_JPEG_WIDTH,
                          height=DEFAULT_JPEG_HEIGHT, quality=DEFAULT_JPEG_QUALITY):
    """Downscale PNG/PPM/JPEG to compact JPEG via macOS `sips` and return (b64_str, byte_size)."""
    src = Path(image_path)
    if not src.exists():
        raise FileNotFoundError(f"Frame not found: {src}")
    with tempfile.TemporaryDirectory() as td:
        dst = Path(td) / "frame.jpg"
        subprocess.run(
            ["sips", "-s", "format", "jpeg", "-s", "formatOptions", str(int(quality)),
             "-z", str(int(height)), str(int(width)), str(src), "--out", str(dst)],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        raw = dst.read_bytes()
    return base64.b64encode(raw).decode("ascii"), len(raw)


def build_frame_questions(extra_questions=None):
    """Build standard Ramp-style typed decision questions for a game frame."""
    questions = {
        "screen_state": {
            "type": "choice",
            "instructions": "Which FIFA Street screen is currently shown?",
            "criteria": dict(SCREEN_CRITERIA),
        },
        "rendering_clean": {
            "type": "noul",
            "instructions": (
                "Is the game frame cleanly rendered with recognizable graphics/UI and "
                "NO black screen, heavy corruption, neon artifacts, or broken geometry?"
            ),
        },
        "save_or_signin_present": {
            "type": "noul",
            "instructions": (
                "Does this screen ask to save settings, pick storage, sign in to Xbox Live, "
                "accept legal agreements, or connect online?"
            ),
        },
    }
    if extra_questions:
        questions.update(extra_questions)
    return questions


class DecisionVisionClient:
    """Persistent keepalive HTTPS client for Google Decisions API (vision + text)."""

    def __init__(self, api_key=None, api_key_file=None, model=DEFAULT_MODEL,
                 timeout_s=12.0, mock_fn=None):
        self.model = model
        self.timeout_s = float(timeout_s)
        self.mock_fn = mock_fn
        self._api_key = None if mock_fn is not None else load_api_key(api_key, api_key_file)
        self._conn = None
        self.calls = 0
        self.total_input_tokens = 0
        self.latencies_ms = []

    def close(self):
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def _ensure_conn(self):
        if self._conn is None:
            self._conn = http.client.HTTPSConnection(API_HOST, timeout=self.timeout_s)
        return self._conn

    def decide(self, input_payload, questions):
        """Send one Decisions API call and return structured dict with answers, usage, rtt_ms."""
        if self.mock_fn is not None:
            t0 = time.perf_counter()
            res = self.mock_fn(input_payload, questions)
            rtt_ms = (time.perf_counter() - t0) * 1000.0
            self.calls += 1
            self.latencies_ms.append(rtt_ms)
            self.total_input_tokens += int(res.get("usage", {}).get("total_input_tokens", 0))
            return {"ok": True, "rtt_ms": round(rtt_ms, 2), **res}

        if not self._api_key:
            return {"ok": False, "error": "missing_api_key", "rtt_ms": 0.0}

        body = json.dumps({
            "model": self.model,
            "input": input_payload,
            "questions": questions,
        }, separators=(",", ":")).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": self._api_key,
        }

        last_err = None
        for attempt in range(2):
            t0 = time.perf_counter()
            try:
                conn = self._ensure_conn()
                conn.request("POST", API_PATH, body=body, headers=headers)
                resp = conn.getresponse()
                raw = resp.read().decode("utf-8", errors="replace")
                rtt_ms = (time.perf_counter() - t0) * 1000.0
                if resp.status != 200:
                    return {
                        "ok": False,
                        "status": resp.status,
                        "error": raw[:300],
                        "rtt_ms": round(rtt_ms, 2),
                    }
                parsed = json.loads(raw)
                usage = parsed.get("usage", {})
                self.calls += 1
                self.latencies_ms.append(rtt_ms)
                self.total_input_tokens += int(usage.get("total_input_tokens", 0))
                return {
                    "ok": True,
                    "rtt_ms": round(rtt_ms, 2),
                    "answers": parsed.get("answers", {}),
                    "usage": usage,
                }
            except (http.client.HTTPException, OSError) as exc:
                last_err = f"{type(exc).__name__}: {exc}"
                self.close()
                if attempt == 0:
                    continue
        return {"ok": False, "error": last_err or "request_failed", "rtt_ms": 0.0}

    def classify_frame(self, image_path, context_note="", extra_questions=None):
        """Downscale image and classify screen state + visual rendering health."""
        b64, jpeg_bytes = encode_frame_jpeg_b64(image_path)
        prompt = "FIFA Street (Xbox 360) game frame."
        if context_note:
            prompt = f"{prompt} {context_note}"
        input_payload = [
            {"type": "text", "text": prompt},
            {"type": "image", "data": b64, "mime_type": "image/jpeg"},
        ]
        questions = build_frame_questions(extra_questions=extra_questions)
        res = self.decide(input_payload, questions)
        if not res.get("ok"):
            return res
        answers = res.get("answers", {})
        screen_ans = answers.get("screen_state", {})
        clean_ans = answers.get("rendering_clean", {})
        save_ans = answers.get("save_or_signin_present", {})
        return {
            "ok": True,
            "rtt_ms": res["rtt_ms"],
            "jpeg_bytes": jpeg_bytes,
            "input_tokens": int(res.get("usage", {}).get("total_input_tokens", 0)),
            "screen": screen_ans.get("choice", "other"),
            "screen_confidence": float(screen_ans.get("confidence", 0.0)),
            "rendering_clean": float(clean_ans.get("noul", 0.0)) >= 0.5,
            "rendering_clean_prob": float(clean_ans.get("noul", 0.0)),
            "save_or_signin": float(save_ans.get("noul", 0.0)) >= 0.5,
            "save_or_signin_prob": float(save_ans.get("noul", 0.0)),
            "answers": answers,
        }

    def summary(self):
        s = sorted(self.latencies_ms)
        return {
            "model": self.model,
            "calls": self.calls,
            "total_input_tokens": self.total_input_tokens,
            "estimated_usd": round(self.total_input_tokens * 0.10 / 1_000_000.0, 6),
            "rtt_p50_ms": round(s[len(s) // 2], 1) if s else 0.0,
            "rtt_max_ms": round(s[-1], 1) if s else 0.0,
        }
