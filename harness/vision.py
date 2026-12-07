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


def artifact_path(store, path):
    """Accept trusted root aliases, not links or paths below/outside that root."""
    supplied_root = (store.dir / 'artifacts').absolute()
    if supplied_root.is_symlink() or getattr(supplied_root, "is_junction", lambda: False)():
        raise ValueError("artifact directory must not be a link")
    root = supplied_root.resolve(strict=True)
    p = Path(path).absolute()
    if p.parent not in (supplied_root, root):
        raise ValueError('screenshot outside approved artifact directory')
    return root, root / p.name


def screenshot_ref(store, task_id, path):
    root, p = artifact_path(store, path)
    if not p.name.startswith('shot-'):
        raise ValueError('invalid screenshot filename')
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
                root, p = artifact_path(store, r['path'])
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
