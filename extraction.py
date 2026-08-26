import json
import os
import time

from google import genai
from google.genai import errors, types

_client = None
_MODEL = os.environ.get("GEMINI_MODEL", "gemini-flash-latest")


def _get_client() -> genai.Client:
    global _client
    if _client is None:
        _client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
    return _client


def _generate_with_retry(**kwargs):
    delays = [3, 8, 20]
    for attempt, delay in enumerate([0, *delays]):
        if delay:
            time.sleep(delay)
        try:
            return _get_client().models.generate_content(**kwargs)
        except errors.ServerError:
            if attempt == len(delays):
                raise


_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "product_name": {"type": "STRING", "description": "Brand name of the medicine, e.g. 'Crocin 500mg'"},
        "manufacturer": {"type": "STRING"},
        "batch_number": {"type": "STRING"},
        "expiry_date": {"type": "STRING", "description": "As printed on label, e.g. 'MAR 2027' or '03/2027'"},
        "mrp": {"type": "NUMBER", "description": "Maximum Retail Price printed on label, in INR, GST-inclusive"},
        "gst_rate": {"type": "NUMBER", "description": "GST % printed on label, e.g. 0, 5, 12"},
        "unit": {"type": "STRING", "description": "Pack size, e.g. 'strip of 10 tablets', '100ml bottle'"},
        "confidence": {"type": "STRING", "enum": ["high", "medium", "low"]},
    },
    "required": ["product_name", "mrp", "gst_rate", "unit", "confidence"],
}

PROMPT = (
    "Read this medicine (pharmaceutical) product label. Extract the brand name, manufacturer, "
    "batch number, expiry date, MRP, GST rate, and pack size/unit.\n"
    "Notes:\n"
    "- The MRP printed on Indian drug labels is inclusive of GST by law — extract it as-is, "
    "do not attempt to add or remove tax.\n"
    "- Many medicines have 0%, 5%, or 12% GST; if no GST rate is visible on the label, "
    "return 0.\n"
    "- If a field (e.g. batch number, expiry date, manufacturer) is not visible, return an "
    "empty string for it rather than guessing.\n"
    "- If the product name or MRP itself is unclear, make your best guess and set confidence "
    "to 'low'. Prices are in INR."
)


def extract_label(image_bytes: bytes) -> dict:
    response = _generate_with_retry(
        model=_MODEL,
        contents=[
            types.Part.from_bytes(data=image_bytes, mime_type="image/jpeg"),
            PROMPT,
        ],
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=_SCHEMA,
        ),
    )
    return json.loads(response.text)


_PURCHASE_BILL_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "vendor_name": {"type": "STRING", "description": "Name of the selling wholesaler/company, printed at the top of the bill"},
        "invoice_number": {"type": "STRING"},
        "date": {"type": "STRING", "description": "As printed on the bill"},
        "line_items": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "product_name": {"type": "STRING"},
                    "batch_number": {"type": "STRING"},
                    "expiry_date": {"type": "STRING", "description": "As printed, e.g. '2/28' meaning Feb 2028"},
                    "quantity": {"type": "NUMBER", "description": "Qty column value"},
                    "mrp": {"type": "NUMBER", "description": "Printed MRP/NMRP column, GST-inclusive retail price"},
                    "purchase_rate": {"type": "NUMBER", "description": "NET column — this shop's purchase cost per unit, after GST/discount"},
                    "gst_rate": {"type": "NUMBER", "description": "GST % column for this line, e.g. 0, 5, 12"},
                    "amount": {"type": "NUMBER", "description": "AMOUNT column — line subtotal"},
                },
                "required": ["product_name", "quantity", "purchase_rate", "gst_rate"],
            },
        },
        "confidence": {"type": "STRING", "enum": ["high", "medium", "low"]},
    },
    "required": ["vendor_name", "line_items", "confidence"],
}

PURCHASE_BILL_PROMPT = (
    "Read this GST purchase invoice from a pharmaceutical wholesaler/distributor to a medicine shop. "
    "It's a tabular bill listing multiple products bought as stock. Extract the vendor's name and the "
    "line-item table.\n"
    "Column mapping notes for this kind of bill:\n"
    "- 'Qty' is the quantity purchased.\n"
    "- 'NET' is the final per-unit purchase cost the shop actually pays, after discount and GST — "
    "use this column for purchase_rate, NOT the 'RATE' column (which is pre-GST) and NOT the MRP.\n"
    "- 'MRP' or 'NMRP' is the printed retail price (GST-inclusive) — separate from purchase_rate.\n"
    "- 'GST' column is the tax percentage for that line (may be 0).\n"
    "- 'AMOUNT' is that line's subtotal (RATE × Qty, before GST) — do not confuse with NET.\n"
    "- Batch and expiry are usually short codes (e.g. batch 'XDC0169', expiry '10/27' meaning Oct 2027) — "
    "extract as printed, empty string if not visible.\n"
    "- Skip header/footer rows (GST summary, grand total, terms) — only extract actual product rows.\n"
    "If the whole bill or specific fields are hard to read, do your best and set confidence to 'low'."
)


def extract_purchase_bill(image_bytes: bytes) -> dict:
    response = _generate_with_retry(
        model=_MODEL,
        contents=[
            types.Part.from_bytes(data=image_bytes, mime_type="image/jpeg"),
            PURCHASE_BILL_PROMPT,
        ],
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=_PURCHASE_BILL_SCHEMA,
        ),
    )
    return json.loads(response.text)
