"""Screenshot references persisted in checkpoints; validated bytes sent only to opted-in vision backends."""
import base64
import hashlib
import struct
from pathlib import Path
from .secure_fs import read_bytes

MAX_BYTES = 8_000_000
MAX_PIXELS = 8_000_000


def png_info(data):
    if len(data) < 33 or len(data) > MAX_BYTES or data[:8] != b'\x89PNG\r\n\x1a\n' or data[12:16] != b'IHDR':
        raise ValueError('invalid or oversized PNG')
    width, height = struct.unpack('>II', data[16:24])
    if not width or not height or width * height > MAX_PIXELS:
        raise ValueError('PNG dimensions exceed visual budget')
    return width, height


def screenshot_ref(store, task_id, path):
    root = (store.dir / 'artifacts').resolve()
    p = Path(path).absolute()
    if p.parent != root or not p.name.startswith('shot-') or p.stat().st_size > MAX_BYTES:
        raise ValueError('screenshot outside approved artifact directory or oversized')
    data = read_bytes(root,p,MAX_BYTES)
    w, h = png_info(data)
    digest = hashlib.sha256(data).hexdigest()
    aid = store.record_file_artifact(task_id, p, digest, len(data))
    # Estimate, not a model-specific image token count. Conservative configurable budget.
    return {'id': aid, 'sha256': digest, 'width': w, 'height': h, 'mime': 'image/png'}


def hydrate(store, task_id, messages):
    result = []
    seen = {}
    for message in messages:
        msg = dict(message)
        refs = msg.pop('image_refs', [])
        if refs:
            images = list(msg.get('images') or [])
            duplicates = []
            for ref in refs:
                r = store.artifact(ref['id'])
                if not r or r['task_id'] != task_id:
                    raise ValueError('screenshot missing or belongs to another task')
                p = Path(r['path']).absolute()
                root = (store.dir / 'artifacts').resolve()
                if p.parent != (store.dir / 'artifacts').resolve() or p.stat().st_size > MAX_BYTES:
                    raise ValueError('invalid screenshot path or size')
                data = read_bytes(root,p,MAX_BYTES)
                png_info(data)
                if hashlib.sha256(data).hexdigest() != ref['sha256']:
                    raise ValueError('screenshot changed since capture')
                digest = ref['sha256']
                if digest in seen:
                    duplicates.append(f"Screenshot {ref['id']} is pixel-file identical to screenshot {seen[digest]} attached earlier in this request.")
                else:
                    seen[digest] = ref['id']
                    images.append(base64.b64encode(data).decode('ascii'))
            if duplicates:
                msg['content'] = (msg.get('content') or '') + '\n' + '\n'.join(duplicates)
            if images:
                msg['images'] = images
            else:
                msg.pop('images', None)
        result.append(msg)
    return result
