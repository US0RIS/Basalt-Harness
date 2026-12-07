"""Bounded, offline workspace preview and deterministic visual measurements."""
from __future__ import annotations
import hashlib
import io
import mimetypes
from pathlib import Path
from urllib.parse import urlsplit, unquote
from .secure_fs import read_bytes as bounded_read

PREVIEW_HOST = 'basalt-preview.invalid'
MAX_ASSET = 8_000_000


def preview_resource(root: Path, url: str, method: str):
    u = urlsplit(url)
    if (u.scheme, u.netloc) != ('https', PREVIEW_HOST) or method not in ('GET', 'HEAD'):
        raise ValueError('offline preview allows only GET/HEAD to its synthetic origin')
    raw = unquote(u.path).lstrip('/') or 'index.html'
    if '\\' in raw or ':' in raw or any(p in ('..', '.') or p.startswith('.') for p in raw.split('/')):
        raise ValueError('unsafe preview path')
    root = root.resolve(strict=True)
    p = root / raw
    if root not in p.parents or not p.is_file() or p.stat().st_size > MAX_ASSET:
        raise ValueError('preview asset outside project or too large')
    # Only intended web assets; do not serve arbitrary files, credentials or source maps.
    if p.suffix.lower() not in {'.html','.htm','.css','.js','.mjs','.json','.png','.jpg','.jpeg','.webp','.svg','.woff','.woff2','.wasm','.glb','.gltf','.ico','.bin','.mp4','.webm'}:
        raise ValueError('unsupported preview asset type')
    try: data = bounded_read(root,p,MAX_ASSET)
    except OSError as e: raise ValueError("unsafe or unavailable preview asset") from e
    if len(data) > MAX_ASSET: raise ValueError('asset too large')
    return 200, {'content-type': mimetypes.guess_type(p.name)[0] or 'application/octet-stream', 'cache-control':'no-store', 'x-content-type-options':'nosniff'}, data if method == 'GET' else b''


def compare_png(before: bytes, after: bytes, *, tolerance=0, masks=(), region=None):
    from PIL import Image, ImageChops, ImageDraw, ImageStat
    from .vision import png_info
    for b in (before, after): png_info(b)
    if not 0 <= tolerance <= 255: raise ValueError('tolerance must be in [0,255]')
    a, b = [Image.open(io.BytesIO(x)).convert('RGB') for x in (before, after)]
    if a.size != b.size: return {'comparable':False,'before_size':a.size,'after_size':b.size}, None
    mask = Image.new('L', a.size, 255)
    draw = ImageDraw.Draw(mask)
    for rect in masks: draw.rectangle(tuple(rect), fill=0)
    if region:
        a,b,mask = (x.crop(tuple(region)) for x in (a,b,mask))
    d = ImageChops.difference(a,b)
    channels = d.split(); maximum = ImageChops.lighter(ImageChops.lighter(*channels[:2]),channels[2])
    changed = ImageChops.multiply(maximum.point(lambda x: 255 if x > tolerance else 0), mask)
    count = mask.histogram()[255]
    if not count: raise ValueError('no unmasked pixels')
    n = changed.histogram()[255]
    out = io.BytesIO(); ImageChops.multiply(d, Image.merge('RGB',(mask,mask,mask))).save(out,format='PNG')
    return {'comparable':True,'pixels':count,'changed_pixels':n,'changed_fraction':n/count,'mean_channel_error':sum(ImageStat.Stat(d,mask=mask).mean)/3,'tolerance':tolerance}, out.getvalue()


def read_screenshot(store, task_id, aid):
    from .vision import png_info, MAX_BYTES
    r=store.artifact(aid)
    if not r or r['task_id'] != task_id: raise ValueError('artifact unavailable for current task')
    p=Path(r['path']).absolute()
    if p.parent != (store.dir/'artifacts').resolve() or p.stat().st_size > MAX_BYTES: raise ValueError('invalid artifact path')
    data=bounded_read(store.dir/"artifacts",p,MAX_BYTES); png_info(data)
    if hashlib.sha256(data).hexdigest()!=r['sha']: raise ValueError('artifact digest mismatch')
    return data


def transform_png(data, *, region=None, max_side=None):
    from PIL import Image
    from .vision import png_info
    png_info(data); im=Image.open(io.BytesIO(data)).convert('RGB')
    if region:
        x1,y1,x2,y2=region
        if not (0<=x1<x2<=im.width and 0<=y1<y2<=im.height): raise ValueError('crop outside image')
        im=im.crop(region)
    if max_side:
        if not 16<=max_side<=4096: raise ValueError('invalid maximum side')
        im.thumbnail((max_side,max_side),Image.Resampling.LANCZOS)
    out=io.BytesIO(); im.save(out,format='PNG'); result=out.getvalue(); png_info(result); return result


def tile_png(data, *, columns=2, rows=2, overlap=0, max_side=None):
    """Split a screenshot into at most four labelled, optionally overlapping tiles.

    Coordinates refer to the original screenshot; resizing affects only tile pixels.
    A four-tile cap matches the orchestrator's per-iteration vision budget.
    """
    from PIL import Image
    from .vision import png_info
    w, h = png_info(data)
    if (type(columns) is not int or type(rows) is not int or
            not 1 <= columns <= w or not 1 <= rows <= h or columns * rows > 4):
        raise ValueError("tile grid must contain 1 to 4 nonempty tiles")
    if type(overlap) is not int or not 0 <= overlap <= min(w // columns, h // rows) // 2:
        raise ValueError("invalid tile overlap")
    if max_side is not None and (type(max_side) is not int or not 16 <= max_side <= 4096):
        raise ValueError("invalid maximum side")
    image = Image.open(io.BytesIO(data)).convert("RGB")
    result = []
    for row in range(rows):
        for col in range(columns):
            box = (max(0, col * w // columns - overlap),
                   max(0, row * h // rows - overlap),
                   min(w, (col + 1) * w // columns + overlap),
                   min(h, (row + 1) * h // rows + overlap))
            tile = image.crop(box)
            if max_side is not None:
                tile.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
            out = io.BytesIO()
            tile.save(out, format="PNG")
            png = out.getvalue()
            png_info(png)
            result.append((box, png))
    return result
