"""Dependency-light image analysis for visual verification.

Pillow is used when importable (fast); every function also has a pure-python path (PNG decode/encode via zlib,
block SSIM, pixel diff) so verification does not silently vanish where Pillow is absent.
Images are handled as (width, height, rgb_bytes) triples.
"""
from __future__ import annotations

import base64
import html
import io
import math
import struct
import zlib

MAX_PIXELS = 16_000_000


# ------------------------------------------------------------------------------ PNG codec
def _paeth(a, b, c):
    p = a + b - c
    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
    return a if pa <= pb and pa <= pc else (b if pb <= pc else c)


def decode_png_pure(data: bytes):
    """Decode a non-interlaced 8-bit PNG (gray, RGB, palette, gray+alpha, RGBA) to (w, h, rgb)."""
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("not a PNG")
    pos, idat, plte = 8, [], None
    w = h = depth = ctype = interlace = None
    while pos + 8 <= len(data):
        n, kind = struct.unpack(">I4s", data[pos:pos + 8])
        if n > len(data) - pos - 12:
            raise ValueError("truncated PNG chunk")
        body = data[pos + 8:pos + 8 + n]
        pos += 12 + n
        if kind == b"IHDR":
            w, h, depth, ctype, _, _, interlace = struct.unpack(">IIBBBBB", body)
        elif kind == b"PLTE":
            plte = body
        elif kind == b"IDAT":
            idat.append(body)
        elif kind == b"IEND":
            break
    if w is None or depth != 8 or interlace != 0 or ctype not in (0, 2, 3, 4, 6):
        raise ValueError("unsupported PNG variant (need non-interlaced 8-bit; install Pillow for others)")
    if not w or not h or w * h > MAX_PIXELS:
        raise ValueError("image too large")
    bpp = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[ctype]
    stride = w * bpp
    # Never inflate an attacker-controlled IDAT stream beyond the declared image.
    expected = (stride + 1) * h
    inflater = zlib.decompressobj()
    raw = inflater.decompress(b"".join(idat), expected + 1)
    if len(raw) != expected or not inflater.eof or inflater.unused_data or inflater.unconsumed_tail:
        raise ValueError("invalid or oversized PNG data")
    out = bytearray(stride * h)
    prev = bytearray(stride)
    p = 0
    for y in range(h):
        f = raw[p]
        line = bytearray(raw[p + 1:p + 1 + stride])
        p += stride + 1
        if f == 1:
            for i in range(bpp, stride):
                line[i] = (line[i] + line[i - bpp]) & 255
        elif f == 2:
            for i in range(stride):
                line[i] = (line[i] + prev[i]) & 255
        elif f == 3:
            for i in range(stride):
                left = line[i - bpp] if i >= bpp else 0
                line[i] = (line[i] + ((left + prev[i]) >> 1)) & 255
        elif f == 4:
            for i in range(stride):
                a = line[i - bpp] if i >= bpp else 0
                c = prev[i - bpp] if i >= bpp else 0
                line[i] = (line[i] + _paeth(a, prev[i], c)) & 255
        elif f != 0:
            raise ValueError("bad PNG filter")
        out[y * stride:(y + 1) * stride] = line
        prev = line
    rgb = bytearray(w * h * 3)
    if ctype == 2:
        rgb = out
    elif ctype == 6:
        rgb[0::3], rgb[1::3], rgb[2::3] = out[0::4], out[1::4], out[2::4]
    elif ctype == 0:
        rgb[0::3] = rgb[1::3] = rgb[2::3] = out
    elif ctype == 4:
        g = out[0::2]
        rgb[0::3] = rgb[1::3] = rgb[2::3] = g
    else:
        pal = plte or b""
        for i, idx in enumerate(out):
            if idx * 3 + 3 > len(pal):
                raise ValueError("invalid PNG palette index")
            rgb[i * 3:i * 3 + 3] = pal[idx * 3:idx * 3 + 3]
    return w, h, bytes(rgb)


def decode_png(data: bytes, *, force_pure: bool = False):
    if not force_pure:
        try:
            from PIL import Image
        except ImportError:
            Image = None
        if Image is not None:
            im = Image.open(io.BytesIO(data)).convert("RGB")
            if im.width * im.height > MAX_PIXELS:
                raise ValueError("image too large")
            return im.width, im.height, im.tobytes()
    return decode_png_pure(data)


def encode_png(w: int, h: int, rgb: bytes) -> bytes:
    raw = b"".join(b"\x00" + rgb[y * w * 3:(y + 1) * w * 3] for y in range(h))

    def chunk(kind, body):
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body) & 0xFFFFFFFF)

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b""))


# ------------------------------------------------------------------------------ statistics
def luma(rgb: bytes) -> bytes:
    r, g, b = rgb[0::3], rgb[1::3], rgb[2::3]
    return bytes((299 * x + 587 * y + 114 * z) // 1000 for x, y, z in zip(r, g, b))


def pixel_stats(png: bytes, *, region=None, force_pure=False, sample=40000) -> dict:
    """Luminance mean/stddev, distinct-colour estimate and dominant-colour fraction (sampled)."""
    w, h, rgb = decode_png(png, force_pure=force_pure)
    if region:
        x1, y1, x2, y2 = region
        rows = [rgb[(y * w + x1) * 3:(y * w + x2) * 3] for y in range(y1, y2)]
        rgb, w, h = b"".join(rows), x2 - x1, y2 - y1
    n = w * h
    step = max(1, n // sample)
    px = [rgb[i * 3:i * 3 + 3] for i in range(0, n, step)]
    lum = [(299 * p[0] + 587 * p[1] + 114 * p[2]) / 1000 for p in px]
    mean = sum(lum) / len(lum)
    var = sum((v - mean) ** 2 for v in lum) / len(lum)
    # quantise to 4 bits per channel so antialiasing noise does not count as distinct colours
    counts: dict = {}
    for p in px:
        k = (p[0] >> 4, p[1] >> 4, p[2] >> 4)
        counts[k] = counts.get(k, 0) + 1
    top = max(counts.values())
    return {"width": w, "height": h, "luma_mean": mean, "luma_std": math.sqrt(var), "distinct_colors": len(counts),
            "dominant_fraction": top / len(px), "samples": len(px)}


def blank_verdict(stats: dict, *, std_threshold=2.0, dominant_threshold=0.995) -> dict:
    blank = stats["luma_std"] < std_threshold or stats["dominant_fraction"] >= dominant_threshold
    return {"blank": blank, "luma_std": stats["luma_std"], "dominant_fraction": stats["dominant_fraction"],
            "distinct_colors": stats["distinct_colors"]}


# ------------------------------------------------------------------------------ comparison
def _downsample_gray(g: bytes, w: int, h: int, max_w=320):
    f = max(1, math.ceil(w / max_w))
    if f == 1:
        return g, w, h
    nw, nh = w // f, h // f
    out = bytearray(nw * nh)
    for y in range(nh):
        for x in range(nw):
            s = 0
            for dy in range(f):
                base = (y * f + dy) * w + x * f
                s += sum(g[base:base + f])
            out[y * nw + x] = s // (f * f)
    return bytes(out), nw, nh


def ssim_gray(a: bytes, b: bytes, w: int, h: int, win: int = 8) -> float:
    """Mean SSIM over non-overlapping windows of equally sized grayscale images (Wang et al. constants)."""
    c1, c2 = (0.01 * 255) ** 2, (0.03 * 255) ** 2
    scores = []
    for y in range(0, h - win + 1, win):
        for x in range(0, w - win + 1, win):
            pa, pb = [], []
            for dy in range(win):
                o = (y + dy) * w + x
                pa += a[o:o + win]
                pb += b[o:o + win]
            n = len(pa)
            ma, mb = sum(pa) / n, sum(pb) / n
            va = sum((v - ma) ** 2 for v in pa) / n
            vb = sum((v - mb) ** 2 for v in pb) / n
            cov = sum((p - ma) * (q - mb) for p, q in zip(pa, pb)) / n
            scores.append(((2 * ma * mb + c1) * (2 * cov + c2)) / ((ma * ma + mb * mb + c1) * (va + vb + c2)))
    return sum(scores) / len(scores) if scores else 1.0


def compare(before: bytes, after: bytes, *, tolerance: int = 0, masks=(), region=None, force_pure=False,
            heatmap: bool = True) -> dict:
    """Pixel diff + perceptual (SSIM) similarity. Returns metrics, a change bounding box and a diff PNG."""
    aw, ah, a = decode_png(before, force_pure=force_pure)
    bw, bh, b = decode_png(after, force_pure=force_pure)
    if (aw, ah) != (bw, bh):
        return {"comparable": False, "before_size": [aw, ah], "after_size": [bw, bh]}
    x1, y1, x2, y2 = region if region else (0, 0, aw, ah)
    if not (0 <= x1 < x2 <= aw and 0 <= y1 < y2 <= ah):
        raise ValueError("region outside image")
    masked = bytearray(aw * ah)
    for m in masks:
        mx1, my1, mx2, my2 = [int(v) for v in m]
        for y in range(max(0, my1), min(ah, my2)):
            masked[y * aw + max(0, mx1):y * aw + min(aw, mx2)] = b"\x01" * max(0, min(aw, mx2) - max(0, mx1))
    changed = total = 0
    err = 0
    minx, miny, maxx, maxy = aw, ah, -1, -1
    diff = bytearray(aw * ah * 3) if heatmap else None
    for y in range(y1, y2):
        for x in range(x1, x2):
            i = y * aw + x
            if masked[i]:
                continue
            total += 1
            j = i * 3
            d = max(abs(a[j] - b[j]), abs(a[j + 1] - b[j + 1]), abs(a[j + 2] - b[j + 2]))
            err += d
            if d > tolerance:
                changed += 1
                minx, miny, maxx, maxy = min(minx, x), min(miny, y), max(maxx, x), max(maxy, y)
                if diff is not None:
                    diff[j:j + 3] = bytes((255, min(255, 60 + d), 0))
            elif diff is not None:
                g = (a[j] + a[j + 1] + a[j + 2]) // 6
                diff[j:j + 3] = bytes((g, g, g))
    if not total:
        raise ValueError("no unmasked pixels")
    ga, gb = luma(a), luma(b)
    if region:
        def crop(g):
            return b"".join(g[y * aw + x1:y * aw + x2] for y in range(y1, y2))
        ga, gb, cw, ch = crop(ga), crop(gb), x2 - x1, y2 - y1
    else:
        cw, ch = aw, ah
    da, dw, dh = _downsample_gray(ga, cw, ch)
    db, _, _ = _downsample_gray(gb, cw, ch)
    out = {"comparable": True, "pixels": total, "changed_pixels": changed, "changed_fraction": changed / total,
           "mean_channel_error": err / total, "ssim": ssim_gray(da, db, dw, dh), "tolerance": tolerance,
           "bbox": [minx, miny, maxx + 1, maxy + 1] if changed else None}
    if diff is not None:
        out["diff_png"] = encode_png(aw, ah, bytes(diff))
    return out


def judge_regression(metrics: dict, *, max_changed_fraction=0.001, min_ssim=0.99) -> dict:
    """Threshold decision. A difference is only a candidate regression; intent decides (reported, never auto-failed
    by the caller without comparing to the change that was meant to happen)."""
    if not metrics.get("comparable"):
        return {"verdict": "incomparable", "reason": "image sizes differ"}
    bad = []
    if metrics["changed_fraction"] > max_changed_fraction:
        bad.append(f"changed_fraction {metrics['changed_fraction']:.4f} > {max_changed_fraction}")
    if metrics["ssim"] < min_ssim:
        bad.append(f"ssim {metrics['ssim']:.4f} < {min_ssim}")
    return {"verdict": "changed" if bad else "same", "reasons": bad}


def regression_report_html(title: str, items: list[dict]) -> str:
    """Self-contained human-reviewable report. items: {label, before(png), after(png), metrics, verdict}."""
    def img(b):
        return f'<img src="data:image/png;base64,{base64.b64encode(b).decode()}" style="max-width:100%;border:1px solid #888">' if b else "<em>none</em>"

    rows = []
    for it in items:
        m = {k: v for k, v in (it.get("metrics") or {}).items() if k != "diff_png"}
        rows.append(f"<section><h2>{html.escape(str(it['label']))} &mdash; {html.escape(str(it.get('verdict', '')))}</h2>"
                    f"<pre>{html.escape(str(m))}</pre><table><tr><th>baseline</th><th>current</th><th>diff</th></tr>"
                    f"<tr><td>{img(it.get('before'))}</td><td>{img(it.get('after'))}</td>"
                    f"<td>{img((it.get('metrics') or {}).get('diff_png'))}</td></tr></table></section>")
    return f"<!doctype html><meta charset=utf-8><title>{html.escape(title)}</title><h1>{html.escape(title)}</h1>" + "".join(rows)
