"""Fail-closed parser for restreet-screen.swift JSON scoreboard output.
Returns status known/unknown; input is never authorized and human confirmation
is always required. Reads one response object from stdin as a JSON CLI.
"""
import json, math, re, sys
MIN_CONF = 0.80
SCORE_X, SCORE_Y = (0.385, 0.615), (0.84, 0.95)
HALF_X_TOL, HALF_Y, ROW_TOL = 0.08, (0.60, 0.90), 0.025
TEAM, DIGIT = re.compile(r"[A-Z]{3}\Z"), re.compile(r"(?:0|[1-9][0-9]?)\Z")
CLOCK = re.compile(r"(?:0|[1-9][0-9]?):[0-5][0-9]\Z")
PATTERNS, HALVES = (TEAM, DIGIT, CLOCK, DIGIT, TEAM), ("1ST HALF", "2ND HALF")
KEYS = ("x", "y", "width", "height")
BLOCKED = (
    "SIGN IN|SIGNIN|LOG IN|LOGIN|SIGN UP|EA ACCOUNT|XBOX ACCOUNT|CREATE ACCOUNT|ACCOUNT|PASSWORD|"
    "USERNAME|EMAIL|AGREEMENT|EULA|TERMS OF|PRIVACY|CONSENT|AGREE|ACCEPT|DECLINE|END USER LICENSE|"
    "ARE YOU SURE|DO YOU WANT TO|YES|NO|OVERWRITE|DELETE SAVE|QUIT GAME|EXIT GAME|PARENTAL|"
    "AGE VERIFICATION|ERROR|FAILED|DISCONNECTED|PURCHASE|BUY NOW|SUBSCRIBE|UPDATE REQUIRED|DOWNLOAD REQUIRED"
).split("|")
OTHER_CUES = (
    "PRESS START|AUTOSAVE|HIT THE STREETS|SELECT MATCH TYPE|SELECT SIDES|SELECT TEAM|"
    "TUTORIAL VIDEOS|MATCH SETUP|LOADING|RESUME MATCH|PAUSED"
).split("|")
def _unknown(reason):
    return {"ok": False, "status": "unknown", "scoreboard": None, "input_authorized": False,
            "human_confirmation_required": True, "reason": reason}
def _num(value):
    if isinstance(value, bool): return False
    return isinstance(value, int) or (isinstance(value, float) and math.isfinite(value))
def _norm(text):
    joined = "".join(c if c.isascii() and c.isalnum() else " " for c in text.upper())
    return " ".join(joined.split())
def _phrase(haystack, phrases): return any(" %s " % p in haystack for p in phrases)
def _read_item(raw):
    if (not isinstance(raw, dict) or set(raw) != {"text", "confidence", "bounds"}
            or not isinstance(raw["text"], str) or not raw["text"].strip()
            or not _num(raw["confidence"]) or not 0 <= raw["confidence"] <= 1):
        return None
    b = raw["bounds"]
    if not isinstance(b, dict) or set(b) != set(KEYS) or not all(_num(b[k]) for k in KEYS):
        return None
    x, y, w, h = (b[k] for k in KEYS)
    if (x < 0 or y < 0 or w <= 0 or h <= 0 or x > 1 or y > 1 or w > 1 or h > 1
            or x + w > 1.000001 or y + h > 1.000001):
        return None
    return {"text": raw["text"].strip(), "norm": " ".join(raw["text"].split()),
            "conf": raw["confidence"], "x": x, "y": y, "w": w, "h": h,
            "cx": x + w / 2, "cy": y + h / 2}
def parse_screen(payload):
    if not isinstance(payload, dict):
        return _unknown("invalid_payload")
    phase, closed = payload.get("phase_hint"), payload.get("fail_closed")
    if (payload.get("ok") is not True or payload.get("input_authorized") is not False
            or payload.get("error") is not None or phase not in ("gameplay", "unknown")
            or not isinstance(closed, bool) or closed != (phase == "unknown")):
        return _unknown("untrusted_payload")
    raw_items = payload.get("texts")
    if not isinstance(raw_items, list) or not raw_items:
        return _unknown("no_scoreboard" if raw_items == [] else "invalid_payload")
    items = [_read_item(raw) for raw in raw_items]
    if any(item is None for item in items):
        return _unknown("invalid_payload")
    raw_texts = [item["text"] for item in items]
    haystack = " " + " ".join(_norm(text) for text in raw_texts) + " "
    if any("?" in text for text in raw_texts) or _phrase(haystack, BLOCKED):
        return _unknown("blocked_prompt")
    if _phrase(haystack, OTHER_CUES):
        return _unknown("ambiguous_screen")
    halves = [item for item in items if item["norm"] in HALVES]
    if len(halves) > 1 or any(item["norm"] not in HALVES and
            re.search(r"(?i)\b(?:1st|2nd|half)\b", item["norm"]) for item in items):
        return _unknown("ambiguous_half")
    row = [item for item in items if item["norm"] not in HALVES
           and SCORE_X[0] <= item["cx"] <= SCORE_X[1] and SCORE_Y[0] <= item["cy"] <= SCORE_Y[1]]
    if not row:
        return _unknown("no_scoreboard")
    row.sort(key=lambda item: item["cx"])
    if any(item["conf"] < MIN_CONF for item in row + halves):
        return _unknown("low_confidence")
    if len(row) > 1 and any(
            right["cx"] - left["cx"] < 0.008 or right["x"] < left["x"] + left["w"] - 0.004
            for left, right in zip(row, row[1:])):
        return _unknown("geometry")
    if (max(item["cy"] for item in row) - min(item["cy"] for item in row) > ROW_TOL
            or max(item["y"] for item in row) - min(item["y"] for item in row) > ROW_TOL):
        return _unknown("geometry")
    left, right = min(item["x"] for item in row), max(item["x"] + item["w"] for item in row)
    if abs((left + right) / 2 - 0.5) > 0.05 or not 0.08 <= right - left <= 0.28:
        return _unknown("geometry")
    tokens = [(part, item) for item in row for part in item["text"].split()]
    if len(tokens) != len(PATTERNS) or any(
            not pattern.fullmatch(text) for (text, _), pattern in zip(tokens, PATTERNS)):
        return _unknown("invalid_scoreboard")
    half = None
    if halves:
        item = halves[0]
        if (abs(item["cx"] - 0.5) > HALF_X_TOL
                or not HALF_Y[0] <= item["cy"] <= min(HALF_Y[1], row[0]["cy"] - 0.02)):
            return _unknown("geometry")
        half = item["norm"]
    values = [text for text, _ in tokens]
    return {"ok": True, "status": "known", "input_authorized": False,
            "human_confirmation_required": True, "reason": "ok",
            "scoreboard": {"left_team": values[0], "left_score": int(values[1]), "clock": values[2],
                           "right_score": int(values[3]), "right_team": values[4], "half": half}}
def main():
    try:
        result = parse_screen(json.load(sys.stdin))
    except (ValueError, UnicodeDecodeError, RecursionError):
        result = _unknown("invalid_json")
    print(json.dumps(result, sort_keys=True))
    return 0 if result["ok"] else 1

if __name__ == "__main__": sys.exit(main())
