# handler.py
import json
import hashlib
import hmac
import re
import datetime
import decimal
import statistics
import urllib.parse
from typing import Dict, Any, Tuple, Optional

# Optional live API sync
try:
    import httpx  # pragma: no cover
except Exception:  # pragma: no cover
    httpx = None  # type: ignore

# ---------- Constants ----------
_TWO_PLACES = decimal.Decimal("0.01")
_FIXED_FEDERAL_TAX = decimal.Decimal("20.00")  # fixed administrative tax when federal taxes apply

# ---------- Domain helpers ----------
def _mod11(value: str) -> bool:
    """Validate Brazilian CPF/CNPJ using Mod‑11."""
    digits = [int(d) for d in re.sub(r"\D", "", value)]
    if len(digits) not in (11, 14):
        return False
    weights = list(range(len(digits) - 1, 1, -1))
    sum_prod = sum(d * w for d, w in zip(digits[:-2], weights))
    check = (sum_prod * 10) % 11
    return check == digits[-2] and check == digits[-1]


def _crc16_ccitt(data: bytes) -> str:
    """CRC‑16‑CCITT (XModem) for PIX BRCode."""
    crc = 0x0000
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            if crc & 0x8000:
                crc = (crc << 1) ^ 0x1021
            else:
                crc <<= 1
            crc &= 0xFFFF
    return f"{crc:04X}"


def _hmac_sha256(secret: str, message: str) -> str:
    """Return HMAC‑SHA256 hex digest."""
    return hmac.new(secret.encode(), message.encode(), hashlib.sha256).hexdigest()


# ---------- Action implementations ----------
def _calculate_retention_release(payload: Dict[str, Any]) -> Dict[str, Any]:
    """
    Calculate the amount retained from a contract, apply optional federal taxes,
    and return a detailed breakdown.
    """
    contract = decimal.Decimal(str(payload["contract_value"]))
    retention_pct = decimal.Decimal(str(payload["retention_percent"]))
    retention = (contract * retention_pct / decimal.Decimal("100")).quantize(_TWO_PLACES)

    taxes: Dict[str, decimal.Decimal] = {}
    net_retention = retention

    if retention > 0 and payload.get("include_federal_tax"):
        # Federal tax rates (simplified)
        rates = {
            "ISS": decimal.Decimal("0.02"),
            "IRRF": decimal.Decimal("0.015"),
            "CSLL": decimal.Decimal("0.01"),
            "PIS": decimal.Decimal("0.0065"),
            "COFINS": decimal.Decimal("0.0315"),
        }
        for name, rate in rates.items():
            taxes[name] = (retention * rate).quantize(_TWO_PLACES)

        # Add a fixed administrative tax (e.g., emissão de NFS‑e)
        taxes["FIXED"] = _FIXED_FEDERAL_TAX

        total_taxes = sum(taxes.values())
        net_retention = (retention - total_taxes).quantize(_TWO_PLACES)

    return {
        "retention_amount": float(retention),
        "taxes": {k: float(v) for k, v in taxes.items()},
        "net_retention": float(net_retention),
    }


def _simulate_late_fee(payload: Dict[str, Any]) -> Dict[str, Any]:
    """
    Simulate the late‑fee (fixed multa + pro‑rata juros) for a delayed payment.
    """
    contract = decimal.Decimal(str(payload["contract_value"]))
    fixed_pct = decimal.Decimal(str(payload["late_fee_fixed_percent"]))
    days_late = int(payload["days_late"])
    monthly_rate = decimal.Decimal(str(payload["monthly_interest_rate"])) / decimal.Decimal("100")

    fixed_fee = (contract * fixed_pct / decimal.Decimal("100")).quantize(_TWO_PLACES)
    # Pro‑rata interest based on 30‑day month
    interest = (contract * monthly_rate * decimal.Decimal(days_late) / decimal.Decimal("30")).quantize(_TWO_PLACES)
    total = (fixed_fee + interest).quantize(_TWO_PLACES)

    return {
        "fixed_fee": float(fixed_fee),
        "interest": float(interest),
        "total_late_fee": float(total),
    }


def _generate_pix_recovery_qr(payload: Dict[str, Any]) -> Dict[str, Any]:
    """
    Generate a simplified PIX BRCode for instant recovery of a refused card payment.
    """
    amount = decimal.Decimal(str(payload["contract_value"])).quantize(_TWO_PLACES)
    key = payload.get("pix_key", "12345678901234567890123456789012")
    description = payload.get("description", "Recuperação de Cartão Recusado")
    # Build BRCode (simplified, following the EMV® QR Code spec)
    # 00 – Payload Format Indicator, 01 – Point of Initiation Method, 26 – Merchant Account Info,
    # 52 – Merchant Category Code, 53 – Transaction Currency, 58 – Country Code,
    # 59 – Merchant Name, 60 – Merchant City, 62 – Additional Data Field Template, 63 – CRC
    brcode = (
        f"000201010212"
        f"26{len('BR.GOV.BCB.PIX')+4:02d}BR.GOV.BCB.PIX"
        f"01{len(key):02d}{key}"
        f"52040000"
        f"5303986"
        f"5802BR"
        f"59{len(description):02d}{description}"
        f"60{len('BR'):02d}BR"
        f"62{len('05')+len(str(int(amount*100))):02d}05{int(amount*100)}"
        f"6304"
    )
    crc = _crc16_ccitt(brcode.encode())
    full_br = brcode + crc
    return {"pix_br_code": full_br, "amount": float(amount)}


# ---------- Main dispatcher ----------
def execute_action(action: str, payload: Dict[str, Any], tenant_ctx: Dict[str, Any]) -> Dict[str, Any]:
    """
    Execute a domain action and optionally embed an Asaas sync stub.
    """
    if not isinstance(payload, dict):
        raise ValueError("payload must be a dict")
    if not isinstance(action, str):
        raise ValueError("action must be a string")

    # Dispatch
    if action == "calculate_retention_release":
        result = _calculate_retention_release(payload)
    elif action == "simulate_late_fee":
        result = _simulate_late_fee(payload)
    elif action == "generate_pix_recovery_qr":
        result = _generate_pix_recovery_qr(payload)
    else:
        raise ValueError(f"Unknown action: {action}")

    # Optional Asaas sync structure (offline‑safe)
    access_token = tenant_ctx.get("access_token")
    if access_token:
        result["asaas_sync"] = {
            "endpoint": "https://api.asaas.com/v3/sync",
            "headers": {"Authorization": f"Bearer {access_token}"},
            "payload": payload,
        }

    return result


# ---------- Webhook handler ----------
def handle_webhook(event_type: str, payload: Dict[str, Any], tenant_ctx: Dict[str, Any]) -> Dict[str, Any]:
    """
    Classify Asaas webhook events, invoke the appropriate action, and return a
    structured response indicating handling status.
    """
    handled = False
    action_name: Optional[str] = None
    action_payload: Optional[Dict[str, Any]] = None

    # Payment failure / overdue
    if event_type in {"invoice.payment_failed", "PAYMENT_OVERDUE"}:
        handled = True
        action_name = "simulate_late_fee"
        action_payload = {
            "contract_value": payload.get("value", 0),
            "days_late": payload.get("days_late", 0),
            "monthly_interest_rate": payload.get("interest_rate", 1.0),
            "late_fee_fixed_percent": payload.get("late_fee_percent", 2.0),
        }

    # Successful order – calculate retention release
    elif event_type in {"orders/paid", "order.created"}:
        handled = True
        action_name = "calculate_retention_release"
        action_payload = {
            "contract_value": payload.get("value", 0),
            "retention_percent": payload.get("retention_percent", 5.0),
            "include_federal_tax": payload.get("include_federal_tax", True),
        }

    # PIX payment received – generate recovery QR (fallback scenario)
    elif event_type == "pix.payment_received":
        handled = True
        action_name = "generate_pix_recovery_qr"
        action_payload = {
            "contract_value": payload.get("value", 0),
            "pix_key": payload.get("pix_key"),
            "description": payload.get("description"),
        }

    result: Dict[str, Any] = {"handled": handled, "event_type": event_type}
    if handled and action_name and action_payload:
        result.update(execute_action(action_name, action_payload, tenant_ctx))
    return result