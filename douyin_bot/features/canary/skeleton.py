#!/usr/bin/env python3
"""
douyin_bot.features.canary.skeleton — DOM skeleton capture + fixture manifest (issue #7).

Split out of runner.py to keep that module's diff within the issue's ~80-line budget.
Everything here runs ONLY on the explicit --dump-sanitized-fixture path: routine canary
runs never invoke the dom_skeleton.js probe (zero extra cost). Capture happens while the
owning tab is still alive (before park/close / before navigating to the next domain).
"""
from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any, Dict, Optional, Sequence

from douyin_bot.adapters.douyin.selectors import get_selector_spec

if TYPE_CHECKING:  # avoid a runtime import cycle with runner.py
    from douyin_bot.adapters.douyin.canary_spec import CanaryCheckSpec
    from douyin_bot.features.canary.runner import CanaryCheckResult


def evidence_tier(spec: Optional[CanaryCheckSpec], result: CanaryCheckResult) -> Optional[str]:
    """Derive the Tier A/B/C/D evidence level (evidence.py) from the check spec + outcome.

    No hardcoded per-check table: endpoint checks are Tier A (passive XHR), fiber checks
    Tier C, selector/DOM checks Tier B, and geometry/visual fallbacks Tier D.
    """
    via = str(result.degraded_via or "")
    if "geometry" in via or via in ("fallback_header_top", "legacy_message_list_fallback"):
        return "D"
    m = re.search(r"\btier=([ABCD])\b", str(result.detail or ""))
    if m:
        return m.group(1)
    if spec is None:
        return None
    if spec.endpoint_key:
        return "A"
    if spec.fiber_kind and "fiber" in result.check_id:
        return "C"
    if spec.selector_key or result.check_id.endswith(".safety_clear"):
        return "B"
    return None


def capture_dom_skeletons(
    cdp: Any,
    results: Sequence[CanaryCheckResult],
    spec_by_id: Dict[str, CanaryCheckSpec],
    snapshots: Dict[str, Any],
    skeletons: Dict[str, Dict[str, Any]],
) -> None:
    """Capture minimal DOM skeletons for fail/degraded checks while the tab is still alive.

    Only called on the explicit --dump-sanitized-fixture path, so routine canary runs pay
    zero extra cost. Checks sharing a selector_key share one capture; a probe failure is
    recorded in the manifest metadata instead of failing the canary itself.
    """
    by_selector: Dict[str, Dict[str, Any]] = {}
    for result in results:
        if result.status not in ("fail", "degraded"):
            continue
        spec = spec_by_id.get(result.check_id)
        if spec is None or not spec.selector_key:
            skeletons[result.check_id] = {"skeleton_file": None, "reason": "no_dom_container"}
            continue
        if spec.selector_key in by_selector:
            skeletons[result.check_id] = dict(by_selector[spec.selector_key])
            continue
        meta: Dict[str, Any] = {"skeleton_file": None}
        try:
            sel_spec = get_selector_spec(spec.selector_key)
            res = cdp.call_js_file(
                "dom_skeleton.js",
                {
                    "selectors": list(sel_spec.selectors),
                    "scope_selectors": list(sel_spec.scope_selectors),
                    "max_depth": 6,
                    "max_nodes": 300,
                },
            ) or {}
            html = str(res.get("html") or "")
            if html:
                key = "dom_skeleton_" + re.sub(r"[^A-Za-z0-9_-]+", "_", result.check_id)
                snapshots[key] = html
                meta = {
                    "skeleton_file": f"canary_{key}.html",
                    "matched_selector": res.get("matched_selector"),
                    "container_found": bool(res.get("found")),
                    "node_count": int(res.get("node_count") or 0),
                    "truncated": bool(res.get("truncated")),
                }
            else:
                meta["reason"] = "skeleton_probe_empty"
        except Exception as exc:  # skeleton capture must never break the canary verdict
            meta["reason"] = f"skeleton_probe_error:{type(exc).__name__}"
        by_selector[spec.selector_key] = meta
        skeletons[result.check_id] = dict(meta)


def build_manifest(
    checks: Sequence[CanaryCheckResult],
    suite_spec: Optional[Any],
    skeletons: Dict[str, Dict[str, Any]],
    fixture_files: Sequence[str],
    synthetic_ids: Sequence[str],
) -> Dict[str, Any]:
    """Structured manifest.json payload: per-check tier/status/reason + synthetic ID summary."""
    spec_by_id = {c.check_id: c for c in (suite_spec.checks if suite_spec else ())}
    return {
        "schema": "canary-fixture-manifest/v1",
        "suite": getattr(suite_spec, "name", None),
        "checks": [
            {
                "check_id": c.check_id,
                "domain": c.domain,
                "severity": c.severity,
                "status": c.status,
                "evidence_tier": evidence_tier(spec_by_id.get(c.check_id), c),
                "degraded_via": c.degraded_via,
                "detail": c.detail,
                **skeletons.get(c.check_id, {"skeleton_file": None}),
            }
            for c in checks
        ],
        "fixture_files": list(fixture_files),
        "synthetic_ids": {"count": len(synthetic_ids), "ids": list(synthetic_ids)},
    }


