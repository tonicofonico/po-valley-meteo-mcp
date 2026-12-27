"""Async Protezione Civile (DPC) VMI radar connector with pure-Python GeoTIFF decoder."""

from __future__ import annotations

import json
import logging
import math
import struct
import time as time_mod
import zlib
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlparse

import httpx

from po_valley_meteo import HTTP_USER_AGENT
from po_valley_meteo.cache import TTL_DPC_RADAR, AsyncCache, normalize_coord_key
from po_valley_meteo.models import RadarIntensity, RadarSummary
from po_valley_meteo.sources.arpa_lombardia import haversine_km
from po_valley_meteo.sources.http_logging import format_safe_error, log_http_failure, sanitize_url

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT = 6.0
MAX_RADAR_BYTES = 10 * 1024 * 1024               # 10 MB download cap
MAX_STRIP_DECOMPRESSED_BYTES = 32 * 1024 * 1024  # 32 MB per-strip expansion cap
MAX_RADAR_AGE_MINUTES = 30.0

DPC_RADAR_BASE_URL = "https://radar-api.protezionecivile.it"
DPC_RADAR_LAST_URL = f"{DPC_RADAR_BASE_URL}/findLastProductByType?type=VMI"
DPC_RADAR_DOWNLOAD_URL = f"{DPC_RADAR_BASE_URL}/downloadProduct"
DPC_RADAR_ORIGIN = "https://mappe.protezionecivile.gov.it"

# DPC VMI spherical Transverse Mercator projection parameters
_TMERC_LAT0 = math.radians(42.0)
_TMERC_LON0 = math.radians(12.5)
_TMERC_R = 6371229.0
_TMERC_K0 = 1.0

_TIFF_TYPE_INFO: dict[int, tuple[int, str]] = {
    1: (1, "B"),
    2: (1, "s"),
    3: (2, "H"),
    4: (4, "I"),
    5: (8, "II"),
    6: (1, "b"),
    7: (1, "B"),
    8: (2, "h"),
    9: (4, "i"),
    10: (8, "ii"),
    11: (4, "f"),
    12: (8, "d"),
}

RadarBinaryDecoder = Callable[[bytes, float, float, float], RadarSummary | None]


def bbox_around(
    lat: float,
    lon: float,
    radius_km: float = 25.0,
) -> tuple[float, float, float, float]:
    """Compute (min_lat, min_lon, max_lat, max_lon) around coordinates."""
    dlat = radius_km / 111.32
    cos_lat = max(0.1, math.cos(math.radians(lat)))
    dlon = radius_km / (111.32 * cos_lat)
    return (
        round(lat - dlat, 4),
        round(lon - dlon, 4),
        round(lat + dlat, 4),
        round(lon + dlon, 4),
    )


def dbz_to_intensity(dbz: float | None) -> RadarIntensity:
    """Classify radar reflectivity (dBZ) into compact intensity classes."""
    if dbz is None or dbz < 15.0:
        return "none"
    if dbz < 30.0:
        return "light"
    if dbz < 42.0:
        return "moderate"
    if dbz < 52.0:
        return "heavy"
    return "hail_possible"


def _format_safe_error(exc: Exception) -> str:
    """Format an error string without leaking URL query parameters (e.g. S3 signatures)."""
    return format_safe_error(exc)


def _unavailable(observed_at: str | None = None) -> RadarSummary:
    return RadarSummary(
        active=False, intensity_class="none", observed_at=observed_at, status="unavailable"
    )


def _validate_s3_presigned_url(url: str) -> None:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not (host == "amazonaws.com" or host.endswith(".amazonaws.com")):
        raise ValueError(f"Disallowed radar download URL host: {sanitize_url(url)}")


def _latlon_to_tmerc(lat: float, lon: float) -> tuple[float, float]:
    phi = math.radians(lat)
    lam = math.radians(lon)
    b = math.cos(phi) * math.sin(lam - _TMERC_LON0)
    b = max(-0.999999999, min(0.999999999, b))
    x = _TMERC_K0 * _TMERC_R * math.atanh(b)
    y = (
        _TMERC_K0
        * _TMERC_R
        * (math.atan2(math.tan(phi), math.cos(lam - _TMERC_LON0)) - _TMERC_LAT0)
    )
    return x, y


def _lzw_decompress_tiff(src: bytes, *, max_bytes: int = MAX_STRIP_DECOMPRESSED_BYTES) -> bytes:
    """Decompress TIFF 6.0 MSB-first LZW stream with early-change bit width & safety guards."""
    clear_code = 256
    eoi_code = 257

    bit_pos = 0
    total_bits = len(src) * 8

    def read_code(width: int) -> int | None:
        nonlocal bit_pos
        if bit_pos + width > total_bits:
            return None
        byte_idx = bit_pos >> 3
        bit_off = bit_pos & 7
        chunk = 0
        needed_bytes = ((bit_off + width) + 7) >> 3
        for k in range(needed_bytes):
            chunk = (chunk << 8) | src[byte_idx + k]
        shift = (needed_bytes * 8) - bit_off - width
        bit_pos += width
        return (chunk >> shift) & ((1 << width) - 1)

    table: dict[int, bytes] = {i: bytes((i,)) for i in range(256)}
    next_code = 258
    code_size = 9
    out = bytearray()
    prev_entry = b""
    saw_eoi = False

    while True:
        code = read_code(code_size)
        if code is None:
            # libtiff Early Change EOF: encoder may emit EOI in pre-bump width at end-of-strip
            if (
                next_code in (511, 1023, 2047)
                and code_size > 9
                and total_bits - bit_pos >= code_size - 1
                and read_code(code_size - 1) == eoi_code
            ):
                saw_eoi = True
                break
            raise ValueError("Premature EOF in TIFF LZW stream before EOI")
        if code == eoi_code:
            saw_eoi = True
            break

        if code == clear_code:
            table = {i: bytes((i,)) for i in range(256)}
            next_code = 258
            code_size = 9
            code = read_code(code_size)
            if code is None:
                raise ValueError("Premature EOF right after CLEAR in TIFF LZW stream")
            if code == eoi_code:
                saw_eoi = True
                break
            entry = table.get(code)
            if entry is None:
                raise ValueError("Invalid LZW code right after CLEAR")
            out.extend(entry)
            if len(out) > max_bytes:
                raise ValueError("TIFF LZW strip exceeds max decompressed size")
            prev_entry = entry
            continue

        if code in table:
            entry = table[code]
        elif code == next_code and prev_entry:
            entry = prev_entry + prev_entry[:1]
        elif (
            next_code == 511
            and code_size == 10
            and code == (eoi_code << 1)
            and total_bits - bit_pos < 8
        ):
            saw_eoi = True
            break
        else:
            raise ValueError(f"Corrupt TIFF LZW code: {code}")

        out.extend(entry)
        if len(out) > max_bytes:
            raise ValueError("TIFF LZW strip exceeds max decompressed size")

        if next_code < 4096:
            table[next_code] = prev_entry + entry[:1]
            next_code += 1
            if next_code in (511, 1023, 2047) and code_size < 12:
                code_size += 1
        prev_entry = entry

    if not saw_eoi:
        raise ValueError("Missing EOI in TIFF LZW stream")
    return bytes(out)


def _zlib_decompress_bounded(
    src: bytes,
    *,
    max_bytes: int = MAX_STRIP_DECOMPRESSED_BYTES,
    expected_len: int | None = None,
) -> bytes:
    decomp = zlib.decompressobj()
    out = decomp.decompress(src, max_bytes)
    if decomp.unconsumed_tail:
        raise ValueError("Deflate strip exceeds max decompressed size")
    out += decomp.flush()
    if not decomp.eof:
        raise ValueError("Truncated deflate stream in TIFF strip")
    if len(out) > max_bytes:
        raise ValueError("Deflate strip exceeds max decompressed size")
    if expected_len is not None and len(out) != expected_len:
        raise ValueError("Unexpected deflate decompressed strip length")
    return out


def _read_tag_values(
    data: bytes,
    endian: str,
    field_type: int,
    count: int,
    raw_val_field: bytes,
) -> Any:
    info = _TIFF_TYPE_INFO.get(field_type)
    if info is None or count <= 0:
        return None
    elem_size, fmt_char = info
    total_bytes = elem_size * count

    if total_bytes <= 4:
        buf = raw_val_field[:total_bytes]
    else:
        offset = struct.unpack(f"{endian}I", raw_val_field)[0]
        if offset + total_bytes > len(data):
            raise ValueError("TIFF tag offset out of bounds")
        buf = data[offset : offset + total_bytes]

    if field_type == 2:
        return buf.rstrip(b"\x00").decode("ascii", errors="ignore")
    if field_type in (5, 10):
        pairs = struct.unpack(f"{endian}{fmt_char * count}", buf)
        return [
            pairs[2 * i] / pairs[2 * i + 1] if pairs[2 * i + 1] != 0 else 0.0
            for i in range(count)
        ]
    vals = list(struct.unpack(f"{endian}{fmt_char * count}", buf))
    return vals[0] if count == 1 else vals


def _as_list(val: Any) -> list[Any]:
    if val is None:
        return []
    return val if isinstance(val, list) else [val]


def _unpredict_row(
    row_bytes: bytearray,
    *,
    predictor: int,
    width: int,
    bytes_per_sample: int,
    endian: str,
) -> bytes:
    if predictor == 1:
        return bytes(row_bytes)
    if predictor == 2:
        if bytes_per_sample == 1:
            for i in range(1, len(row_bytes)):
                row_bytes[i] = (row_bytes[i] + row_bytes[i - 1]) & 0xFF
            return bytes(row_bytes)
        fmt = f"{endian}{'H' if bytes_per_sample == 2 else 'I'}"
        mask = (1 << (bytes_per_sample * 8)) - 1
        prev = 0
        for col in range(width):
            pos = col * bytes_per_sample
            diff = struct.unpack_from(fmt, row_bytes, pos)[0]
            prev = (prev + diff) & mask
            struct.pack_into(fmt, row_bytes, pos, prev)
        return bytes(row_bytes)
    if predictor == 3:
        for i in range(1, len(row_bytes)):
            row_bytes[i] = (row_bytes[i] + row_bytes[i - 1]) & 0xFF
        unshuffled = bytearray(len(row_bytes))
        for col in range(width):
            for p in range(bytes_per_sample):
                src_idx = p * width + col
                dst_idx = col * bytes_per_sample + (
                    (bytes_per_sample - 1 - p) if endian == "<" else p
                )
                unshuffled[dst_idx] = row_bytes[src_idx]
        return bytes(unshuffled)
    raise ValueError(f"Unsupported TIFF predictor: {predictor}")


def decode_vmi_geotiff(
    data: bytes,
    lat: float,
    lon: float,
    radius_km: float = 25.0,
) -> RadarSummary | None:
    """Decode a DPC VMI GeoTIFF strip raster in pure Python with strict safety guards."""
    if len(data) < 8 or len(data) > MAX_RADAR_BYTES:
        return None

    bom = data[:2]
    if bom == b"II":
        endian = "<"
    elif bom == b"MM":
        endian = ">"
    else:
        return None

    want_tags = (256, 257, 258, 259, 273, 274, 278, 279, 317, 339, 33550, 33922, 34735, 42113)
    try:
        magic = struct.unpack_from(f"{endian}H", data, 2)[0]
        if magic != 42:
            return None
        ifd_offset = struct.unpack_from(f"{endian}I", data, 4)[0]
        if ifd_offset + 2 > len(data):
            return None

        num_entries = struct.unpack_from(f"{endian}H", data, ifd_offset)[0]
        tags: dict[int, Any] = {}
        for i in range(num_entries):
            pos = ifd_offset + 2 + i * 12
            if pos + 12 > len(data):
                return None
            tag, ftype, count = struct.unpack_from(f"{endian}HHI", data, pos)
            raw_val_field = data[pos + 8 : pos + 12]
            if tag in want_tags:
                tags[tag] = _read_tag_values(data, endian, ftype, count, raw_val_field)

        width = int(tags[256])
        height = int(tags[257])
        bits = int(_as_list(tags.get(258, 32))[0])
        compression = int(tags.get(259, 1))
        orientation = int(tags.get(274, 1))
        strip_offsets = [int(x) for x in _as_list(tags[273])]
        rows_per_strip = int(tags.get(278, height))
        strip_counts = [int(x) for x in _as_list(tags[279])]
        predictor = int(tags.get(317, 1))
        sample_format = int(_as_list(tags.get(339, 3 if bits == 32 else 1))[0])
        pixel_scale = [float(x) for x in _as_list(tags[33550])]
        tiepoint = [float(x) for x in _as_list(tags[33922])]
        geokeys = _as_list(tags.get(34735))
        nodata_str = tags.get(42113)
        nodata_val = (
            float(nodata_str)
            if isinstance(nodata_str, str) and nodata_str.strip()
            else None
        )
    except (KeyError, TypeError, ValueError, struct.error):
        return None

    if width <= 0 or height <= 0 or rows_per_strip <= 0:
        return None
    if orientation != 1:
        return None
    if bits != 32 or sample_format != 3:
        return None
    if len(pixel_scale) < 2 or len(tiepoint) < 6:
        return None
    if not strip_offsets or len(strip_offsets) != len(strip_counts):
        return None
    expected_strips = (height + rows_per_strip - 1) // rows_per_strip
    if len(strip_offsets) < expected_strips:
        return None
    for off, cnt in zip(strip_offsets, strip_counts, strict=True):
        if off < 0 or cnt <= 0 or off + cnt > len(data):
            return None
    if geokeys and (len(geokeys) < 4 or int(geokeys[0]) != 1):
        return None

    scale_x, scale_y = pixel_scale[0], pixel_scale[1]
    if scale_x <= 0.0 or scale_y <= 0.0:
        return None
    tie_i, tie_j, _, tie_x, tie_y, _ = tiepoint[:6]

    is_projected = scale_x >= 1.0
    if is_projected:
        px, py = _latlon_to_tmerc(lat, lon)
        center_col = tie_i + (px - tie_x) / scale_x
        center_row = tie_j + (tie_y - py) / scale_y
        radius_m = radius_km * 1000.0
        col_radius = int(math.ceil(radius_m / scale_x)) + 1
        row_radius = int(math.ceil(radius_m / scale_y)) + 1
    else:
        center_col = tie_i + (lon - tie_x) / scale_x
        center_row = tie_j + (tie_y - lat) / scale_y
        dlat = radius_km / 111.32
        dlon = radius_km / (111.32 * max(0.1, math.cos(math.radians(lat))))
        col_radius = int(math.ceil(dlon / scale_x)) + 1
        row_radius = int(math.ceil(dlat / scale_y)) + 1

    min_row = max(0, int(math.floor(center_row)) - row_radius)
    max_row = min(height - 1, int(math.ceil(center_row)) + row_radius)
    min_col = max(0, int(math.floor(center_col)) - col_radius)
    max_col = min(width - 1, int(math.ceil(center_col)) + col_radius)

    if min_row > max_row or min_col > max_col:
        return RadarSummary(active=False, intensity_class="none", status="no_coverage")

    bytes_per_sample = 4
    row_byte_len = width * bytes_per_sample
    strip_cap = min(MAX_STRIP_DECOMPRESSED_BYTES, rows_per_strip * row_byte_len + 4096)
    first_strip = min_row // rows_per_strip
    last_strip = max_row // rows_per_strip

    valid_pixels = 0
    max_dbz: float | None = None
    min_dist_km: float | None = None

    for strip_idx in range(first_strip, last_strip + 1):
        offset = strip_offsets[strip_idx]
        count = strip_counts[strip_idx]
        raw_strip = data[offset : offset + count]
        strip_start_row = strip_idx * rows_per_strip
        strip_rows = min(rows_per_strip, height - strip_start_row)
        expected_strip_bytes = strip_rows * row_byte_len
        try:
            if compression == 1:
                decompressed = raw_strip
            elif compression == 5:
                decompressed = _lzw_decompress_tiff(raw_strip, max_bytes=strip_cap)
            elif compression in (8, 32946):
                decompressed = _zlib_decompress_bounded(
                    raw_strip,
                    max_bytes=strip_cap,
                    expected_len=expected_strip_bytes,
                )
            else:
                return None
        except (ValueError, zlib.error):
            return None

        if len(decompressed) < expected_strip_bytes:
            return None

        for local_r in range(strip_rows):
            r = strip_start_row + local_r
            if r < min_row or r > max_row:
                continue
            row_slice = bytearray(
                decompressed[local_r * row_byte_len : (local_r + 1) * row_byte_len]
            )
            try:
                decoded_row = _unpredict_row(
                    row_slice,
                    predictor=predictor,
                    width=width,
                    bytes_per_sample=bytes_per_sample,
                    endian=endian,
                )
            except ValueError:
                return None

            row_floats = struct.unpack_from(f"{endian}{width}f", decoded_row)
            for c in range(min_col, max_col + 1):
                val = row_floats[c]
                # DPC VMI uses -9999.0 for nodata/outside coverage and -9998.0 for covered clear sky
                if not math.isfinite(val) or val <= -9999.0:
                    continue
                if nodata_val is not None and val == nodata_val:
                    continue

                if is_projected:
                    c_x = tie_x + (c + 0.5 - tie_i) * scale_x
                    c_y = tie_y - (r + 0.5 - tie_j) * scale_y
                    dist_km = math.hypot(c_x - px, c_y - py) / 1000.0
                else:
                    c_lon = tie_x + (c + 0.5 - tie_i) * scale_x
                    c_lat = tie_y - (r + 0.5 - tie_j) * scale_y
                    dist_km = haversine_km(lat, lon, c_lat, c_lon)

                if dist_km > radius_km:
                    continue

                valid_pixels += 1
                if val >= 15.0:
                    if max_dbz is None or val > max_dbz:
                        max_dbz = val
                    if min_dist_km is None or dist_km < min_dist_km:
                        min_dist_km = dist_km

    if valid_pixels == 0:
        return RadarSummary(active=False, intensity_class="none", status="no_coverage")

    if max_dbz is None:
        return RadarSummary(active=False, intensity_class="none", status="ok")

    return RadarSummary(
        active=True,
        intensity_class=dbz_to_intensity(max_dbz),
        max_dbz=round(max_dbz, 1),
        distance_km=round(min_dist_km, 1) if min_dist_km is not None else None,
        status="ok",
    )


def _parse_radar_payload(
    payload: Any,
    lat: float,
    lon: float,
    radius_km: float,
) -> RadarSummary | None:
    if not isinstance(payload, dict):
        return None

    if "max_dbz" in payload and not isinstance(payload.get("echoes"), list):
        raw_dbz = payload.get("max_dbz")
        if raw_dbz is None:
            return RadarSummary(active=False, intensity_class="none", status="ok")
        try:
            dbz = float(raw_dbz)
        except (TypeError, ValueError):
            return None
        intensity = dbz_to_intensity(dbz)
        raw_dist = payload.get("distance_km")
        dist = float(raw_dist) if raw_dist is not None else 0.0
        return RadarSummary(
            active=intensity != "none",
            intensity_class=intensity,
            max_dbz=round(dbz, 1),
            distance_km=round(dist, 1),
            status="ok",
        )

    echoes = payload.get("echoes")
    if isinstance(echoes, list):
        max_dbz: float | None = None
        min_dist: float | None = None
        for cell in echoes:
            if not isinstance(cell, dict):
                continue
            try:
                c_lat = float(cell["lat"])
                c_lon = float(cell["lon"])
                c_dbz = float(cell["dbz"])
            except (KeyError, TypeError, ValueError):
                continue
            dist = haversine_km(lat, lon, c_lat, c_lon)
            if dist <= radius_km and c_dbz >= 15.0:
                if max_dbz is None or c_dbz > max_dbz:
                    max_dbz = c_dbz
                if min_dist is None or dist < min_dist:
                    min_dist = dist

        if max_dbz is None:
            return RadarSummary(active=False, intensity_class="none", status="ok")

        intensity = dbz_to_intensity(max_dbz)
        return RadarSummary(
            active=True,
            intensity_class=intensity,
            max_dbz=round(max_dbz, 1),
            distance_km=round(min_dist, 1) if min_dist is not None else None,
            status="ok",
        )

    return None


def _extract_product_date(meta: Any) -> int | str | None:
    if not isinstance(meta, dict):
        return None
    last_products = meta.get("lastProducts")
    if isinstance(last_products, list) and last_products:
        first = last_products[0]
        if isinstance(first, dict) and first.get("time") is not None:
            val = first["time"]
            if isinstance(val, (int, str)):
                return val
    for key in ("time", "productDate", "lastProductTime", "utc"):
        val = meta.get(key)
        if isinstance(val, (int, str)):
            return val
    return None


def _product_date_to_iso(product_date: int | str) -> str | None:
    if isinstance(product_date, (int, float)) or (
        isinstance(product_date, str) and product_date.strip().isdigit()
    ):
        num = float(product_date)
        ts = num / 1000.0 if num > 1e11 else num
        return datetime.fromtimestamp(ts, tz=UTC).isoformat()
    if isinstance(product_date, str) and product_date.strip():
        text = product_date.strip()
        if text.endswith("Z"):
            text = f"{text[:-1]}+00:00"
        try:
            dt = datetime.fromisoformat(text)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            return dt.astimezone(UTC).isoformat()
        except ValueError:
            return None
    return None


async def _stream_bounded_bytes(
    http: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    json_body: Any = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> tuple[bytes, str]:
    kwargs: dict[str, Any] = {"headers": headers, "timeout": timeout}
    if json_body is not None:
        kwargs["json"] = json_body
    async with http.stream(method, url, **kwargs) as resp:
        resp.raise_for_status()
        cl = resp.headers.get("content-length")
        if cl is not None and int(cl) > MAX_RADAR_BYTES:
            raise ValueError("Radar Content-Length exceeds limit")
        buf = bytearray()
        async for chunk in resp.aiter_bytes():
            buf.extend(chunk)
            if len(buf) > MAX_RADAR_BYTES:
                raise ValueError("Radar payload exceeds size limit")
        return bytes(buf), resp.headers.get("content-type", "").lower()


def _is_radar_fresh(observed_at: str | None, now_utc: datetime) -> bool:
    if not observed_at:
        return False
    iso = f"{observed_at[:-1]}+00:00" if observed_at.endswith("Z") else observed_at
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError:
        return False
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    age_min = (now_utc - dt.astimezone(UTC)).total_seconds() / 60.0
    return -10.0 <= age_min <= MAX_RADAR_AGE_MINUTES


async def fetch_dpc_radar(
    lat: float,
    lon: float,
    *,
    radius_km: float = 25.0,
    cache: AsyncCache | None = None,
    client: httpx.AsyncClient | None = None,
    decoder: RadarBinaryDecoder | None = None,
    now: datetime | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> RadarSummary:
    """Fetch DPC VMI radar via 3-step REST + S3 GeoTIFF; degrades cleanly to unavailable."""
    now_utc = (
        datetime.now(UTC)
        if now is None
        else (now.replace(tzinfo=UTC) if now.tzinfo is None else now.astimezone(UTC))
    )
    cache_key = normalize_coord_key("dpc_radar", lat, lon, extra=f"r{radius_km:.1f}")
    if cache is not None:
        cached = await cache.get(cache_key)
        if cached is not None and isinstance(cached.value, dict):
            try:
                cached_summary = RadarSummary.model_validate(cached.value)
                if _is_radar_fresh(cached_summary.observed_at, now_utc):
                    return cached_summary
            except ValueError:
                pass

    headers = {"Origin": DPC_RADAR_ORIGIN}
    active_decoder = decoder or decode_vmi_geotiff
    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=timeout, headers={"User-Agent": HTTP_USER_AGENT})
    observed_at: str | None = None
    operation = "find_last_product"
    req_t0 = time_mod.perf_counter()
    try:
        meta_bytes, _ = await _stream_bounded_bytes(
            http, "GET", DPC_RADAR_LAST_URL, headers=headers, timeout=timeout
        )
        product_date = _extract_product_date(json.loads(meta_bytes.decode("utf-8")))
        if product_date is None:
            logger.warning("DPC radar metadata missing productDate")
            return _unavailable()
        observed_at = _product_date_to_iso(product_date)
        if not _is_radar_fresh(observed_at, now_utc):
            logger.warning("DPC radar frame stale or invalid observed_at=%s", observed_at)
            return _unavailable(observed_at)

        operation = "download_product"
        req_t0 = time_mod.perf_counter()
        dl_bytes, content_type = await _stream_bounded_bytes(
            http,
            "POST",
            DPC_RADAR_DOWNLOAD_URL,
            headers=headers,
            json_body={"productType": "VMI", "productDate": product_date},
            timeout=timeout,
        )

        summary: RadarSummary | None = None
        if "json" in content_type or dl_bytes.lstrip().startswith(b"{"):
            dl_json = json.loads(dl_bytes.decode("utf-8"))
            presigned_url = dl_json.get("url") if isinstance(dl_json, dict) else None
            if isinstance(presigned_url, str) and presigned_url.strip():
                s3_url = presigned_url.strip()
                _validate_s3_presigned_url(s3_url)
                operation = "download_s3_geotiff"
                req_t0 = time_mod.perf_counter()
                tif_bytes, _ = await _stream_bounded_bytes(
                    http, "GET", s3_url, timeout=timeout
                )
                operation = "decode_geotiff"
                summary = active_decoder(tif_bytes, lat, lon, radius_km)
            else:
                operation = "parse_payload"
                summary = _parse_radar_payload(dl_json, lat, lon, radius_km)
        else:
            operation = "decode_geotiff"
            summary = active_decoder(dl_bytes, lat, lon, radius_km)

        if summary is None:
            logger.warning("DPC radar decode returned None for observed_at=%s", observed_at)
            return _unavailable(observed_at)

        if summary.observed_at is None and observed_at is not None:
            summary = summary.model_copy(update={"observed_at": observed_at})

        if cache is not None and summary.status in ("ok", "no_coverage"):
            await cache.set(
                cache_key,
                summary.model_dump(),
                source="dpc_radar",
                ttl_seconds=TTL_DPC_RADAR,
            )
        return summary
    except (httpx.HTTPError, ValueError) as exc:
        log_http_failure(
            logger,
            source="dpc_radar",
            operation=operation,
            exc=exc,
            duration_ms=(time_mod.perf_counter() - req_t0) * 1000.0,
        )
        return _unavailable(observed_at)
    finally:
        if owns_client:
            await http.aclose()
