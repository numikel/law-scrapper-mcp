"""Tests for ContentProcessor service."""

from __future__ import annotations

import time
from unittest.mock import patch

import pytest

from law_scrapper_mcp.services.content_processor import ContentProcessor, Section


class TestHtmlToMarkdown:
    """Tests for HTML to Markdown conversion."""

    def test_html_to_markdown_basic(self, content_processor: ContentProcessor):
        """Test basic HTML to Markdown conversion."""
        html = "<h1>Title</h1><p>Paragraph text.</p>"
        md = content_processor.html_to_markdown(html)
        assert "# Title" in md
        assert "Paragraph text." in md

    def test_html_to_markdown_with_sample(self, content_processor: ContentProcessor, sample_act_html: str):
        """Test HTML to Markdown with sample act HTML."""
        md = content_processor.html_to_markdown(sample_act_html)
        assert "USTAWA z dnia 1 stycznia 2024 r." in md
        assert "Rozdział 1" in md
        assert "Art. 1." in md
        assert "Art. 2." in md
        assert "Art. 3." in md

    def test_html_to_markdown_strips_scripts(self, content_processor: ContentProcessor):
        """Test that script tags are stripped from output."""
        html = "<h1>Title</h1><script>alert('test');</script><p>Text</p>"
        md = content_processor.html_to_markdown(html)
        # markdownify strips <script> tags but may leave text content
        assert "# Title" in md
        assert "Text" in md
        assert "<script>" not in md

    def test_html_to_markdown_normalizes_whitespace(self, content_processor: ContentProcessor):
        """Test that excessive blank lines are removed."""
        html = "<h1>Title</h1>\n\n\n\n<p>Text</p>"
        md = content_processor.html_to_markdown(html)
        # Should not have more than 2 consecutive newlines
        assert "\n\n\n" not in md

    def test_html_to_markdown_empty_input(self, content_processor: ContentProcessor):
        """Test HTML to Markdown with empty input."""
        md = content_processor.html_to_markdown("")
        assert md == ""

    def test_html_to_markdown_with_lists(self, content_processor: ContentProcessor):
        """Test HTML to Markdown with ordered lists."""
        html = "<ol><li>First item</li><li>Second item</li></ol>"
        md = content_processor.html_to_markdown(html)
        assert "First item" in md
        assert "Second item" in md


class TestLineBreaks:
    """`<br>` is how act texts and common-court judgments (SAOS `textContent`) separate lines, and
    `markdownify` owns that conversion. Its 1.2.3 release reworked `convert_br`, so these pin the exact
    Markdown the document store receives: a dropped line or a merged heading would shift every section
    boundary that `read_act_content` and `search_in_act` rely on."""

    def test_judgment_header_keeps_every_line(self, content_processor: ContentProcessor) -> None:
        html = "<p>Sygn. akt I CSK 1/20<br>WYROK<br>W IMIENIU RZECZYPOSPOLITEJ POLSKIEJ</p>"

        md = content_processor.html_to_markdown(html)

        assert md == "Sygn. akt I CSK 1/20  \nWYROK  \nW IMIENIU RZECZYPOSPOLITEJ POLSKIEJ"

    def test_self_closing_break_splits_an_article_line(self, content_processor: ContentProcessor) -> None:
        md = content_processor.html_to_markdown("<p>Art. 1.<br/>Ustawa reguluje</p>")

        assert md == "Art. 1.  \nUstawa reguluje"

    def test_consecutive_breaks_keep_the_text_after_them(self, content_processor: ContentProcessor) -> None:
        md = content_processor.html_to_markdown("<div>UZASADNIENIE<br><br>Powód wniósł</div>")

        assert md == "UZASADNIENIE  \n  \nPowód wniósł"

    def test_text_wrapped_in_a_stray_closing_break_is_kept(self, content_processor: ContentProcessor) -> None:
        """Malformed `<br>…</br>` markup: the stray closing tag is dropped without a line break (1.2.2 and
        1.2.3 agree), and the text around it must survive."""
        md = content_processor.html_to_markdown("<p>Sąd Najwyższy<br>w składzie:</br>SSN Jan Kowalski</p>")

        assert md == "Sąd Najwyższy  \nw składzie:SSN Jan Kowalski"

    def test_break_inside_a_heading_stays_one_section(self, content_processor: ContentProcessor) -> None:
        """A heading is inline context: the break becomes a space, so the chapter title stays whole."""
        md = content_processor.html_to_markdown("<h2>Rozdział 1<br>Przepisy ogólne</h2><p>Art. 1. Ustawa określa</p>")

        assert md == "## Rozdział 1 Przepisy ogólne\n\nArt. 1. Ustawa określa"
        sections = content_processor.index_sections(md)
        assert [(section.title, section.level) for section in sections] == [
            ("Rozdział 1 Przepisy ogólne", 2),
            ("Art. 1. Ustawa określa", 2),
        ]

    def test_break_inside_a_table_cell_keeps_the_row_intact(self, content_processor: ContentProcessor) -> None:
        md = content_processor.html_to_markdown("<table><tr><td>poz. 1<br>DU/2024/1</td><td>x</td></tr></table>")

        assert md == "|  |  |\n| --- | --- |\n| poz. 1 DU/2024/1 | x |"


class TestPreAndWhitespace:
    """`markdownify` 1.2.4 reworked `<pre>` whitespace stripping (#287) and replaced quadratic
    newline/whitespace regex backtracking (#296). These tests pin `<pre>` indentation for legal
    schedules/formulas and guard against polynomial slowdowns on whitespace-heavy act HTML."""

    def test_pre_block_preserves_inner_indentation_and_content(self, content_processor: ContentProcessor) -> None:
        """A `<pre>` block between paragraphs keeps its inner indentation and neighboring paragraphs."""
        html = (
            "<p>Załącznik nr 1</p>"
            "<pre>\n"
            "  Poz.  Stawka\n"
            "    1.   23%\n"
            "    2.    8%\n"
            "</pre>"
            "<p>Art. 2. Przepis końcowy.</p>"
        )

        md = content_processor.html_to_markdown(html)

        assert md == (
            "Załącznik nr 1\n\n```\n  Poz.  Stawka\n    1.   23%\n    2.    8%\n```\n\nArt. 2. Przepis końcowy."
        )

    def test_pre_block_with_heavy_leading_and_trailing_whitespace_completes_linearly(
        self, content_processor: ContentProcessor
    ) -> None:
        """Heavy leading/trailing spaces and newlines in `<pre>` must convert in linear time (#287)."""
        html = f"<pre>{'\n' * 500}{' ' * 4000}Art. 1. Wzór\n    pozycja 1{'\n' * 500}{' ' * 4000}</pre>"

        start = time.perf_counter()
        md = content_processor.html_to_markdown(html)
        elapsed = time.perf_counter() - start

        assert elapsed < 1.0
        assert md.startswith("```\n")
        assert md.endswith("pozycja 1\n```")
        assert "Art. 1. Wzór\n    pozycja 1" in md

    def test_repeated_newline_whitespace_completes_linearly(self, content_processor: ContentProcessor) -> None:
        """Thousands of repeated `' \\n'` sequences and space runs must collapse quickly (#296)."""
        html = f"<p>Art. 1.{' \n' * 4000}ust. 1.{' ' * 4000}Art. 2.</p>"

        start = time.perf_counter()
        md = content_processor.html_to_markdown(html)
        elapsed = time.perf_counter() - start

        assert elapsed < 1.0
        assert md == "Art. 1.\nust. 1. Art. 2."


class TestNoCssSelectors:
    """`soupsieve` is installed only because `beautifulsoup4` depends on it: the converter walks
    the tree and never matches a CSS selector. That is why a `soupsieve` major release (4.0 changed
    how selectors treat `template` and `iframe`) cannot change the Markdown, and why its selector
    advisories are not reachable through an act's HTML."""

    SELECTOR_ENTRY_POINTS = ("compile", "select", "select_one", "iselect", "match", "filter", "closest")

    @pytest.fixture
    def selectors_forbidden(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import soupsieve

        def refuse(*args: object, **kwargs: object) -> None:
            raise AssertionError("a CSS selector was matched during HTML to Markdown conversion")

        for name in self.SELECTOR_ENTRY_POINTS:
            monkeypatch.setattr(soupsieve, name, refuse)

    @pytest.mark.usefixtures("selectors_forbidden")
    def test_the_guard_refuses_a_selector(self) -> None:
        """Positive control: with the guard on, Beautiful Soup's own `select` must fail."""
        from bs4 import BeautifulSoup

        with pytest.raises(AssertionError, match="a CSS selector was matched"):
            BeautifulSoup("<p>x</p>", "html.parser").select("p")

    @pytest.mark.usefixtures("selectors_forbidden")
    def test_html_to_markdown_matches_no_selector(self, content_processor: ContentProcessor, sample_act_html: str):
        md = content_processor.html_to_markdown(sample_act_html)

        assert "Art. 1." in md

    @pytest.mark.usefixtures("selectors_forbidden")
    def test_template_and_iframe_content_is_converted_without_selectors(self, content_processor: ContentProcessor):
        html = "<h1>T</h1><template><p>in template</p></template><iframe><p>in iframe</p></iframe><p>after</p>"

        md = content_processor.html_to_markdown(html)

        assert md.startswith("# T")
        assert "after" in md


class TestNoPillowAtRuntime:
    """`ContentProcessor` extracts PDF text and page counts directly via `pdfminer.six` without
    `pdfplumber`, `pillow` or `pypdfium2`, so `PIL` is never installed or imported on any PDF path."""

    def test_pillow_is_not_installed(self) -> None:
        with pytest.raises(ModuleNotFoundError):
            import PIL  # noqa: F401

    def test_pdf_extraction_and_inspection_preserve_layout_without_pillow(
        self, content_processor: ContentProcessor, fixtures_dir
    ) -> None:
        scan_bytes = (fixtures_dir / "edziennik" / "scan_no_text.pdf").read_bytes()
        text_bytes = (fixtures_dir / "edziennik" / "text_layer.pdf").read_bytes()

        assert content_processor.pdf_to_text(scan_bytes) == ""
        extracted = content_processor.pdf_to_text(text_bytes)
        assert len(extracted) == 8130
        assert extracted.startswith(
            "UCHWAŁA NR XLVII/1364/09\nSEJMIKU WOJEWÓDZTWA ŁÓDZKIEGO\nz dnia 3 listopada 2009 r."
        )

        scan_info = content_processor.inspect_pdf(scan_bytes)
        assert scan_info.pages >= 1
        assert scan_info.image_only_pages == scan_info.pages
        assert not scan_info.failed

        text_info = content_processor.inspect_pdf(text_bytes)
        assert text_info.pages == 2
        assert text_info.image_only_pages == 0
        assert text_info.text == extracted
        assert not text_info.failed


class TestPdfToText:
    """Tests for PDF to text extraction."""

    def test_pdf_to_text_empty_input(self, content_processor: ContentProcessor):
        """Test PDF to text with empty input."""
        text = content_processor.pdf_to_text(b"")
        assert text == ""

    def test_pdf_to_text_with_mock(self, content_processor: ContentProcessor):
        """Test PDF to text extraction with mocked page iterator."""
        from law_scrapper_mcp.services.content_processor import _PdfPage

        pages = [
            _PdfPage(char_count=11, image_count=0, _text="Page 1 text"),
            _PdfPage(char_count=11, image_count=0, _text="Page 2 text"),
        ]
        with patch.object(ContentProcessor, "_iter_pdf_pages", return_value=iter(pages)):
            text = content_processor.pdf_to_text(b"fake pdf bytes")

        assert "Page 1 text" in text
        assert "Page 2 text" in text
        assert "\n\n" in text  # Pages should be separated

    def test_pdf_to_text_extraction_failure(self, content_processor: ContentProcessor):
        """Test that PDF extraction failures are handled gracefully."""
        with patch.object(ContentProcessor, "_iter_pdf_pages", side_effect=Exception("PDF parsing error")):
            text = content_processor.pdf_to_text(b"invalid pdf")

        # Should return empty string on error, not raise
        assert text == ""

    def test_pdf_to_text_no_text_on_page(self, content_processor: ContentProcessor):
        """Test PDF with pages that have no text."""
        from law_scrapper_mcp.services.content_processor import _PdfPage

        with patch.object(
            ContentProcessor,
            "_iter_pdf_pages",
            return_value=iter([_PdfPage(char_count=0, image_count=0, _text="")]),
        ):
            text = content_processor.pdf_to_text(b"fake pdf")
        assert text == ""


class TestIndexSections:
    """Tests for section indexing."""

    def test_index_sections_with_markdown_headings(self, content_processor: ContentProcessor):
        """Test indexing sections with standard Markdown headings."""
        markdown = """# Chapter 1
Content of chapter 1

## Section 1.1
Content of section 1.1

## Section 1.2
Content of section 1.2"""

        sections = content_processor.index_sections(markdown)

        assert len(sections) >= 2
        assert any(s.title == "Chapter 1" for s in sections)
        assert any("Section 1.1" in s.title for s in sections)

    def test_index_sections_with_art_pattern(self, content_processor: ContentProcessor):
        """Test indexing sections with Art. pattern."""
        markdown = """Art. 1. First article content.

Art. 2. Second article content.

Art. 3. Third article content."""

        sections = content_processor.index_sections(markdown)

        assert len(sections) >= 3
        art_sections = [s for s in sections if s.title.startswith("Art.")]
        assert len(art_sections) >= 3

    def test_index_sections_with_rozdzial_pattern(self, content_processor: ContentProcessor):
        """Test indexing sections with Rozdział pattern."""
        markdown = """Rozdział 1 General provisions

Some content here.

Rozdział 2 Special provisions

More content here."""

        sections = content_processor.index_sections(markdown)

        rozdzial_sections = [s for s in sections if "Rozdział" in s.title]
        assert len(rozdzial_sections) >= 2

    def test_index_sections_with_sample_act(self, content_processor: ContentProcessor, sample_act_html: str):
        """Test indexing sections with sample act HTML."""
        markdown = content_processor.html_to_markdown(sample_act_html)
        sections = content_processor.index_sections(markdown)

        assert len(sections) > 0

        # Should find Art. sections
        art_sections = [s for s in sections if "Art." in s.title]
        assert len(art_sections) >= 3

        # Check section properties
        for section in sections:
            assert section.id
            assert section.title
            assert section.level > 0
            assert section.start_pos >= 0
            assert section.end_pos is None or section.end_pos > section.start_pos

    def test_index_sections_empty_markdown(self, content_processor: ContentProcessor):
        """Test indexing with empty markdown."""
        sections = content_processor.index_sections("")
        assert sections == []

    def test_index_sections_no_headings(self, content_processor: ContentProcessor):
        """Test indexing markdown with no headings."""
        markdown = "Just plain text without any headings."
        sections = content_processor.index_sections(markdown)
        assert sections == []

    def test_section_content_extraction(self, content_processor: ContentProcessor):
        """Test that section content is properly extracted."""
        markdown = """# Section 1
Content for section 1.

# Section 2
Content for section 2."""

        sections = content_processor.index_sections(markdown)

        assert len(sections) >= 2
        assert "Content for section 1" in sections[0].content
        if len(sections) > 1:
            assert "Content for section 2" in sections[1].content

    def test_section_id_generation(self, content_processor: ContentProcessor):
        """Test that section IDs are properly generated."""
        markdown = """# Test Section With Spaces

Content here.

Art. 123. Article with number."""

        sections = content_processor.index_sections(markdown)

        for section in sections:
            # IDs should have underscores instead of spaces
            assert " " not in section.id
            # IDs should be limited in length
            assert len(section.id) <= 50

    def test_section_levels(self, content_processor: ContentProcessor):
        """Test that section levels are correctly assigned."""
        markdown = """# Level 1

## Level 2

### Level 3

Art. 1. Article (should be level 2)

Rozdział 1 Chapter (should be level 1)"""

        sections = content_processor.index_sections(markdown)

        # Find specific sections and check their levels
        art_sections = [s for s in sections if "Art." in s.title]
        if art_sections:
            assert art_sections[0].level == 2

        rozdzial_sections = [s for s in sections if "Rozdział" in s.title]
        if rozdzial_sections:
            assert rozdzial_sections[0].level == 1

    def test_section_with_dział_pattern(self, content_processor: ContentProcessor):
        """Test indexing sections with DZIAŁ pattern."""
        markdown = """DZIAŁ I General Part

Content of part 1.

DZIAŁ II Special Part

Content of part 2."""

        sections = content_processor.index_sections(markdown)

        dział_sections = [s for s in sections if "DZIAŁ" in s.title]
        assert len(dział_sections) >= 2
        assert dział_sections[0].level == 1


class TestSection:
    """Tests for Section dataclass."""

    def test_section_creation(self):
        """Test creating a Section instance."""
        section = Section(
            id="art_1",
            title="Art. 1.",
            level=2,
            start_pos=100,
            end_pos=200,
            content="Content here",
        )

        assert section.id == "art_1"
        assert section.title == "Art. 1."
        assert section.level == 2
        assert section.start_pos == 100
        assert section.end_pos == 200
        assert section.content == "Content here"

    def test_section_optional_fields(self):
        """Test Section with optional fields."""
        section = Section(
            id="test",
            title="Test",
            level=1,
            start_pos=0,
        )

        assert section.end_pos is None
        assert section.content == ""
