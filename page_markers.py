"""Resolve heading/figure markers to page numbers in a rendered text layer.

Shared by make_pdfs_single.py and make_pdfs_volumes.py. An unresolved marker
means wrong contents, running headers and bookmarks, so it fails the build
unless PDF_ALLOW_MISSING_MARKERS=1 is set for a local experiment.
"""
from __future__ import annotations

import os


class MissingMarkersError(RuntimeError):
    """Required markers are absent from the rendered text layer."""


class PageMarkers:
    def __init__(self, page_texts: list[str], document: str) -> None:
        self.page_texts = page_texts
        self.document = document
        self.misses: list[str] = []

    def _find(self, token: str) -> int:
        for n, txt in enumerate(self.page_texts):
            if token in txt:
                return n + 1
        self.misses.append(token)
        return 1  # only ever used when require_all() is in warning-only mode

    def heading(self, number: str) -> int:
        return self._find(f"§H:{number}§")

    def figure(self, number: int) -> int:
        return self._find(f"Figure {number}.")

    def require_all(self) -> None:
        """Raise if any lookup so far failed (or warn, when explicitly allowed)."""
        if not self.misses:
            return
        shown = ", ".join(self.misses[:8]) + (", …" if len(self.misses) > 8 else "")
        message = (f"{self.document}: {len(self.misses)} required marker(s) not found "
                   f"in the rendered text layer: {shown}")
        if os.environ.get("PDF_ALLOW_MISSING_MARKERS") == "1":
            print(f"  WARNING: {message} (entries default to page 1)")
            return
        raise MissingMarkersError(
            f"{message}. Set PDF_ALLOW_MISSING_MARKERS=1 to build anyway for a local experiment.")
