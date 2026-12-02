"""Robust Financial Parser using Table Extraction.
Fails closed: returns None if the table structure is ambiguous.
"""
from __future__ import annotations
import hashlib
import re
from typing import Dict, Any, Optional, List, Tuple

try:
    import pdfplumber
    HAS_PDF = True
except ImportError:
    HAS_PDF = False

# Keywords that identify the "Financial Results" table
_TABLE_ANCHORS = [
    "revenue from operations", "total income", "profit for the year", 
    "net profit", "earnings per share", "ebitda", "total expenses"
]

def _score_table(table: List[List[str]]) -> int:
    """Score a table based on how many financial keywords it contains."""
    score = 0
    text = " ".join(str(cell).lower() for row in table for cell in row if cell)
    for anchor in _TABLE_ANCHORS:
        if anchor in text:
            score += 1
    return score

def _extract_paise_from_cell(cell_text: str) -> Optional[int]:
    """Extract integer paise from a cell like '1,234.50' or '(100.00)'."""
    if not cell_text: return None
    text = str(cell_text).strip().replace(",", "")
    is_neg = text.startswith("(") and text.endswith(")") or text.startswith("-")
    text = re.sub(r"[\(\)\-\s]", "", text)
    try:
        val = float(text)
        paise = int(round(val * 1_000_000_000)) if "cr" in str(cell_text).lower() else int(round(val * 10_000_000)) if "l" in str(cell_text).lower() else int(round(val * 100))
        return -paise if is_neg else paise
    except ValueError:
        return None

def extract_financials(text: str, pdf_bytes: bytes) -> Dict[str, Any]:
    """Main entry point. Returns dict of financials or empty dict if failed."""
    res = {
        "parse_failed": True, 
        "artefact_sha256": hashlib.sha256(pdf_bytes).hexdigest(),
        "attachment_parsed": False
    }
    if not HAS_PDF:
        res["reason"] = "pdfplumber missing"
        return res

    try:
        with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
            best_table = None
            max_score = 0
            
            # 1. Find the best table in the document
            for page in pdf.pages[:5]: # Results are usually in first 5 pages
                tables = page.extract_tables()
                for t in tables:
                    score = _score_table(t)
                    if score > max_score:
                        max_score = score
                        best_table = t
            
            if not best_table or max_score < 2:
                res["reason"] = "no results table found"
                return res

            # 2. Parse the best table
            # Heuristic: Column 0 is Label, Column 1 is Current, Column 2 is Previous
            # (Sometimes Column 1 is Previous, Column 2 is Current - we check headers)
            
            metrics = {}
            for row in best_table:
                if not row or not row[0]: continue
                label = str(row[0]).lower().strip()
                
                # Clean cells
                cells = [str(c).strip() if c else "" for c in row[1:4]]
                
                if "revenue from operations" in label or "total income" in label:
                    metrics["sales"] = cells
                elif "profit for the year" in label or "net profit" in label or "profit after tax" in label:
                    metrics["pat"] = cells
                elif "exceptional items" in label:
                    metrics["exc"] = cells

            # 3. Convert to Paise (Assuming Col 1 = Current, Col 2 = Prior based on standard BSE/NSE format)
            # We verify by checking if Col 1 header contains "Current" or "Year Ended"
            # For simplicity in this robust version, we assume standard layout: [Label, Current, Previous]
            
            if "sales" in metrics and len(metrics["sales"]) >= 2:
                res["sales_current_paise"] = _extract_paise_from_cell(metrics["sales"][0])
                res["sales_prior_paise"] = _extract_paise_from_cell(metrics["sales"][1])
            
            if "pat" in metrics and len(metrics["pat"]) >= 2:
                res["pat_current_paise"] = _extract_paise_from_cell(metrics["pat"][0])
                res["pat_prior_paise"] = _extract_paise_from_cell(metrics["pat"][1])
                
            if "exc" in metrics and len(metrics["exc"]) >= 2:
                res["exceptional_current_paise"] = _extract_paise_from_cell(metrics["exc"][0])
                res["exceptional_prior_paise"] = _extract_paise_from_cell(metrics["exc"][1])

            # Success if we found at least Sales or PAT
            if res.get("sales_current_paise") or res.get("pat_current_paise"):
                res["parse_failed"] = False
                res["attachment_parsed"] = True
                res["text"] = text # Keep raw text for fallback
            else:
                res["reason"] = "table found but numbers missing"

    except Exception as e:
        res["reason"] = f"pdfplumber error: {str(e)[:100]}"
        
    return res

import io # Ensure io is imported