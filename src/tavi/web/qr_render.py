from __future__ import annotations

import base64
import io

import segno

from tavi.domain.errors import ValidationError


def render_qr_data_uri(qr_payload: str) -> str:
    """Render a CoDi QR string to a self-contained SVG data URI (zero external scripts)."""
    cleaned = qr_payload.strip()
    if not cleaned:
        raise ValidationError("QR payload cannot be empty")
    try:
        qr = segno.make(cleaned, error="m")
    except segno.DataOverflowError as exc:
        raise ValidationError("QR payload exceeds maximum QR capacity") from exc
    buf = io.BytesIO()
    qr.save(buf, kind="svg", scale=6, border=2, xmldecl=False)
    encoded = base64.b64encode(buf.getvalue()).decode("ascii")
    return f"data:image/svg+xml;base64,{encoded}"
