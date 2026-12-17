#!/usr/bin/env python3
"""Synthetic offline tests for restreet_env.scoreboard; no game or real data."""
import copy, json, subprocess, sys
from pathlib import Path
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from restreet_env.scoreboard import parse_screen
FAILS = []
XS, WS = (0.41, 0.458, 0.48, 0.531, 0.552), (0.035, 0.012, 0.042, 0.012, 0.038)
BASE = {"left_team": "CHI", "left_score": 0, "clock": "0:48", "right_score": 0,
        "right_team": "CHV", "half": None}
def item(t, x, w, y=0.88, h=0.03, c=0.95):
    return {"text": t, "confidence": c, "bounds": {"x": x, "y": y, "width": w, "height": h}}
def payload(ts, phase="unknown", closed=True):
    return {"ok": True, "texts": ts, "phase_hint": phase, "fail_closed": closed,
            "input_authorized": False}
def board(labels=("CHI", "0", "0:48", "0", "CHV"), half=None):
    ts = [item(t, x, w) for t, x, w in zip(labels, XS, WS)]
    if half: ts.append(item(half, 0.465, 0.07, 0.80, 0.025))
    return payload(ts, "gameplay" if half else "unknown", not half)
def edited(mutate, labels=("CHI", "0", "0:48", "0", "CHV"), half=None):
    data = board(labels, half); mutate(data); return data
def expect(name, data, known=True, expected=BASE):
    r = parse_screen(data)
    state_ok = (r.get("status") == "known" and r.get("scoreboard") == expected if known else
                r.get("status") == "unknown" and r.get("scoreboard") is None)
    good = (r.get("ok") is known and state_ok and r.get("input_authorized") is False
            and r.get("human_confirmation_required") is True)
    if not good: FAILS.append(name); print("FAIL", name, r)
def ok(name, data, expected=BASE): expect(name, data, True, expected)
def bad(name, data): expect(name, data, False)
for half in (None, "1ST HALF", "2ND HALF"):
    ok("valid-" + str(half), board(half=half), dict(BASE, half=half))
ok("shuffled", edited(lambda d: d["texts"].reverse()))
ok("combined", payload([item("CHI 0 0:48 0 CHV", 0.41, 0.18)]))
for name, extra in [("far-unrelated", item("WELCOME", 0.05, 0.08, y=0.10)),
                    ("extra-crest", item("C", 0.3659, 0.012))]:
    ok(name, edited(lambda d, e=extra: d["texts"].append(e)))
bad("unrelated-only", payload([item("WELCOME", 0.45, 0.1)]))
bad("low-confidence", edited(lambda d: d["texts"][2].update(confidence=0.79)))
bad("low-half-confidence", edited(lambda d: d["texts"][-1].update(confidence=0.79), half="1ST HALF"))
bad("huge-int", edited(lambda d: d["texts"][0]["bounds"].update(x=10 ** 500)))
for labels in [t.split() for t in (
        "chi 0 0:48 0 CHV", "CH 0 0:48 0 CHV", "CHI -1 0:48 0 CHV", "CHI 00 0:48 0 CHV",
        "CHI 100 0:48 0 CHV", "CHI 0 0:60 0 CHV", "CHI 0 0:4 0 CHV",
        "CHI 0 00:48 0 CHV", "CHI 0 0:48 0 CHV4")]:
    bad("invalid-token-" + "-".join(labels), board(labels))
for name, mutate in [
    ("bool-confidence", lambda d: d["texts"][0].update(confidence=True)),
    ("zero-width", lambda d: d["texts"][0]["bounds"].update(width=0)),
    ("outside-bounds", lambda d: d["texts"][0]["bounds"].update(x=0.9)),
    ("missing-bound", lambda d: d["texts"][0]["bounds"].pop("height")),
    ("wrong-row", lambda d: [t["bounds"].update(y=0.2) for t in d["texts"]]),
    ("uneven-baseline", lambda d: d["texts"][0]["bounds"].update(y=0.84)),
    ("off-center", lambda d: [t["bounds"].update(x=t["bounds"]["x"] - 0.2) for t in d["texts"]]),
    ("duplicate", lambda d: d["texts"].append(copy.deepcopy(d["texts"][0]))),
    ("extra-in-row", lambda d: d["texts"].append(item("EXTRA", 0.44, 0.02))),
    ("blocked-signin", lambda d: d["texts"].append(item("SIGN IN", 0.1, 0.1, y=0.5))),
    ("blocked-question", lambda d: d["texts"].append(item("ARE YOU SURE?", 0.1, 0.2, y=0.5))),
    ("ambiguous-menu", lambda d: d["texts"].append(item("RESUME MATCH", 0.1, 0.2, y=0.5))),
    ("ok-false", lambda d: d.update(ok=False)),
    ("authorized", lambda d: d.update(input_authorized=True)),
    ("phase-pause", lambda d: d.update(phase_hint="pause")),
    ("error", lambda d: d.update(error="failed")),
    ("inconsistent-closed", lambda d: d.update(phase_hint="gameplay")),
    ("no-texts", lambda d: d.update(texts=[])),
]:
    bad(name, edited(mutate))
bad("array-payload", [])
for name, half, mutate in [
    ("duplicate-half", "1ST HALF", lambda d: d["texts"].append(item("1ST HALF", 0.465, 0.07, 0.80, 0.025))),
    ("both-halves", "1ST HALF", lambda d: d["texts"].append(item("2ND HALF", 0.465, 0.07, 0.80, 0.025))),
    ("malformed-half", None, lambda d: d["texts"].append(item("1ST HALF!", 0.465, 0.07, 0.80, 0.025))),
    ("half-same-row", "1ST HALF", lambda d: d["texts"][-1]["bounds"].update(y=0.88)),
    ("half-off-center", "1ST HALF", lambda d: d["texts"][-1]["bounds"].update(x=0.20)),
]:
    bad(name, edited(mutate, half=half))
script = Path(HERE, "restreet_env", "scoreboard.py")
for raw, code, status in [(json.dumps(board(half="1ST HALF")), 0, "known"), ("{not json", 1, "unknown")]:
    p = subprocess.run([sys.executable, str(script)], input=raw, capture_output=True, text=True)
    out = json.loads(p.stdout) if p.stdout.count("\n") == 1 else {}
    if not (p.returncode == code and out.get("status") == status
            and out.get("input_authorized") is False and out.get("human_confirmation_required") is True):
        FAILS.append("cli-" + status); print("FAIL cli", p.returncode, p.stdout)
if FAILS: sys.exit(1)
print("restreet-scoreboard: synthetic checks passed")
