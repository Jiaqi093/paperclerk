"""Text recognition on the device, for pages with no text layer (scans, photos).

macOS Vision (the system's own text recognition): free, nothing leaves the machine. Other
systems have no OCR here; `available()` is False and scanned pages simply have no recognised
text, as before.

The recognised text is never sent to the model. It is a second, independent reading of the
page, used to check what the model read from the image: a value both agree on is one the page
shows. Language correction is off, so the text is what the recogniser saw, not a guess at what
words were meant.
"""

from __future__ import annotations

import logging
import sys

log = logging.getLogger(__name__)

LANGUAGES = ("en-US", "zh-Hans")
SEPARATOR = "\n\u2042\n"  # ⁂: not whitespace, so a flattened quote can't run across it


def add_ocr(pages: tuple, mime_type: str, data: bytes) -> tuple:
    """`pages` with `ocr_text` filled in on the pages that need vision, recognised from the
    same images the model is shown. Unchanged when there's no OCR or nothing to recognise."""
    from dataclasses import replace

    from paperclerk.extract.inputs import page_images

    wanted = [i + 1 for i, p in enumerate(pages) if p.needs_vision]
    if not wanted or not available():
        return pages
    texts: dict[int, list[str]] = {}
    for page_no, image in page_images(mime_type, data, wanted):
        text = recognize(image)
        if text:
            texts.setdefault(page_no, []).append(text)
    return tuple(
        replace(p, ocr_text="\n".join(texts.get(i + 1, []))) if p.needs_vision else p
        for i, p in enumerate(pages)
    )


def check_text(pages) -> str:
    """A document's own text and, after it, what was recognised on its scanned pages: what the
    source and evidence checks look in when they may use OCR."""
    own = "\n\n".join(p.text for p in pages)
    recognised = SEPARATOR.join(p.ocr_text for p in pages if p.ocr_text)
    # A visible separator: a quote can't be stitched together across the document's own text
    # and the recognised text, or across two pages' recognised text.
    return f"{own}{SEPARATOR}{recognised}" if recognised else own


def checked_with_ocr(switch_on: bool, pages) -> bool:
    """Whether a document's answers are checked against recognised text: the switch
    (llm.check_scans_with_ocr) is on and some page has any. Without recognised text the check
    is the plain one, so the cache key and the review wording stay as they were."""
    return switch_on and any(p.ocr_text for p in pages)


def _lines(pieces: list[tuple[float, float, float, str]]) -> str:
    """Recognised pieces (y middle, height, x, text) put back into the page's lines: pieces
    whose middles are within half a line height of each other sit on one line, left to right.
    A receipt's "Net Total" and "RM59.00" are recognised apart but printed on one line, and a
    quote from that line must be found."""
    lines: list[list[tuple[float, float, float, str]]] = []
    for piece in sorted(pieces, key=lambda p: -p[0]):  # top of the page first
        y, h = piece[0], piece[1]
        if lines:
            last = lines[-1]
            line_y = sum(p[0] for p in last) / len(last)
            line_h = min(p[1] for p in last)
            # The smaller height: a big heading mustn't pull the small lines near it into its own.
            if abs(line_y - y) <= min(line_h, h) / 2:
                last.append(piece)
                continue
        lines.append([piece])
    return "\n".join(" ".join(p[3] for p in sorted(line, key=lambda p: p[2])) for line in lines)


def available() -> bool:
    if sys.platform != "darwin":
        return False
    try:
        import Vision  # noqa: F401
    except ImportError:
        return False
    return True


def recognize(image: bytes) -> str | None:
    """The text in an image (JPEG/PNG bytes), lines top to bottom. None: no OCR on this system,
    or the recogniser failed."""
    if not available():
        return None
    try:
        import Foundation
        import Vision

        request = Vision.VNRecognizeTextRequest.alloc().init()
        request.setRecognitionLevel_(Vision.VNRequestTextRecognitionLevelAccurate)
        request.setUsesLanguageCorrection_(False)
        request.setRecognitionLanguages_(list(LANGUAGES))
        data = Foundation.NSData.dataWithBytes_length_(image, len(image))
        handler = Vision.VNImageRequestHandler.alloc().initWithData_options_(data, None)
        ok, error = handler.performRequests_error_([request], None)
        if not ok:
            log.warning("text recognition failed: %s", error)
            return None
        pieces = []
        for observation in request.results() or []:
            candidates = observation.topCandidates_(1)
            if candidates:
                box = observation.boundingBox()  # 0-1, origin bottom-left
                y_mid = box.origin.y + box.size.height / 2
                pieces.append((y_mid, box.size.height, box.origin.x, str(candidates[0].string())))
        return _lines(pieces)
    except Exception:  # pyobjc raises many types; OCR is a bonus, never a failure
        log.exception("text recognition failed")
        return None
