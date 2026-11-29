"""PDF parsing using pdfplumber."""
from __future__ import annotations
import hashlib, io
from typing import Dict, Any
try:
    import pdfplumber
    HAS_PDF = True
except ImportError:
    HAS_PDF = False

def parse_filing(pdf_bytes: bytes) -> Dict[str, Any]:
    if not HAS_PDF: return {"parse_failed": True, "reason": "pdfplumber not installed"}
    try:
        text_parts = []
        with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
            for page in pdf.pages:
                tables = page.extract_tables()
                if tables:
                    for t in tables: text_parts.append(" | ".join(str(cell) for row in t for cell in row if cell))
                text_parts.append(page.extract_text() or "")
        return {"parse_failed": False, "text": "\n".join(text_parts), "artefact_sha256": hashlib.sha256(pdf_bytes).hexdigest(), "attachment_parsed": True}
    except Exception as e:
        return {"parse_failed": True, "reason": str(e)}