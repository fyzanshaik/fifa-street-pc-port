#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OUT="${ROOT}/build/macos/restreet-screen"
BIN="${OUT}/restreet-screen"
mkdir -p "${OUT}"
xcrun swiftc -O -o "${BIN}" "${ROOT}/scripts/restreet-screen.swift"

cat > "${OUT}/fixture.swift" <<'SWIFT'
import Foundation
import CoreGraphics
import CoreText
import ImageIO
let args = CommandLine.arguments
guard args.count >= 2 else { exit(2) }
let width = 1280, height = 720
guard let ctx = CGContext(data: nil, width: width, height: height, bitsPerComponent: 8, bytesPerRow: 0,
                          space: CGColorSpaceCreateDeviceRGB(),
                          bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue) else { exit(2) }
ctx.setFillColor(CGColor(gray: 0.03, alpha: 1))
ctx.fill(CGRect(x: 0, y: 0, width: width, height: height))
let options = Array(args.dropFirst(2))
let sameLine = options.contains("--same-line")
let compact = options.contains("--compact")
let labels = options.filter { !$0.hasPrefix("--") }
let font = CTFontCreateWithName("Helvetica-Bold" as CFString, compact ? 40 : 64, nil)
let attrs: [NSAttributedString.Key: Any] = [
    NSAttributedString.Key(kCTFontAttributeName as String): font,
    NSAttributedString.Key(kCTForegroundColorAttributeName as String): CGColor(gray: 1, alpha: 1)
]
for (index, text) in labels.enumerated() {
    let line = CTLineCreateWithAttributedString(NSAttributedString(string: text, attributes: attrs))
    var ascent: CGFloat = 0, descent: CGFloat = 0, leading: CGFloat = 0
    let lineWidth = CGFloat(CTLineGetTypographicBounds(line, &ascent, &descent, &leading))
    let x: CGFloat
    let y: CGFloat
    if sameLine {
        let slot = CGFloat(width) / CGFloat(labels.count)
        x = slot * (CGFloat(index) + 0.5) - lineWidth / 2
        y = 550
    } else if compact {
        let top: CGFloat = 630
        let bottom: CGFloat = 70
        let spacing = labels.count > 1 ? min(110, (top - bottom) / CGFloat(labels.count - 1)) : 0
        x = (CGFloat(width) - lineWidth) / 2
        y = top - CGFloat(index) * spacing
    } else {
        x = (CGFloat(width) - lineWidth) / 2
        y = 550 - CGFloat(index) * 120
    }
    ctx.textPosition = CGPoint(x: x, y: y)
    CTLineDraw(line, ctx)
}
guard let image = ctx.makeImage(),
      let destination = CGImageDestinationCreateWithURL(URL(fileURLWithPath: args[1]) as CFURL,
                                                        "public.png" as CFString, 1, nil) else { exit(2) }
CGImageDestinationAddImage(destination, image, nil)
guard CGImageDestinationFinalize(destination) else { exit(2) }
SWIFT
xcrun swiftc -O -o "${OUT}/fixture" "${OUT}/fixture.swift"
FX="${OUT}"
"${OUT}/fixture" "${FX}/title.png" "PRESS START"
"${OUT}/fixture" "${FX}/autosave.png" "AUTOSAVE INFORMATION"
"${OUT}/fixture" "${FX}/main_menu.png" "HIT THE STREETS"
"${OUT}/fixture" "${FX}/match_type.png" "SELECT MATCH TYPE"
"${OUT}/fixture" "${FX}/select_sides.png" "SELECT SIDES"
"${OUT}/fixture" "${FX}/select_team.png" "SELECT TEAM"
"${OUT}/fixture" "${FX}/tutorial_videos.png" "TUTORIAL VIDEOS"
"${OUT}/fixture" "${FX}/match_setup.png" "MATCH SETUP"
"${OUT}/fixture" "${FX}/loading.png" "LOADING"
"${OUT}/fixture" "${FX}/first_half.png" "1ST HALF"
"${OUT}/fixture" "${FX}/second_half.png" "2ND HALF"
"${OUT}/fixture" "${FX}/pause.png" "RESUME MATCH"
"${OUT}/fixture" "${FX}/pause_split.png" "--compact" "RESUME" "INSTANT" "REPLAY" "MATCH" "TIMED MATCH"
"${OUT}/fixture" "${FX}/pause_split_quit.png" "--compact" "RESUME" "INSTANT" "REPLAY" "MATCH" "TIMED MATCH" "QUIT TO" "MATCH SETUP"
"${OUT}/fixture" "${FX}/post_match.png" "--compact" "CHICAGO" "HIGHLIGHTS" "AWAY" "RESTART" "MATCH" "QUIT TO" "MATCH SETUP" "TIMED MATCH" "0:00" "0-1"
"${OUT}/fixture" "${FX}/post_match_partial.png" "--compact" "HIGHLIGHTS" "RESTART" "QUIT TO" "MATCH SETUP" "TIMED MATCH"
"${OUT}/fixture" "${FX}/quit_to_match_setup.png" "QUIT TO" "MATCH SETUP"
"${OUT}/fixture" "${FX}/post_match_signin.png" "--compact" "HIGHLIGHTS" "RESTART" "MATCH" "QUIT TO" "MATCH SETUP" "TIMED MATCH" "0:00" "0-1" "SIGN IN"
"${OUT}/fixture" "${FX}/split_title.png" "--same-line" "PRESS" "START"
"${OUT}/fixture" "${FX}/ambiguous.png" "PRESS START" "RESUME MATCH"
"${OUT}/fixture" "${FX}/ambiguous_split_pause.png" "--compact" "PRESS START" "RESUME" "INSTANT" "REPLAY" "MATCH" "TIMED MATCH"
"${OUT}/fixture" "${FX}/signin.png" "PRESS START" "SIGN IN"
"${OUT}/fixture" "${FX}/agreement.png" "PRESS START" "USER AGREEMENT"
"${OUT}/fixture" "${FX}/accept.png" "PRESS START" "ACCEPT"
"${OUT}/fixture" "${FX}/prompt.png" "PRESS START" "ARE YOU SURE?"
"${OUT}/fixture" "${FX}/blank.png"

python3 - "${BIN}" "${FX}" <<'PY'
import json
import subprocess
import sys
from pathlib import Path
binary, fx = sys.argv[1], Path(sys.argv[2])
cases = {
    "title.png": ("PRESS START", "title", False),
    "autosave.png": ("AUTOSAVE INFORMATION", "autosave", False),
    "main_menu.png": ("HIT THE STREETS", "main_menu", False),
    "match_type.png": ("SELECT MATCH TYPE", "match_type", False),
    "select_sides.png": ("SELECT SIDES", "select_sides", False),
    "select_team.png": ("SELECT TEAM", "select_team", False),
    "tutorial_videos.png": ("TUTORIAL VIDEOS", "tutorial_videos", False),
    "match_setup.png": ("MATCH SETUP", "match_setup", False),
    "loading.png": ("LOADING", "loading", False),
    "first_half.png": ("1ST HALF", "gameplay", False),
    "second_half.png": ("2ND HALF", "gameplay", False),
    "pause.png": ("RESUME MATCH", "pause", False),
    "pause_split.png": ("RESUME", "pause", False),
    "pause_split_quit.png": ("RESUME", "pause", False),
    "post_match.png": ("HIGHLIGHTS", "post_match", False),
    "post_match_partial.png": ("HIGHLIGHTS", "unknown", True),
    "quit_to_match_setup.png": ("MATCH SETUP", "unknown", True),
    "post_match_signin.png": ("HIGHLIGHTS", "unknown", True),
    "split_title.png": ("PRESS", "title", False),
    "ambiguous.png": (None, "unknown", True),
    "ambiguous_split_pause.png": ("PRESS START", "unknown", True),
    "signin.png": (None, "unknown", True),
    "agreement.png": (None, "unknown", True),
    "accept.png": (None, "unknown", True),
    "prompt.png": (None, "unknown", True),
}
def run(*args):
    result = subprocess.run([binary, *map(str, args)], capture_output=True, text=True)
    assert result.stdout.endswith("\n") and result.stdout.count("\n") == 1, result.stdout
    assert result.stdout == result.stdout.strip() + "\n"
    return result.returncode, json.loads(result.stdout)
for name, (expected, phase, closed) in cases.items():
    code, payload = run(fx / name)
    assert code == 0 and payload["ok"] is True, (name, code, payload)
    assert set(payload) == {"ok", "texts", "phase_hint", "fail_closed", "input_authorized"}, (name, payload)
    assert payload["phase_hint"] == phase and payload["fail_closed"] is closed, (name, payload)
    assert payload["input_authorized"] is False, (name, payload)
    texts = payload["texts"]
    if expected:
        assert any(expected in item["text"].upper() for item in texts), (name, texts)
    for item in texts:
        assert 0 <= item["confidence"] <= 1, (name, item)
        bounds = item["bounds"]
        assert set(bounds) == {"x", "y", "width", "height"}, (name, bounds)
        assert all(0 <= bounds[key] <= 1 for key in bounds), (name, bounds)
        assert bounds["x"] + bounds["width"] <= 1.0001, (name, bounds)
        assert bounds["y"] + bounds["height"] <= 1.0001, (name, bounds)
code, payload = run(fx / "blank.png")
assert code == 0 and payload["ok"] is True and payload["texts"] == [], payload
assert payload["phase_hint"] == "unknown" and payload["fail_closed"] is True, payload
assert payload["input_authorized"] is False, payload
(fx / "malformed.png").write_text("not a png\n")
(fx / "empty.png").write_bytes(b"")
for args in [(fx / "malformed.png",), (fx / "empty.png",), (fx / "missing.png",), (fx,), (), (fx / "title.png", "extra")]:
    result = subprocess.run([binary, *map(str, args)], capture_output=True, text=True)
    assert result.returncode != 0 and result.stdout.count("\n") == 1, (args, result.stdout)
    payload = json.loads(result.stdout)
    assert set(payload) == {"ok", "error", "texts", "phase_hint", "fail_closed", "input_authorized"}, (args, payload)
    assert payload["ok"] is False and payload["texts"] == [], (args, payload)
    assert payload["phase_hint"] == "unknown" and payload["fail_closed"] is True, (args, payload)
    assert payload["input_authorized"] is False, (args, payload)
print(f"restreet-screen: {len(cases) + 7} offline checks passed")
PY
