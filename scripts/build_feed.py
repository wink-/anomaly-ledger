#!/usr/bin/env python3
"""Build feed.xml, the Atom feed of The Anomaly Ledger, from the editions in the repository.

    python3 scripts/build_feed.py            writes feed.xml beside the editions
    python3 scripts/build_feed.py --check    writes nothing; exits 1 when feed.xml is not what would be written

An edition is a `YYYY-MM-DD.html` file in the repository root, one for each published day. Each
becomes one entry, newest first. Its title is the lead headline, the first h2 after the masthead,
which is the headline the archive's index lists for that day. Its summary is the lead's deck. It
links to https://wink-.github.io/anomaly-ledger/<date>.html.

Nothing in the output depends on the clock or on file times. An entry's time is its edition's date
at 00:00 UTC, and the feed's time is that of the newest edition. So building again from the same
editions gives the same bytes, and a run without a new edition changes nothing.

An edition that is broken or lacks a field still gets its entry, from what could be read: a
missing headline falls back to the page's own title, then to the date; a missing deck falls back to
the lead's first paragraph, then to no summary. A file that is not an edition is left alone.

Only the standard library is used.
"""

from __future__ import annotations

import argparse
import datetime as dt
import re
import sys
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from xml.sax.saxutils import escape

SITE_URL = "https://wink-.github.io/anomaly-ledger/"
FEED_TITLE = "The Anomaly Ledger"
FEED_SUBTITLE = "A daily paper reviewing what changed across Anomaly on GitHub"
AUTHOR = "Oracle Newsroom"
FEED_FILE = "feed.xml"
EDITION_NAME = re.compile(r"^(\d{4})-(\d{2})-(\d{2})\.html$")
# XML 1.0 has no place for these: the C0 controls other than tab, line feed and carriage return.
FORBIDDEN = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
NO_DATE = dt.date(1970, 1, 1)  # the time of a feed with no edition at all, so that even that is fixed


@dataclass(frozen=True)
class Edition:
    day: dt.date
    title: str
    summary: str


# ----------------------------------------------------------------------------------------------
# Reading one edition.


class EditionParser(HTMLParser):
    """The text of the first of each field the feed may use.

    The lead story is what the feed is made of. The newsroom marks it, `<div class="lead">`: its
    first h2 is the headline and its `p.deck` is the summary. On a page that marks no lead story the
    lead is taken to be the start of the paper, up to the first section, so a heading inside a
    section is never taken for the lead headline. The masthead, navigation, asides and footers are
    skipped, HTML entities are decoded and inline tags are dropped. HTMLParser is tolerant, and so
    is this: a truncated edition yields what was read before the break rather than an error."""

    SKIPPED = ("header", "nav", "aside", "footer")
    SECTIONS = ("section", "article")
    VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.fields: dict[str, str] = {}
        self._stack: list[tuple[str, str]] = []  # (tag, kind) of every element that is open
        self._open: tuple[str, str] | None = None  # (field, tag) being collected
        self._open_at = 0  # how deep the stack was when it opened
        self._parts: list[str] = []
        self._saw_lead = False  # the page marks its lead story
        self._headline_read = False

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag in self.VOID:
            return
        classes = (dict(attrs).get("class") or "").split()
        if tag in self.SKIPPED:
            kind = "skip"
        elif any("lead" in name for name in classes):
            kind = "lead"
        elif tag in self.SECTIONS:
            kind = "section"
        else:
            kind = "other"
        if kind == "lead":
            self._saw_lead = True
        if self._open is not None or self._inside("skip"):
            self._stack.append((tag, kind))
            return
        field = self._field(tag, classes)
        if field is not None and field not in self.fields:
            self._open, self._open_at, self._parts = (field, tag), len(self._stack), []
        self._stack.append((tag, kind))

    def handle_endtag(self, tag: str) -> None:
        # Close up to the matching tag, and anything left open inside it; a stray end tag closes nothing.
        matching = [index for index, (open_tag, _) in enumerate(self._stack) if open_tag == tag]
        if not matching:
            return
        del self._stack[matching[-1]:]
        if self._open is not None and len(self._stack) <= self._open_at:
            self._close()

    def handle_data(self, data: str) -> None:
        if self._open is not None:
            self._parts.append(data)

    def _inside(self, kind: str) -> bool:
        return any(open_kind == kind for _, open_kind in self._stack)

    def _field(self, tag: str, classes: list[str]) -> str | None:
        """Which field an element opens, if any: the page's title, the lead headline, the deck, or, as
        a fallback for a missing deck, a paragraph of the lead story."""
        if tag == "title":
            return "title"
        if tag == "h2":
            if "headline" in self.fields:
                return None
            if self._saw_lead:
                return "headline" if self._inside("lead") else None
            return "headline" if not self._inside("section") else None
        if tag == "p":
            if "deck" in classes:
                return "deck"
            if self._saw_lead:
                return "paragraph" if self._inside("lead") else None
            return "paragraph" if self._headline_read and not self._inside("section") else None
        return None

    def _close(self) -> None:
        field = self._open[0]
        self.fields[field] = " ".join("".join(self._parts).split())
        if field == "headline":
            self._headline_read = True
        self._open, self._parts = None, []

    def finish(self) -> dict[str, str]:
        """The fields read; one still open at the end of a truncated page counts with what it had."""
        if self._open is not None:
            self._close()
        return self.fields


def read_edition(path: Path, day: dt.date) -> Edition:
    """The entry for one edition, from whatever of it could be read."""
    parser = EditionParser()
    try:
        parser.feed(path.read_text(encoding="utf-8", errors="replace"))
        parser.close()
    except Exception:  # a page the parser cannot swallow still gets its entry; HTMLParser rarely raises
        pass
    fields = parser.finish()
    title = fields.get("headline") or fields.get("title") or f"{FEED_TITLE} — {day.isoformat()}"
    return Edition(day, title, fields.get("deck") or fields.get("paragraph") or "")


def edition_days(root: Path) -> tuple[list[dt.date], list[str]]:
    """The dates of the editions under `root`, newest first, and a warning for each file that is
    named like an edition but is not one. Only the root is looked at: `index.html`, this feed and
    anything in a subdirectory are not editions."""
    days: list[dt.date] = []
    warnings: list[str] = []
    for path in sorted(root.iterdir()):
        match = EDITION_NAME.match(path.name)
        if not match or not path.is_file():
            continue
        try:
            days.append(dt.date(*(int(part) for part in match.groups())))
        except ValueError:
            warnings.append(f"{path.name} is named like an edition but is not a calendar date; left out")
    return sorted(days, reverse=True), warnings


def collect(root: Path) -> tuple[list[Edition], list[str]]:
    days, warnings = edition_days(root)
    return [read_edition(root / f"{day.isoformat()}.html", day) for day in days], warnings


# ----------------------------------------------------------------------------------------------
# Writing the feed.


def text(value: str) -> str:
    """A string as XML text: the controls XML cannot hold are dropped, the rest is escaped."""
    return escape(FORBIDDEN.sub("", value))


def stamp(day: dt.date) -> str:
    return f"{day.isoformat()}T00:00:00Z"


def edition_url(day: dt.date) -> str:
    return f"{SITE_URL}{day.isoformat()}.html"


def render_feed(editions: list[Edition]) -> str:
    """The Atom 1.0 document for these editions, newest first. The same editions give the same text."""
    newest = max((edition.day for edition in editions), default=NO_DATE)
    lines = [
        '<?xml version="1.0" encoding="utf-8"?>',
        '<feed xmlns="http://www.w3.org/2005/Atom">',
        f"  <title>{text(FEED_TITLE)}</title>",
        f"  <subtitle>{text(FEED_SUBTITLE)}</subtitle>",
        f"  <id>{SITE_URL}</id>",
        f'  <link rel="alternate" type="text/html" href="{SITE_URL}"/>',
        f'  <link rel="self" type="application/atom+xml" href="{SITE_URL}{FEED_FILE}"/>',
        f"  <updated>{stamp(newest)}</updated>",
        "  <author>",
        f"    <name>{text(AUTHOR)}</name>",
        "  </author>",
    ]
    for edition in sorted(editions, key=lambda edition: edition.day, reverse=True):
        url = edition_url(edition.day)
        lines += [
            "  <entry>",
            f"    <title>{text(edition.title)}</title>",
            f'    <link rel="alternate" type="text/html" href="{url}"/>',
            f"    <id>{url}</id>",
            f"    <published>{stamp(edition.day)}</published>",
            f"    <updated>{stamp(edition.day)}</updated>",
        ]
        if edition.summary:
            lines.append(f"    <summary>{text(edition.summary)}</summary>")
        lines.append("  </entry>")
    lines.append("</feed>")
    return "\n".join(lines) + "\n"


def write_feed(feed: str, output: Path) -> None:
    with open(output, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(feed)


def describe(editions: list[Edition]) -> str:
    newest = editions[0].day.isoformat()
    return f"{len(editions)} entr{'y' if len(editions) == 1 else 'ies'}, newest {newest}"


# ----------------------------------------------------------------------------------------------
# The command.

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build feed.xml, the Atom feed of The Anomaly Ledger, from the editions.")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parent.parent,
                        help="the directory holding the editions (default: the repository this script is in)")
    parser.add_argument("--output", type=Path, default=None, help=f"where to write the feed (default: <root>/{FEED_FILE})")
    parser.add_argument("--check", action="store_true",
                        help="write nothing; exit 1 when the feed on disk is not what would be written")
    args = parser.parse_args(argv)
    root: Path = args.root
    output: Path = args.output if args.output is not None else root / FEED_FILE

    if not root.is_dir():
        print(f"error: {root} is not a directory", file=sys.stderr)
        return 2
    editions, warnings = collect(root)
    for warning in warnings:
        print(f"warning: {warning}", file=sys.stderr)
    if not editions:
        print(f"error: no edition (a YYYY-MM-DD.html file) under {root}", file=sys.stderr)
        return 2
    feed = render_feed(editions)
    current = output.read_text(encoding="utf-8") if output.is_file() else None

    if args.check:
        if current == feed:
            print(f"{output}: {describe(editions)}; up to date")
            return 0
        state = "missing" if current is None else "out of date"
        print(f"{output} is {state}; the editions give {describe(editions)}. "
              f"Run `python3 scripts/{Path(__file__).name}` and commit the result.", file=sys.stderr)
        return 1

    if current == feed:
        print(f"{output}: {describe(editions)}; unchanged")
        return 0
    write_feed(feed, output)
    print(f"{output}: {describe(editions)}; {'written' if current is None else 'rewritten'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
