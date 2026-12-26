"""Content processing for legal acts - HTML/PDF to Markdown conversion."""

from __future__ import annotations

import io
import logging
import re
from collections.abc import Iterator
from dataclasses import dataclass

logger = logging.getLogger(__name__)


@dataclass
class Section:
    """Represents a section in a legal document."""

    id: str
    title: str
    level: int  # heading level (1=chapter, 2=article, 3=paragraph)
    start_pos: int
    end_pos: int | None = None
    content: str = ""


_CID_MARKER = re.compile(r"\(cid:\d+\)")

# A text layer whose glyphs have no Unicode mapping extracts as `(cid:N)` markers. Both bounds
# must hold, so a handful of stray markers in a long clean text does not raise the flag.
# Hypothesis taken from the recorded journal PDFs, not a measured threshold.
_BROKEN_LAYER_MIN_MARKERS = 10
_BROKEN_LAYER_MIN_SHARE = 0.005

# Coordinate tolerances (in PDF points) for clustering `pdfminer.six` `LTChar` glyphs into lines
# and inserting word spaces, matching the layout heuristics previously provided by `pdfplumber`.
_PDF_X_TOLERANCE = 3.0
_PDF_Y_TOLERANCE = 3.0


@dataclass(frozen=True)
class _PdfPage:
    """Extracted character/image counts and lazy text renderer for a single PDF page."""

    char_count: int
    image_count: int
    _chars: tuple[object, ...] = ()
    _height: float = 0.0
    _text: str | None = None

    def extract_text(self) -> str:
        if self._text is not None:
            return self._text
        return _render_chars_to_text(self._chars, self._height)


@dataclass(frozen=True)
class PdfInspection:
    """What a PDF turned out to contain.

    Attributes:
        text: The extracted text, pages joined by a blank line; empty for a scan or a failure.
        pages: Number of pages seen before the extraction ended.
        image_only_pages: Pages with no characters and at least one image (a scanned page).
        failed: The file could not be read at all.
        error: Description of the failure when `failed`.
        cid_markers: Number of `(cid:N)` markers in `text`.
        broken_layer: The text layer is dominated by `(cid:N)` markers, so the text is garbled.
    """

    text: str = ""
    pages: int = 0
    image_only_pages: int = 0
    failed: bool = False
    error: str | None = None
    cid_markers: int = 0
    broken_layer: bool = False


def _collect_pdf_objects(item: object, chars: list[object], char_type: type, image_type: type) -> int:
    """Collect `LTChar` glyphs into `chars` and return the count of `LTImage` objects in `item`."""
    if isinstance(item, char_type):
        chars.append(item)
        return 0
    if isinstance(item, image_type):
        return 1
    if hasattr(item, "__iter__"):
        images = 0
        for child in item:  # type: ignore[attr-defined]
            images += _collect_pdf_objects(child, chars, char_type, image_type)
        return images
    return 0


def _render_chars_to_text(chars: tuple[object, ...], page_height: float) -> str:
    """Cluster `LTChar` glyphs into top-down lines and join words using coordinate gaps."""
    if not chars:
        return ""
    glyphs = sorted(chars, key=lambda c: (round((page_height - c.y1) / _PDF_Y_TOLERANCE), c.x0))  # type: ignore[attr-defined]
    lines: list[list[object]] = []
    current_line: list[object] = []
    current_top: float | None = None
    for ch in glyphs:
        top = page_height - ch.y1  # type: ignore[attr-defined]
        if current_top is None or abs(top - current_top) <= _PDF_Y_TOLERANCE:
            current_line.append(ch)
            if current_top is None:
                current_top = top
        else:
            lines.append(sorted(current_line, key=lambda c: c.x0))  # type: ignore[attr-defined]
            current_line = [ch]
            current_top = top
    if current_line:
        lines.append(sorted(current_line, key=lambda c: c.x0))  # type: ignore[attr-defined]

    rendered_lines: list[str] = []
    for line in lines:
        buf: list[str] = []
        prev_x1: float | None = None
        for ch in line:
            text = ch.get_text().replace("\xa0", " ")  # type: ignore[attr-defined]
            if (
                prev_x1 is not None
                and (ch.x0 - prev_x1) > _PDF_X_TOLERANCE  # type: ignore[attr-defined]
                and (not buf or not buf[-1].endswith(" "))
                and not text.startswith(" ")
            ):
                buf.append(" ")
            buf.append(text)
            prev_x1 = ch.x1  # type: ignore[attr-defined]
        stripped = "".join(buf).strip()
        if stripped:
            rendered_lines.append(stripped)
    return "\n".join(rendered_lines)


class ContentProcessor:
    """Processes legal act content from HTML/PDF to structured Markdown."""

    def html_to_markdown(self, html: str) -> str:
        """Convert HTML to Markdown using markdownify."""
        from markdownify import markdownify

        md = markdownify(html, heading_style="ATX", strip=["img", "script", "style"])
        # Clean up: remove excessive blank lines, normalize whitespace
        md = re.sub(r"\n{3,}", "\n\n", md)
        return md.strip()

    def _iter_pdf_pages(self, pdf_bytes: bytes) -> Iterator[_PdfPage]:
        """Yield per-page object counts and lazy text renderers directly through `pdfminer.six`."""
        from pdfminer.high_level import extract_pages
        from pdfminer.layout import LTChar, LTImage

        for page_layout in extract_pages(io.BytesIO(pdf_bytes), laparams=None):
            chars: list[object] = []
            images = _collect_pdf_objects(page_layout, chars, LTChar, LTImage)
            yield _PdfPage(
                char_count=len(chars),
                image_count=images,
                _chars=tuple(chars),
                _height=page_layout.bbox[3],
            )

    def pdf_to_text(self, pdf_bytes: bytes) -> str:
        """Extract text from PDF using `pdfminer.six`."""
        if not pdf_bytes:
            return ""
        try:
            text_parts = []
            for page in self._iter_pdf_pages(pdf_bytes):
                page_text = page.extract_text()
                if page_text:
                    text_parts.append(page_text)
            if not text_parts:
                return ""
            return "\n\n".join(text_parts)
        except Exception as e:
            logger.warning(f"PDF extraction failed: {e}")
            return ""

    def inspect_pdf(self, pdf_bytes: bytes) -> PdfInspection:
        """Extract text from a PDF and say what kind of file it was.

        Unlike `pdf_to_text`, which collapses every problem into an empty string, this tells a
        scan (pages with images and no characters) from a file that could not be read, and
        flags a text layer that extracts as `(cid:N)` markers. It never raises.
        """
        parts: list[str] = []
        pages = 0
        image_only = 0
        try:
            for page in self._iter_pdf_pages(pdf_bytes):
                pages += 1
                if page.char_count == 0 and page.image_count > 0:
                    image_only += 1
                page_text = page.extract_text()
                if page_text:
                    parts.append(page_text)
        except Exception as error:
            return PdfInspection(
                pages=pages,
                image_only_pages=image_only,
                failed=True,
                error=f"{type(error).__name__}: {error}",
            )
        text = "\n\n".join(parts)
        found = _CID_MARKER.findall(text)
        markers = len(found)
        marker_chars = sum(len(marker) for marker in found)
        broken = markers >= _BROKEN_LAYER_MIN_MARKERS and marker_chars >= _BROKEN_LAYER_MIN_SHARE * len(text)
        return PdfInspection(
            text=text,
            pages=pages,
            image_only_pages=image_only,
            cid_markers=markers,
            broken_layer=broken,
        )

    def index_sections(self, markdown: str) -> list[Section]:
        """Parse markdown and create section index based on headings."""
        sections = []
        # Match markdown headings and also Polish legal patterns like "Art. 1.", "Rozdział 1"
        heading_pattern = re.compile(
            r"^(#{1,6})\s+(.+)$|^(Art\.\s*\d+[a-z]?\.?)(.*)$|^(Rozdział\s+\w+)(.*)$|^(DZIAŁ\s+\w+)(.*)$",
            re.MULTILINE,
        )

        matches = list(heading_pattern.finditer(markdown))
        for i, match in enumerate(matches):
            if match.group(1):  # Markdown heading
                level = len(match.group(1))
                title = match.group(2).strip()
            elif match.group(3):  # Art. pattern
                level = 2
                title = (match.group(3) + (match.group(4) or "")).strip()
            elif match.group(5):  # Rozdział pattern
                level = 1
                title = (match.group(5) + (match.group(6) or "")).strip()
            elif match.group(7):  # DZIAŁ pattern
                level = 1
                title = (match.group(7) + (match.group(8) or "")).strip()
            else:
                continue

            start_pos = match.start()
            end_pos = matches[i + 1].start() if i + 1 < len(matches) else len(markdown)

            section_id = re.sub(r"[^\w\s.-]", "", title).strip().replace(" ", "_")[:50]

            sections.append(
                Section(
                    id=section_id,
                    title=title,
                    level=level,
                    start_pos=start_pos,
                    end_pos=end_pos,
                    content=markdown[start_pos:end_pos].strip(),
                )
            )

        return sections
