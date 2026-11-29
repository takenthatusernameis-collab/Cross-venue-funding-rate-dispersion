#!/usr/bin/env python3
"""Offline conformance check for research-state artifact integrity.

Verifies that every path listed under output_artifacts in the committed run
manifests exists on disk and that its sha256 matches the recorded digest.
Standard library only; no network calls; no economic result.
"""
import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

MANIFESTS = [
    ROOT / "research_state" / "run_manifest.json",
    ROOT / "research_state" / "exploratory_run_manifest_2026-10-24.json",
    ROOT / "research_state" / "exploratory_run_manifest_2026-10-25.json",
    ROOT / "research_state" / "exploratory_run_manifest_2026-10-27.json",
    ROOT / "research_state" / "exploratory_run_manifest_2026-11-21.json",
    ROOT / "research_state" / "exploratory_run_manifest_2026-11-22.json",
    ROOT / "research_state" / "exploratory_run_manifest_2026-11-29.json",
]


def sha256_file(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def validate_manifest_artifacts(manifest_paths, root):
    """Return list of error messages (empty means pass)."""
    errors = []
    for mf in manifest_paths:
        mf = Path(mf)
        if not mf.is_file():
            errors.append(f"manifest missing: {mf}")
            continue
        try:
            data = json.loads(mf.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as e:
            errors.append(f"{mf}: {e}")
            continue
        artifacts = data.get("output_artifacts", [])
        if not isinstance(artifacts, list):
            errors.append(f"{mf}: output_artifacts not a list")
            continue
        for art in artifacts:
            if not isinstance(art, dict):
                errors.append(f"{mf}: artifact not an object")
                continue
            rel = art.get("path")
            digest = art.get("sha256")
            if not isinstance(rel, str) or not rel:
                errors.append(f"{mf}: artifact missing path")
                continue
            if not isinstance(digest, str) or len(digest) != 64:
                errors.append(f"{mf}: artifact bad sha256: {rel}")
                continue
            target = Path(root) / rel
            if not target.is_file():
                errors.append(f"{mf}: artifact file missing: {rel}")
                continue
            actual = sha256_file(target)
            if actual != digest:
                errors.append(f"{mf}: sha256 mismatch: {rel}")
            else:
                pass
        ref_probe = data.get("reference_probe")
        ref_sha = data.get("reference_probe_sha256")
        if ref_probe is not None:
            if not isinstance(ref_probe, str):
                errors.append(f"{mf}: reference_probe must be a string")
            else:
                candidates = [
                    Path(root) / ref_probe,
                    Path(root) / "research_state" / ref_probe,
                ]
                ref_path = next((c for c in candidates if c.is_file()), None)
                if ref_path is None:
                    errors.append(f"{mf}: reference_probe file missing: {ref_probe}")
                elif ref_sha is not None:
                    if not isinstance(ref_sha, str) or len(ref_sha) != 64:
                        errors.append(f"{mf}: reference_probe_sha256 must be 64-hex: {ref_probe}")
                    else:
                        actual_ref = sha256_file(ref_path)
                        if actual_ref != ref_sha:
                            errors.append(f"{mf}: reference_probe_sha256 mismatch: {ref_probe}")
        elif ref_sha is not None:
            errors.append(f"{mf}: reference_probe_sha256 present without reference_probe")
        parent = data.get("parent_exploratory_manifest")
        parent_sha = data.get("parent_exploratory_manifest_sha256")
        if parent is not None:
            if not isinstance(parent, str):
                errors.append(f"{mf}: parent_exploratory_manifest must be a string")
            else:
                candidates = [
                    Path(root) / parent,
                    Path(root) / "research_state" / parent,
                ]
                parent_path = next((c for c in candidates if c.is_file()), None)
                if parent_path is None:
                    errors.append(f"{mf}: parent_exploratory_manifest file missing: {parent}")
                elif parent_sha is not None:
                    if not isinstance(parent_sha, str) or len(parent_sha) != 64:
                        errors.append(f"{mf}: parent_exploratory_manifest_sha256 must be 64-hex: {parent}")
                    else:
                        actual_parent = sha256_file(parent_path)
                        if actual_parent != parent_sha:
                            errors.append(f"{mf}: parent_exploratory_manifest_sha256 mismatch: {parent}")
        elif parent_sha is not None:
            errors.append(f"{mf}: parent_exploratory_manifest_sha256 present without parent_exploratory_manifest")
    return errors


def main():
    errors = validate_manifest_artifacts(MANIFESTS, ROOT)
    for e in errors:
        print("FAIL:", e)
    # print OK lines? keep minimal; original printed OK per artifact. Preserve for committed.
    # Recompute OK lines for passing artifacts to match original output style.
    ok = not errors
    if ok:
        for mf in MANIFESTS:
            data = json.loads(Path(mf).read_text(encoding="utf-8"))
            for art in data.get("output_artifacts", []):
                print("OK:", art.get("path"))
        print("MANIFEST_ARTIFACTS_VALIDATION=PASS")
    else:
        print("MANIFEST_ARTIFACTS_VALIDATION=FAIL")
        sys.exit(1)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
