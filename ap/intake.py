"""Get text out of a PDF: the embedded text layer when there is one, OCR when there isn't.

Scans are cleaned before OCR (Pillow only): page orientation from Tesseract's OSD, uneven lighting
flattened (estimate the paper's local brightness and remove it, so a grey gradient or fax shadow
doesn't wash out half the page), small skew corrected, and small images upscaled. Both the cleaned
and the original image are read; the one Tesseract reads with more confident words wins.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from PIL import Image, ImageChops, ImageFilter, ImageOps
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
                chunks.append(ocr_image(img.image, Path(tmp) / f"p{pi}_{ii}"))
    return "\n".join(chunks).strip()


def ocr_image(im: Image.Image, stem: Path) -> str:
    gray = ImageOps.grayscale(im)
    gray = _orient(gray, stem)
    if gray.width < 2000:  # tesseract wants ~300 dpi; small scans lose thin digits
        f = 2000 / gray.width
        gray = gray.resize((round(gray.width * f), round(gray.height * f)), Image.LANCZOS)
    clean = _deskew(_flatten(gray))
    best = max((_read(c, stem.with_name(f"{stem.name}_{k}")) for k, c in enumerate((clean, gray))),
               key=lambda r: r[0])
    return _fixups(best[1])


def _fixups(text: str) -> str:
    """Narrow repairs of common OCR misreads, only where the context is unambiguous."""
    text = re.sub(r"\$(\d{1,3}(?:,\d{3})*|\d+)[-:](\d{2})\b", r"$\1.\2", text)  # "$534-76" -> "$534.76"
    # an account number broken by a stray space: "Acct TEST-ACCT-31 640027" / "account 4417 2290"
    text = re.sub(r"(\b(?:acct|account|a/c)\b\.?[^\n\d]{0,12}[A-Z0-9-]*\d) (\d{3,})\b", r"\1\2", text, flags=re.I)
    return text


def _flatten(gray: Image.Image) -> Image.Image:
    """Remove uneven background: paper brightness estimated by a max filter (text removed) and blur."""
    small = gray.resize((max(1, gray.width // 8), max(1, gray.height // 8)), Image.BILINEAR)
    bg = small.filter(ImageFilter.MaxFilter(7)).filter(ImageFilter.GaussianBlur(4)).resize(gray.size, Image.BILINEAR)
    ink = ImageChops.subtract(bg, gray)  # how much darker than the local paper each pixel is
    out = ImageOps.invert(ink)
    out = ImageOps.autocontrast(out, cutoff=1)
    return out.filter(ImageFilter.MedianFilter(3))  # speckle


def _deskew(gray: Image.Image, max_deg: float = 4.0, step: float = 0.25) -> Image.Image:
    """Rotate by the angle that makes text rows sharpest (variance of the horizontal projection)."""
    small = gray.resize((gray.width // 4, gray.height // 4), Image.BILINEAR).point(lambda v: 255 if v < 160 else 0)

    def sharpness(deg: float) -> float:
        r = small.rotate(deg, resample=Image.BILINEAR, expand=False, fillcolor=0)
        col = r.resize((1, r.height), Image.BOX)
        rows = [col.getpixel((0, y)) for y in range(col.height)]
        m = sum(rows) / len(rows)
        return sum((v - m) ** 2 for v in rows)

    n = int(max_deg / step)
    best = max((k * step for k in range(-n, n + 1)), key=sharpness)
    if abs(best) < step:
        return gray
    return gray.rotate(best, resample=Image.BICUBIC, expand=True, fillcolor=255)


def _orient(gray: Image.Image, stem: Path) -> Image.Image:
    """Turn a sideways/upside-down page upright using Tesseract's orientation detection."""
    f = stem.with_name(stem.name + "_osd.png")
    gray.save(f)
    out = subprocess.run(["tesseract", str(f), "stdout", "--psm", "0"], capture_output=True, text=True, encoding="utf-8", errors="replace")
    m = re.search(r"Rotate:\s+(\d+)", out.stdout)
    c = re.search(r"Orientation confidence:\s+([\d.]+)", out.stdout)
    if m and c and int(m.group(1)) and float(c.group(1)) >= 2.0:
        return gray.rotate(-int(m.group(1)), expand=True, fillcolor=255)
    return gray


def _read(im: Image.Image, stem: Path) -> tuple[float, str]:
    """(score, text): score = number of words read with confidence >= 70."""
    f = stem.with_suffix(".png")
    im.save(f)
    # psm 6: assume a uniform block of text; keeps table rows on one line
    tsv = subprocess.run(["tesseract", str(f), "stdout", "--psm", "6", "tsv"],
                         capture_output=True, text=True, encoding="utf-8", errors="replace", check=True).stdout
    lines: dict[tuple, list[str]] = {}
    score = 0
    for row in tsv.splitlines()[1:]:
        p = row.split("\t")
        if len(p) < 12 or not p[11].strip():
            continue
        conf = float(p[10])
        score += conf >= 70
        lines.setdefault((int(p[2]), int(p[3]), int(p[4])), []).append(p[11])
    return score, "\n".join(" ".join(w) for _, w in sorted(lines.items()))
