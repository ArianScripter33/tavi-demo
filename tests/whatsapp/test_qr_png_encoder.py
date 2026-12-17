from __future__ import annotations

import struct
import zlib

import pytest
import segno

from tavi.whatsapp.service import _render_qr_rgb8_png

pytestmark = pytest.mark.whatsapp

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_CODI_PAYLOAD_120 = (
    '{"TYP":20,"v":{"DEV":"20261213123456/01"},'
    '"ic":{"IDC":"a1b2c3d4e5f6g7h8","SER":1234,"ENC":"abcdef0123456789ABCDEF0123"}}'
)
_CODI_PAYLOAD_218 = (
    '{"TYP":20,"v":{"DEV":"20261213123456/01"},'
    '"ic":{"IDC":"a1b2c3d4e5f6g7h8i9j0k1l2","SER":123456,'
    '"ENC":"abcdef0123456789ABCDEF0123456789abcdef0123456789ABCDEF0123456789'
    'abcdef0123456789ABCDEF0123456789abcdef0123456789AB"}}'
)


def _parse_png_chunks(png_bytes: bytes) -> dict[bytes, bytes]:
    assert png_bytes.startswith(_PNG_SIGNATURE)
    pos = len(_PNG_SIGNATURE)
    chunks: dict[bytes, bytes] = {}
    while pos < len(png_bytes):
        length = struct.unpack(">I", png_bytes[pos : pos + 4])[0]
        pos += 4
        chunk_type = png_bytes[pos : pos + 4]
        pos += 4
        data = png_bytes[pos : pos + length]
        pos += length
        expected_crc = struct.unpack(">I", png_bytes[pos : pos + 4])[0]
        pos += 4
        actual_crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
        assert actual_crc == expected_crc
        chunks[chunk_type] = data
    assert pos == len(png_bytes)
    return chunks


def _reference_rgb8_scanlines(
    qr_payload: str, *, scale: int, border: int
) -> tuple[int, int, bytes]:
    qr = segno.make(qr_payload.strip(), error="m")
    rows = [list(row) for row in qr.matrix_iter(scale=scale, border=border)]
    height = len(rows)
    width = len(rows[0]) if height else 0
    raw = bytearray()
    black = b"\x00\x00\x00"
    white = b"\xff\xff\xff"
    for row in rows:
        raw.append(0)
        raw.extend(b"".join(black if bit else white for bit in row))
    return width, height, bytes(raw)


@pytest.mark.parametrize("payload", [_CODI_PAYLOAD_120, _CODI_PAYLOAD_218])
@pytest.mark.parametrize("scale", [1, 10])
@pytest.mark.parametrize("border", [0, 4])
def test_render_qr_rgb8_png_matches_pixel_expanded_reference(
    payload: str,
    scale: int,
    border: int,
) -> None:
    png_bytes = _render_qr_rgb8_png(payload, scale=scale, border=border)
    chunks = _parse_png_chunks(png_bytes)
    assert set(chunks) == {b"IHDR", b"IDAT", b"IEND"}
    assert chunks[b"IEND"] == b""

    width, height, bit_depth, color_type, compression, filter_method, interlace = struct.unpack(
        ">IIBBBBB", chunks[b"IHDR"]
    )
    qr = segno.make(payload.strip(), error="m")
    mod_rows = list(qr.matrix_iter(scale=1, border=border))
    mod_dim = len(mod_rows)

    assert bit_depth == 8
    assert color_type == 2
    assert compression == 0
    assert filter_method == 0
    assert interlace == 0
    assert width == height == mod_dim * scale

    ref_w, ref_h, ref_raw = _reference_rgb8_scanlines(payload, scale=scale, border=border)
    assert (width, height) == (ref_w, ref_h)
    assert zlib.decompress(chunks[b"IDAT"]) == ref_raw


@pytest.mark.parametrize("invalid_scale", [0, -1, -10])
def test_render_qr_rgb8_png_rejects_non_positive_scale(invalid_scale: int) -> None:
    with pytest.raises(ValueError, match="scale"):
        _render_qr_rgb8_png(_CODI_PAYLOAD_120, scale=invalid_scale, border=4)
