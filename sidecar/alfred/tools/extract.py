"""Turn a downloaded page or PDF, or files on this Mac, into text.

Run as a script in a separate process, so a file built to crash or stall a parser can't take
Alfred with it. Reads a download, or a list of paths, from stdin and writes JSON to stdout.
Imports nothing from Alfred, which keeps it quick to start.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from typing import Any

# Far more than is ever shown to the model, so that `find` can search a long document.
MAX_EXTRACTED_CHARS = 2_000_000


def extract_html(data: bytes, charset: str) -> dict[str, Any]:
    """Return the title, date and main text of a web page, as Markdown."""
    import trafilatura
    from htmldate import find_date

    source: bytes | str = data
    if charset:
        try:
            source = data.decode(charset, errors="replace")
        except LookupError:
            pass
    metadata = trafilatura.extract_metadata(source, extensive=False)
    # Only a date the page states about itself. Dates elsewhere are often about something else.
    page = source if isinstance(source, str) else source.decode("utf-8", errors="replace")
    head = re.search(r"<head\b.*?</head\s*>", page, re.IGNORECASE | re.DOTALL)
    date = find_date(f"<html>{head[0]}<body></body></html>", extensive_search=False) if head else ""
    text = trafilatura.extract(
        source, output_format="markdown", include_comments=False, include_tables=True
    )
    return {
        "title": (metadata.title if metadata else None) or "",
        "date": date or "",
        "text": (text or "")[:MAX_EXTRACTED_CHARS],
        "has_script": b"<script" in data.lower(),
    }


def extract_pdf(data: bytes) -> dict[str, Any]:
    """Return the title and the text of each page of a PDF, using macOS's own reader."""
    from Foundation import NSData
    from Quartz import PDFDocument, PDFDocumentTitleAttribute

    document = PDFDocument.alloc().initWithData_(NSData.dataWithBytes_length_(data, len(data)))
    if document is None:
        return {"error": "damaged"}
    if document.isLocked():
        return {"error": "locked"}
    pages: list[str] = []
    total = 0
    for index in range(document.pageCount()):
        page = document.pageAtIndex_(index)
        text = str((page.string() if page is not None else None) or "").strip()
        pages.append(text)
        total += len(text)
        if total > MAX_EXTRACTED_CHARS:
            break
    attributes = document.documentAttributes() or {}
    return {"title": str(attributes.get(PDFDocumentTitleAttribute) or ""), "pages": pages}


def extract_file(path: str) -> dict[str, Any]:
    """Return the text of a file, by page for PDFs, or why it can't be read."""
    suffix = path.rsplit(".", 1)[-1].lower()
    if suffix == "pdf":
        with open(path, "rb") as handle:
            return extract_pdf(handle.read())
    if suffix in {"docx", "doc", "rtf", "odt", "html", "htm"}:
        # macOS's own converter. -noload stops a page from fetching anything.
        done = subprocess.run(
            ["/usr/bin/textutil", "-convert", "txt", "-noload", "-encoding", "UTF-8", "-stdout", path],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=15,
            check=False,
        )
        if done.returncode != 0:
            return {"error": "damaged"}
        return {"text": done.stdout.decode("utf-8", errors="replace")[:MAX_EXTRACTED_CHARS]}
    with open(path, "rb") as handle:
        data = handle.read(MAX_EXTRACTED_CHARS)
    if b"\0" in data[:8192] and not data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return {"error": "unsupported"}
    utf16 = data.startswith((b"\xff\xfe", b"\xfe\xff"))
    return {"text": data.decode("utf-16" if utf16 else "utf-8", errors="replace")}


def extract_files() -> None:
    """Read each path on stdin, writing one line of JSON as soon as it is done.

    If this process is stopped, the lines show which files were finished.
    """
    for path in json.load(sys.stdin):
        try:
            result = extract_file(path)
        except Exception as exc:  # One bad file must not stop the others.
            result = {"error": type(exc).__name__}
        sys.stdout.write(json.dumps({"path": path, **result}) + "\n")
        sys.stdout.flush()


def main() -> None:
    kind, charset = sys.argv[1], sys.argv[2]
    if kind == "files":
        extract_files()
        return
    data = sys.stdin.buffer.read()
    result = extract_pdf(data) if kind == "pdf" else extract_html(data, charset)
    sys.stdout.buffer.write(json.dumps(result).encode("ascii"))


if __name__ == "__main__":
    main()
