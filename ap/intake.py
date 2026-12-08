"""Get text out of a PDF: the embedded text layer when there is one, OCR when there isn't."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path

from pypdf import PdfReader


def pdf_text(path: Path) -> tuple[str, str]:
    """Return (text, method) where method is 'text' or 'ocr'."""
    reader = PdfReader(path)
    text = "\n".join((p.extract_text() or "") for p in reader.pages).strip()
    if len(text) >= 40:
        return text, "text"
    return _ocr(reader), "ocr"


def _ocr(reader: PdfReader) -> str:
    if not shutil.which("tesseract"):
        raise RuntimeError("Image-only PDF and tesseract is not installed (brew install tesseract).")
    chunks = []
    with tempfile.TemporaryDirectory() as tmp:
        for pi, page in enumerate(reader.pages):
            for ii, img in enumerate(page.images):
                f = Path(tmp) / f"p{pi}_{ii}.png"
                img.image.save(f)
                # psm 6: assume a uniform block of text; keeps table rows on one line
                out = subprocess.run(["tesseract", str(f), "stdout", "--psm", "6"],
                                     capture_output=True, text=True, check=True)
                chunks.append(out.stdout)
    return "\n".join(chunks).strip()
