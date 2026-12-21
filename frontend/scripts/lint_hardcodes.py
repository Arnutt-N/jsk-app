from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

GATE_NAME = "lint-hardcodes"
FRONTEND_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_BASELINE = Path(__file__).resolve().parent / "gates-baseline.json"
HEX_RE = re.compile(r"#[0-9a-fA-F]{3,8}\b")
BLOCK_COMMENT_RE = re.compile(r"/\*[\s\S]*?\*/")
LINE_COMMENT_RE = re.compile(r"(^|[^:])//.*$", re.MULTILINE)
SVG_DATA_URI_RE = re.compile(r"data:image/svg\+xml[^\"'`]*", re.IGNORECASE)


def _iter_source_files(target: Path | None) -> list[Path]:
    if target is not None:
        return [target] if target.is_file() else [
            p for p in sorted(target.rglob("*"))
            if p.suffix in {".ts", ".tsx"} and "__tests__" not in p.parts and ".test." not in p.name
        ]
    files: list[Path] = []
    for base in ("app", "components"):
        root = FRONTEND_ROOT / base
        if not root.exists():
            continue
        files.extend(
            p for p in sorted(root.rglob("*"))
            if p.suffix in {".ts", ".tsx"} and "__tests__" not in p.parts and ".test." not in p.name
        )
    return files


def _rel_key(path: Path) -> str:
    try:
        return path.resolve().relative_to(FRONTEND_ROOT).as_posix()
    except ValueError:
        return path.as_posix()


def scan(target: Path | None = None) -> dict[str, int]:
    counts: dict[str, int] = {}
    for file_path in _iter_source_files(target):
        raw = file_path.read_text(encoding="utf-8", errors="ignore")
        cleaned = BLOCK_COMMENT_RE.sub("", raw)
        cleaned = LINE_COMMENT_RE.sub(r"\1", cleaned)
        cleaned = SVG_DATA_URI_RE.sub("", cleaned)
        matches = HEX_RE.findall(cleaned)
        if matches:
            counts[_rel_key(file_path)] = len(matches)
    return counts


def _evaluate(counts: dict[str, int], *, strict: bool, baseline_path: Path) -> list[str]:
    if strict:
        return [f"{k}: {v} raw hex value(s)" for k, v in sorted(counts.items())]
    baseline_data = json.loads(baseline_path.read_text(encoding="utf-8"))
    allowed = baseline_data.get(GATE_NAME, {})
    violations: list[str] = []
    for rel, count in sorted(counts.items()):
        limit = int(allowed.get(rel, 0))
        if count > limit:
            violations.append(f"{rel}: {count} (baseline {limit})")
    return violations


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Lint raw hex color literals in app/ and components/.")
    parser.add_argument("--strict", action="store_true")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--target", type=Path)
    parser.add_argument("--baseline", type=Path, default=DEFAULT_BASELINE)
    args = parser.parse_args(argv)

    counts = scan(args.target)
    if args.json:
        print(json.dumps({"gate": GATE_NAME, "files": counts, "total": sum(counts.values())}))
        return 0

    violations = _evaluate(counts, strict=args.strict, baseline_path=args.baseline)
    if violations:
        print(f"[FAIL] {GATE_NAME}: {len(violations)} regression(s)")
        for item in violations:
            print(f"  - {item}")
        return 1
    mode = "strict" if args.strict else "baseline"
    print(f"[PASS] {GATE_NAME} ({mode}, total={sum(counts.values())})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
