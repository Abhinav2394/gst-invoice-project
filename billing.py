import os
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import date

import httpx


@dataclass
class InvoiceLineItem:
    product_name: str
    mrp: float  # GST-inclusive, as printed on the label
    quantity: float
    gst_rate: float


@dataclass
class InvoiceResult:
    invoice_id: str
    invoice_number: str
    total_amount: float
    gst_amount: float


@dataclass
class PurchaseLineItem:
    product_name: str
    quantity: float
    purchase_rate: float  # cost per unit paid to the vendor, before GST
    mrp: float  # printed retail price, used as the sales rate for new items
    batch_number: str = ""
    expiry_date: str = ""

    def batch_description(self) -> str:
        parts = []
        if self.batch_number:
            parts.append(f"Batch: {self.batch_number}")
        if self.expiry_date:
            parts.append(f"Exp: {self.expiry_date}")
        return ", ".join(parts)


@dataclass
class StockUpdateResult:
    product_name: str
    is_new_item: bool
    added_quantity: float
    stock_on_hand: float


class BillingProvider(ABC):
    @abstractmethod
    def create_invoice(self, items: list[InvoiceLineItem]) -> InvoiceResult:
        ...

    def get_invoice_pdf(self, invoice_id: str) -> bytes | None:
        return None

    @abstractmethod
    def record_purchase(
        self, vendor_name: str, items: list[PurchaseLineItem]
    ) -> list[StockUpdateResult]:
        ...


class MockBillingProvider(BillingProvider):
    """Placeholder until Zoho Books integration is wired in. Logs instead of calling a real API."""

    def __init__(self):
        self._counter = 0

    def create_invoice(self, items: list[InvoiceLineItem]) -> InvoiceResult:
        self._counter += 1
        total = 0.0
        gst_amount = 0.0
        for item in items:
            line_total = round(item.mrp * item.quantity, 2)
            # MRP is GST-inclusive, so back out the tax portion instead of adding it on top
            taxable_value = line_total / (1 + item.gst_rate / 100)
            total += line_total
            gst_amount += round(line_total - taxable_value, 2)
            print(
                f"[MockBillingProvider] {item.product_name} x{item.quantity} "
                f"@ MRP ₹{item.mrp} (incl. {item.gst_rate}% GST) = ₹{line_total}"
            )
        invoice_number = f"MOCK-{self._counter:04d}"
        return InvoiceResult(
            invoice_id=invoice_number,
            invoice_number=invoice_number,
            total_amount=round(total, 2),
            gst_amount=round(gst_amount, 2),
        )

    def record_purchase(
        self, vendor_name: str, items: list[PurchaseLineItem]
    ) -> list[StockUpdateResult]:
        results = []
        for item in items:
            print(f"[MockBillingProvider] Stocked {item.product_name} x{item.quantity} from {vendor_name}")
            results.append(
                StockUpdateResult(
                    product_name=item.product_name,
                    is_new_item=True,
                    added_quantity=item.quantity,
                    stock_on_hand=item.quantity,
                )
            )
        return results


class ZohoBooksProvider(BillingProvider):
    """Creates real GST invoices via the Zoho Books API (India DC)."""

    ACCOUNTS_BASE = "https://accounts.zoho.in"
    API_BASE = "https://www.zohoapis.in/books/v3"
    DEFAULT_CUSTOMER_NAME = "Walk-in Customer"

    def __init__(self):
        self._client_id = os.environ["ZOHO_CLIENT_ID"]
        self._client_secret = os.environ["ZOHO_CLIENT_SECRET"]
        self._refresh_token = os.environ["ZOHO_REFRESH_TOKEN"]
        self._org_id = os.environ["ZOHO_ORG_ID"]
        self._access_token = None
        self._access_token_expiry = 0.0
        self._customer_id = None
        self._tax_id_by_rate = {}

    def _get_access_token(self) -> str:
        if self._access_token and time.monotonic() < self._access_token_expiry:
            return self._access_token

        resp = httpx.post(
            f"{self.ACCOUNTS_BASE}/oauth/v2/token",
            data={
                "refresh_token": self._refresh_token,
                "client_id": self._client_id,
                "client_secret": self._client_secret,
                "grant_type": "refresh_token",
            },
            timeout=15,
        )
        resp.raise_for_status()
        payload = resp.json()
        self._access_token = payload["access_token"]
        # Refresh a bit early to avoid using a token that expires mid-request.
        self._access_token_expiry = time.monotonic() + payload["expires_in"] - 60
        return self._access_token

    def _request(self, method: str, path: str, **kwargs) -> dict:
        headers = kwargs.pop("headers", {})
        headers["Authorization"] = f"Zoho-oauthtoken {self._get_access_token()}"
        params = kwargs.pop("params", {})
        params["organization_id"] = self._org_id
        resp = httpx.request(
            method, f"{self.API_BASE}{path}", headers=headers, params=params, timeout=15, **kwargs
        )
        resp.raise_for_status()
        return resp.json()

    def _get_or_create_customer_id(self) -> str:
        if self._customer_id:
            return self._customer_id

        found = self._request(
            "GET", "/contacts", params={"contact_name": self.DEFAULT_CUSTOMER_NAME}
        )
        contacts = found.get("contacts", [])
        if contacts:
            self._customer_id = contacts[0]["contact_id"]
            return self._customer_id

        created = self._request(
            "POST", "/contacts", json={"contact_name": self.DEFAULT_CUSTOMER_NAME}
        )
        self._customer_id = created["contact"]["contact_id"]
        return self._customer_id

    def create_invoice(self, items: list[InvoiceLineItem]) -> InvoiceResult:
        # Seller isn't GST-registered: GST is already embedded in the label MRP by the
        # manufacturer, so this is a Bill of Supply, not a tax invoice. Send Zoho a plain
        # amount per line with no tax fields, and compute the embedded GST locally for display only.
        customer_id = self._get_or_create_customer_id()
        payload = {
            "customer_id": customer_id,
            "line_items": [
                {"name": item.product_name, "rate": item.mrp, "quantity": item.quantity}
                for item in items
            ],
        }
        created = self._request("POST", "/invoices", json=payload)
        invoice = created["invoice"]

        gst_amount = 0.0
        for item, line in zip(items, invoice["line_items"]):
            line_total = line["item_total"]
            taxable_value = line_total / (1 + item.gst_rate / 100)
            gst_amount += round(line_total - taxable_value, 2)

        return InvoiceResult(
            invoice_id=invoice["invoice_id"],
            invoice_number=invoice["invoice_number"],
            total_amount=invoice["total"],
            gst_amount=round(gst_amount, 2),
        )

    def get_invoice_pdf(self, invoice_id: str) -> bytes:
        headers = {"Authorization": f"Zoho-oauthtoken {self._get_access_token()}"}
        resp = httpx.get(
            f"{self.API_BASE}/invoices/{invoice_id}",
            headers=headers,
            params={"organization_id": self._org_id, "accept": "pdf"},
            timeout=15,
        )
        resp.raise_for_status()
        return resp.content

    def _find_item_id(self, product_name: str) -> str | None:
        found = self._request("GET", "/items", params={"name": product_name})
        items = found.get("items", [])
        return items[0]["item_id"] if items else None

    def record_purchase(
        self, vendor_name: str, items: list[PurchaseLineItem]
    ) -> list[StockUpdateResult]:
        today = date.today().isoformat()
        results = []
        for item in items:
            existing_item_id = self._find_item_id(item.product_name)
            if existing_item_id is None:
                created = self._request(
                    "POST",
                    "/items",
                    json={
                        "name": item.product_name,
                        "rate": item.mrp or item.purchase_rate,
                        "purchase_rate": item.purchase_rate,
                        "item_type": "inventory",
                        "initial_stock": item.quantity,
                        "initial_stock_rate": item.purchase_rate,
                        "description": item.batch_description(),
                    },
                )
                stock_on_hand = created["item"]["stock_on_hand"]
                results.append(
                    StockUpdateResult(
                        product_name=item.product_name,
                        is_new_item=True,
                        added_quantity=item.quantity,
                        stock_on_hand=stock_on_hand,
                    )
                )
                continue

            self._request(
                "POST",
                "/inventoryadjustments",
                json={
                    "date": today,
                    "reason": f"Purchase from {vendor_name}"[:100],
                    "adjustment_type": "quantity",
                    "line_items": [
                        {
                            "item_id": existing_item_id,
                            "quantity_adjusted": item.quantity,
                            "description": item.batch_description(),
                        }
                    ],
                },
            )
            fetched = self._request(
                "PUT", f"/items/{existing_item_id}", json={"purchase_rate": item.purchase_rate}
            )
            results.append(
                StockUpdateResult(
                    product_name=item.product_name,
                    is_new_item=False,
                    added_quantity=item.quantity,
                    stock_on_hand=fetched["item"]["stock_on_hand"],
                )
            )
        return results
