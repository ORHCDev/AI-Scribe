"""
Markdown rendering for the chatbot response in a Tkinter text widget.

Supports bold text (**text** / __text__) and unordered/ordered lists.
"""

from dataclasses import dataclass, field
import re

BOLD_PATTERN = re.compile(r"(\*\*|__)(.+?)\1")
UNORDERED_LIST_PATTERN = re.compile(r"^([ \t]*)[-*+][ \t]+(.*)$")
ORDERED_LIST_PATTERN = re.compile(r"^([ \t]*)(\d+)([.)])[ \t]+(.*)$")

BOLD_TAG = "md_bold"
LIST_INDENT_STEP = 8
LIST_BASE_MARGIN = 16
LIST_MARKER_MARGIN = 8
TAB_WIDTH = 4


@dataclass
class MarkdownSegment:
    text: str
    bold: bool = False


@dataclass
class MarkdownLine:
    segments: list[MarkdownSegment] = field(default_factory=list)
    list_prefix: str | None = None
    indent: int = 0


def parse_inline(text: str) -> list[MarkdownSegment]:
    """Split one line into plain and bold text segments, removing bold markers."""
    segments: list[MarkdownSegment] = []
    position = 0
    for match in BOLD_PATTERN.finditer(text):
        if match.start() > position:
            segments.append(MarkdownSegment(text[position:match.start()]))
        segments.append(MarkdownSegment(match.group(2), bold=True))
        position = match.end()
    if position < len(text):
        segments.append(MarkdownSegment(text[position:]))
    if not segments:
        segments.append(MarkdownSegment(""))
    return segments


def _indent_width(indent: str) -> int:
    return len(indent.expandtabs(TAB_WIDTH))


def parse_line(line: str) -> MarkdownLine:
    """Parse one markdown line into a list item or inline text segments."""
    unordered = UNORDERED_LIST_PATTERN.match(line)
    if unordered:
        return MarkdownLine(
            segments=parse_inline(unordered.group(2)),
            list_prefix="\u2022 ",
            indent=_indent_width(unordered.group(1)),
        )

    ordered = ORDERED_LIST_PATTERN.match(line)
    if ordered:
        return MarkdownLine(
            segments=parse_inline(ordered.group(4)),
            list_prefix=f"{ordered.group(2)}{ordered.group(3)} ",
            indent=_indent_width(ordered.group(1)),
        )

    return MarkdownLine(segments=parse_inline(line))


def parse_markdown(text: str) -> list[MarkdownLine]:
    """Parse text into lines supporting bold and list formatting."""
    return [parse_line(line) for line in text.split("\n")]


def _bold_font(widget):
    cached = getattr(widget, "_markdown_bold_font", None)
    if cached is not None:
        return cached
    import tkinter.font as tkfont
    try:
        base = tkfont.Font(font=widget.cget("font"))
    except Exception:
        base = tkfont.nametofont("TkFixedFont")
    bold = base.copy()
    bold.configure(weight="bold")
    widget._markdown_bold_font = bold
    return bold


def insert_markdown(widget, text: str, index="end") -> None:
    """Insert markdown text into a Tk text widget with bold and list formatting."""
    widget.tag_configure(BOLD_TAG, font=_bold_font(widget))

    mark = f"_md_insert_{id(widget)}"
    widget.mark_set(mark, widget.index(index))
    widget.mark_gravity(mark, "right")
    try:
        lines = parse_markdown(text)
        for line_no, line in enumerate(lines):
            if line.list_prefix is not None:
                lmargin1 = LIST_BASE_MARGIN + line.indent * LIST_INDENT_STEP
                lmargin2 = lmargin1 + max(
                    LIST_BASE_MARGIN,
                    len(line.list_prefix) * LIST_MARKER_MARGIN,
                )
                list_tag = f"md_list_{lmargin1}_{lmargin2}"
                widget.tag_configure(list_tag, lmargin1=lmargin1, lmargin2=lmargin2)
                widget.insert(mark, line.list_prefix, (list_tag,))
                for segment in line.segments:
                    tags = (list_tag, BOLD_TAG) if segment.bold else (list_tag,)
                    widget.insert(mark, segment.text, tags)
            else:
                for segment in line.segments:
                    tags = (BOLD_TAG,) if segment.bold else ()
                    widget.insert(mark, segment.text, tags)
            if line_no < len(lines) - 1:
                widget.insert(mark, "\n")
    finally:
        widget.mark_unset(mark)
