"""Authenticated plugin-host delivery of the Imark bootstrap shell and ordered renderer parts."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any, Callable

BOOTSTRAP_PROTOCOL = "imark-bootstrap/v1"
ORDERED_PARTS: tuple[tuple[str, str], ...] = (
    ("bundle.css", "css"),
    ("mermaid.js", "js"),
    ("bundle.js", "js"),
)


def default_dist_candidates(plugin_root: Path) -> tuple[Path, ...]:
    return (
        plugin_root / "dashboard" / "renderer-bootstrap",
        plugin_root / "renderer" / "dist",
    )


def load_renderer_bootstrap(
    dist_candidates: tuple[Path, ...],
    error_response: Callable[[int, str, str], Any],
) -> dict[str, Any] | Any:
    for dist_dir in dist_candidates:
        bootstrap_path = dist_dir / "bootstrap.html"
        if not bootstrap_path.is_file():
            continue
        part_paths = [(part_id, kind, dist_dir / part_id) for part_id, kind in ORDERED_PARTS]
        if not all(path.is_file() for _, _, path in part_paths):
            continue
        try:
            bootstrap_html = bootstrap_path.read_text(encoding="utf-8")
            parts: list[dict[str, Any]] = []
            for part_id, kind, path in part_paths:
                raw_bytes = path.read_bytes()
                text = raw_bytes.decode("utf-8")
                parts.append(
                    {
                        "id": part_id,
                        "kind": kind,
                        "sha256": hashlib.sha256(raw_bytes).hexdigest(),
                        "byteLength": len(raw_bytes),
                        "data": text,
                    }
                )
            return {
                "ok": True,
                "protocol": BOOTSTRAP_PROTOCOL,
                "bootstrapHtml": bootstrap_html,
                "parts": parts,
            }
        except (OSError, UnicodeDecodeError):
            break

    return error_response(404, "renderer_not_shipped", "Imark renderer bootstrap is not shipped yet.")
