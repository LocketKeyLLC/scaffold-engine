"""§17.2635 — PDF text extraction in a child process that is killed on timeout.

pypdf / pdfplumber can spin for minutes on a crafted xref or content stream. Run
in ``asyncio.to_thread`` under ``wait_for``, a timed-out parse kept its worker of
the shared default executor busy until the library returned — the same pool the
Milvus search fan-out, the reranker and net_guard's getaddrinfo queue on — so a
few hostile PDFs stalled RAG engine-wide while research reported a clean
timeout. ``research_extractors._bounded_extract`` now runs this file as a child
(``python -I <this file> pypdf|plumber``, the PDF on stdin, ``{"text","pages"}``
JSON on stdout) and kills it at the deadline.

This module imports nothing from ``app`` so the child starts with only the PDF
libraries; ``research_extractors`` re-exports the two extractors.
"""
from __future__ import annotations

import io
import json
import logging
import sys

logger = logging.getLogger("scaffold.research.pdf")


def extract_pypdf(pdf_bytes: bytes) -> tuple[str, int]:
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(pdf_bytes))
    pages = len(reader.pages)
    parts = []
    for page in reader.pages:
        try:
            t = page.extract_text() or ""
            if t.strip():
                parts.append(t)
        except Exception as e:
            logger.debug("pypdf_page_fail: error=%s", e)
    return ("\n\n".join(parts), pages)


def extract_pdfplumber(pdf_bytes: bytes) -> tuple[str, int]:
    import pdfplumber

    parts = []
    pages = 0
    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        pages = len(pdf.pages)
        for page in pdf.pages:
            try:
                t = page.extract_text() or ""
                if t.strip():
                    parts.append(t)
            except Exception as e:
                logger.debug("pdfplumber_page_fail: error=%s", e)
    return ("\n\n".join(parts), pages)


EXTRACTORS = {"pypdf": extract_pypdf, "plumber": extract_pdfplumber}


def main(argv: list[str]) -> int:
    if len(argv) != 2 or argv[1] not in EXTRACTORS:
        sys.stderr.write(f"usage: pdf_extract_worker.py {'|'.join(EXTRACTORS)}\n")
        return 2
    text, pages = EXTRACTORS[argv[1]](sys.stdin.buffer.read())
    sys.stdout.write(json.dumps({"text": text, "pages": pages}))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
