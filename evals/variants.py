#!/usr/bin/env python3
"""Named skill variants: a pinned base ref plus whole-section replacements.

A factor (say `delegation`) has levels; a level lists the Markdown sections it
replaces. A variant is a base ref plus one level per factor. Every section no
level names is byte-identical across variants, which is what lets a difference
in results be attributed to the factor. Definitions: variant_defs/variants.json.

    python3 evals/variants.py list
    python3 evals/variants.py diff adaptive-reviews          # against its own base ref
    python3 evals/variants.py diff fully-adaptive outcome-oriented
    python3 evals/variants.py export self-review /tmp/ks
"""
from __future__ import annotations

import argparse
import difflib
import hashlib
import io
import json
import re
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFS_DIR = Path(__file__).resolve().parent / "variant_defs"
PLUGIN = "plugins/ks"


class VariantError(ValueError):
    pass


# ------------------------------------------------------------------ markdown sections

def headings(text: str) -> list[tuple[int, int, str]]:
    """(line index, level, heading line) for each ATX heading outside code fences."""
    found, fence = [], None
    for i, line in enumerate(text.splitlines()):
        m = re.match(r"\s*(`{3,}|~{3,})", line)
        if m:
            if fence is None:
                fence = m[1]
            elif m[1][0] == fence[0] and len(m[1]) >= len(fence):
                fence = None
            continue
        h = re.match(r"(#{1,6})\s+\S", line)
        if h and fence is None:
            found.append((i, len(h[1]), line.strip()))
    return found


def replace_section(text: str, heading: str, new: str) -> str:
    """Replace `heading` and everything under it, up to the next heading of the same or a higher level."""
    hs = headings(text)
    hits = [h for h in hs if h[2] == heading]
    if len(hits) != 1:
        raise VariantError(f"expected exactly one section {heading!r}, found {len(hits)}")
    start, level, _ = hits[0]
    if new.splitlines()[0].strip() != heading:
        raise VariantError(f"replacement for {heading!r} must start with the same heading")
    lines = text.splitlines(keepends=True)
    end = next((i for i, lv, _ in hs if i > start and lv <= level), len(lines))
    tail = "\n" if end < len(lines) else ""
    return "".join(lines[:start]) + new.strip("\n") + "\n" + tail + "".join(lines[end:])


# ------------------------------------------------------------------ definitions

def load_defs(defs_dir: Path = DEFS_DIR) -> dict:
    return json.loads((defs_dir / "variants.json").read_text())


def replacements(defs: dict, name: str) -> list[dict]:
    """The section replacements variant `name` applies; two factors may not claim one section."""
    v = defs["variants"].get(name)
    if v is None:
        raise VariantError(f"unknown variant {name!r}; defined: {', '.join(defs['variants'])}")
    out, owner = [], {}
    for factor, level in v.get("levels", {}).items():
        try:
            spec = defs["factors"][factor]["levels"][level]
        except KeyError:
            raise VariantError(f"variant {name!r}: no level {level!r} of factor {factor!r}") from None
        for rep in spec.get("sections", []):
            key = (rep["file"], rep["heading"])
            if key in owner:
                raise VariantError(f"variant {name!r}: factors {owner[key]!r} and {factor!r} both replace {key}")
            owner[key] = factor
            out.append(rep)
    return out


def export_ref(ref: str, dest: Path) -> Path:
    r = subprocess.run(["git", "-C", str(REPO_ROOT), "archive", "--format=tar", ref, PLUGIN], capture_output=True)
    if r.returncode:
        raise VariantError(f"cannot export {PLUGIN} at {ref}: {r.stderr.decode().strip()} "
                           "(a shallow clone needs `git fetch --unshallow`)")
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(r.stdout)) as tf:
        tf.extractall(dest, filter="data")
    return dest / PLUGIN


def materialize_named(name: str, dest: Path, defs: dict | None = None, defs_dir: Path = DEFS_DIR) -> Path:
    defs = defs or load_defs(defs_dir)
    reps = replacements(defs, name)  # validate before touching disk
    out = export_ref(defs["variants"][name]["ref"], dest)
    for rep in reps:
        target = out / rep["file"]
        target.write_text(replace_section(target.read_text(), rep["heading"], (defs_dir / rep["with"]).read_text()))
    return out


def tree_hash(root: Path) -> str:
    """Content hash of a materialized plugin, so a report names exactly what ran."""
    h = hashlib.sha256()
    for p in sorted(x for x in root.rglob("*") if x.is_file() and "__pycache__" not in x.parts):
        h.update(str(p.relative_to(root)).encode() + b"\0" + p.read_bytes() + b"\0")
    return h.hexdigest()[:12]


def materialize(spec: str, dest: Path) -> dict:
    """`name` (from variants.json), `label=<name>`, `label=<git ref>` or `label=<plugin dir>`."""
    label, _, source = spec.partition("=")
    source = source or label
    defs = load_defs()
    info = {"label": label, "source": source}
    if source in defs["variants"]:
        path = materialize_named(source, dest, defs)
        info |= {"kind": "named", "definition": defs["variants"][source],
                 "sections_replaced": [f'{r["file"]} → {r["heading"]}' for r in replacements(defs, source)]}
    elif Path(source).expanduser().is_dir():
        # Snapshot it, so editing the working copy mid-run can't change later runs.
        path = dest / PLUGIN
        shutil.copytree(Path(source).expanduser(), path)
        info["kind"] = "directory"
    else:
        path = export_ref(source, dest)
        info["kind"] = "ref"
        info["commit"] = subprocess.run(["git", "-C", str(REPO_ROOT), "rev-parse", source + "^{commit}"],
                                        capture_output=True, text=True).stdout.strip()
    return info | {"plugin_dir": str(path), "content_hash": tree_hash(path)}


# ------------------------------------------------------------------ inspection

def diff_dirs(a: Path, b: Path, la: str, lb: str) -> str:
    names = sorted({str(p.relative_to(r)) for r in (a, b) for p in r.rglob("*") if p.is_file()})
    out = []
    for n in names:
        x, y = (((r / n).read_text().splitlines(keepends=True) if (r / n).exists() else []) for r in (a, b))
        out += difflib.unified_diff(x, y, f"{la}/{n}", f"{lb}/{n}")
    return "".join(out)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    d = sub.add_parser("diff")
    d.add_argument("name")
    d.add_argument("against", nargs="?", help="another variant (default: this variant's unmodified base ref)")
    e = sub.add_parser("export")
    e.add_argument("name")
    e.add_argument("dest")
    args = ap.parse_args()
    defs = load_defs()
    if args.cmd == "list":
        for n, v in defs["variants"].items():
            print(f"{n}\n  ref {v['ref'][:12]}  levels {v.get('levels') or '-'}\n  {v['description']}")
            for r in replacements(defs, n):
                print(f"  replaces {r['file']} → {r['heading']}")
    elif args.cmd == "export":
        print(materialize_named(args.name, Path(args.dest), defs))
    else:
        with tempfile.TemporaryDirectory() as t:
            t = Path(t)
            new = materialize_named(args.name, t / "new", defs)
            old = (materialize_named(args.against, t / "old", defs) if args.against
                   else export_ref(defs["variants"][args.name]["ref"], t / "old"))
            print(diff_dirs(old, new, args.against or "base", args.name), end="")


if __name__ == "__main__":
    try:
        main()
    except VariantError as err:
        raise SystemExit(f"error: {err}")
