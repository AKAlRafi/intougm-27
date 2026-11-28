"""Small EMVCo/QRIS payload helpers for QRIS MPM checkout."""

from __future__ import annotations

import base64
from io import BytesIO


class QRISError(ValueError):
    """Raised when a QRIS payload is malformed or cannot be converted safely."""


def crc16_ccitt(data: str | bytes) -> str:
    """Return CRC-16/CCITT-FALSE (poly 0x1021, init 0xFFFF) as 4 uppercase hex chars."""
    raw = data.encode("ascii") if isinstance(data, str) else data
    crc = 0xFFFF
    for byte in raw:
        crc ^= byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
    return f"{crc:04X}"


def _parse_tlv(payload: str) -> list[tuple[str, str]]:
    if not isinstance(payload, str) or not payload or not payload.isascii():
        raise QRISError("Payload QRIS harus berupa teks ASCII yang tidak kosong.")
    fields: list[tuple[str, str]] = []
    offset = 0
    while offset < len(payload):
        if offset + 4 > len(payload):
            raise QRISError("Payload QRIS terpotong pada bagian tag/length.")
        tag, length_text = payload[offset : offset + 2], payload[offset + 2 : offset + 4]
        if not tag.isdigit() or not length_text.isdigit():
            raise QRISError("Format tag QRIS tidak valid.")
        length = int(length_text)
        offset += 4
        value = payload[offset : offset + length]
        if len(value) != length:
            raise QRISError(f"Panjang data tag {tag} tidak sesuai.")
        fields.append((tag, value))
        offset += length
    return fields


def _serialize(fields: list[tuple[str, str]]) -> str:
    result = []
    for tag, value in fields:
        if len(tag) != 2 or not tag.isdigit() or not value.isascii() or len(value) > 99:
            raise QRISError("Isi payload melebihi format TLV QRIS.")
        result.append(f"{tag}{len(value):02d}{value}")
    return "".join(result)


def validate_static_payload(payload: str) -> str:
    """Validate a static QRIS payload and its trailing CRC, returning its trimmed form."""
    payload = payload.strip()
    fields = _parse_tlv(payload)
    if not fields or fields[0] != ("00", "01"):
        raise QRISError("Payload QRIS tidak memiliki format indicator EMVCo yang dikenal.")
    if fields[-1][0] != "63" or len(fields[-1][1]) != 4:
        raise QRISError("Payload QRIS harus diakhiri tag CRC 63 sepanjang 4 karakter.")
    if sum(tag == "63" for tag, _ in fields) != 1:
        raise QRISError("Payload QRIS memiliki tag CRC yang tidak valid.")
    if fields[-1][1].upper() != crc16_ccitt(payload[:-4]):
        raise QRISError("CRC payload QRIS tidak cocok. Pastikan string disalin utuh dari PJP.")
    if not any(26 <= int(tag) <= 51 for tag, _ in fields if tag.isdigit()):
        raise QRISError("Payload tidak memuat data merchant QRIS.")
    if not any(tag == "58" and value == "ID" for tag, value in fields):
        raise QRISError("Payload QRIS tidak menunjukkan negara Indonesia (tag 58=ID).")
    poi = [value for tag, value in fields if tag == "01"]
    if poi != ["11"]:
        raise QRISError("QRIS_STATIC_PAYLOAD harus berupa QRIS statis (tag 01=11).")
    return payload


def build_dynamic_payload(static_payload: str, amount: int) -> str:
    """Convert a validated static payload to amount-bearing dynamic MPM and recalculate CRC."""
    payload = validate_static_payload(static_payload)
    if isinstance(amount, bool) or not isinstance(amount, int) or amount <= 0:
        raise QRISError("Nominal QRIS harus berupa bilangan rupiah bulat positif.")
    fields = _parse_tlv(payload)[:-1]
    converted: list[tuple[str, str]] = []
    saw_poi = saw_currency = False
    for tag, value in fields:
        if tag == "01":
            value = "12"
            saw_poi = True
        if tag == "54":
            continue
        converted.append((tag, value))
        if tag == "53":
            saw_currency = value == "360"
            if not saw_currency:
                raise QRISError("QRIS harus menggunakan mata uang IDR (tag 53=360).")
            converted.append(("54", str(amount)))
    if not saw_poi:
        raise QRISError("Tag metode inisiasi QRIS (01) tidak ditemukan.")
    if not saw_currency:
        raise QRISError("Tag mata uang IDR (53=360) tidak ditemukan.")
    unsigned = _serialize(converted) + "6304"
    return unsigned + crc16_ccitt(unsigned)


def qr_data_uri(payload: str) -> str:
    """Render a QRIS payload as a PNG data URI."""
    try:
        import qrcode
        from qrcode.constants import ERROR_CORRECT_M
    except ImportError as exc:  # pragma: no cover - depends on deployment installation
        raise QRISError("Pustaka QR belum terpasang. Pasang dependensi requirements.txt.") from exc
    image = qrcode.make(payload, error_correction=ERROR_CORRECT_M, box_size=8, border=4)
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")
