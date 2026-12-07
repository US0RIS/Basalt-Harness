"""Document ingestion, chunking, embeddings and hybrid retrieval (SQLite FTS5 BM25 + vector cosine, fused with
reciprocal-rank fusion), with metadata filters, relevance thresholds and provenance (path + char offsets)."""
from __future__ import annotations

import array
import hashlib
import json
import math
import re
import urllib.request
from pathlib import Path

from .store import Store, sha256

TEXT_EXT = {".txt", ".md", ".markdown", ".rst", ".py", ".js", ".ts", ".tsx", ".jsx", ".json", ".csv", ".tsv", ".html", ".htm",
            ".xml", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".c", ".h", ".cpp", ".hpp", ".rs", ".go", ".java", ".cs", ".swift",
            ".kt", ".sql", ".sh", ".bat", ".ps1", ".log", ".tex"}


# ------------------------------------------------------------------------------ embeddings
class Embedder:
    name = "none"
    dims = 0

    def embed(self, texts: list[str]) -> list[list[float]] | None:
        return None


class HashingEmbedder(Embedder):
    """Local, deterministic, model-free: signed feature hashing of word unigrams+bigrams and char 4-grams,
    log-scaled and L2-normalised. Weaker than a neural embedder but real and offline."""
    name = "hashing"

    def __init__(self, dims: int = 512):
        self.dims = dims

    def _vec(self, text: str) -> list[float]:
        v = [0.0] * self.dims
        words = re.findall(r"[a-z0-9]+", text.lower())
        feats = words + [a + "_" + b for a, b in zip(words, words[1:])]
        compact = " ".join(words)
        feats += [compact[i:i + 4] for i in range(0, max(0, len(compact) - 3), 2)]
        for f in feats:
            h = int.from_bytes(hashlib.blake2b(f.encode(), digest_size=8).digest(), "little")
            v[h % self.dims] += 1.0 if (h >> 63) & 1 else -1.0
        v = [math.copysign(math.log1p(abs(x)), x) for x in v]
        n = math.sqrt(sum(x * x for x in v)) or 1.0
        return [x / n for x in v]

    def embed(self, texts):
        return [self._vec(t) for t in texts]


class HTTPEmbedder(Embedder):
    def __init__(self, kind: str, base_url: str, model: str, api_key: str = ""):
        self.kind, self.base, self.model, self.key = kind, base_url.rstrip("/"), model, api_key
        self.name = f"{kind}:{model}"

    def embed(self, texts):
        if self.kind == "ollama":
            url, payload = self.base + "/api/embed", {"model": self.model, "input": texts}
        else:
            url, payload = self.base + "/embeddings", {"model": self.model, "input": texts}
        req = urllib.request.Request(url, json.dumps(payload).encode(), {"Content-Type": "application/json",
                                     **({"Authorization": f"Bearer {self.key}"} if self.key else {})})
        with urllib.request.urlopen(req, timeout=120) as r:
            data = json.loads(r.read())
        vecs = data.get("embeddings") or [d["embedding"] for d in data.get("data", [])]
        if vecs:
            self.dims = len(vecs[0])
        return vecs


def make_embedder(cfg) -> Embedder:
    e = cfg.embeddings or {}
    prov = e.get("provider", "hashing")
    if prov == "hashing":
        return HashingEmbedder(int(e.get("dims", 512)))
    if prov in ("ollama", "openai"):
        base = e.get("base_url") or cfg.base_url
        return HTTPEmbedder(prov, base, e.get("model", "nomic-embed-text"), cfg.api_key)
    return Embedder()


def pack(vec: list[float] | None) -> bytes | None:
    return array.array("f", vec).tobytes() if vec else None


def unpack(blob: bytes | None) -> list[float] | None:
    if not blob:
        return None
    a = array.array("f")
    a.frombytes(blob)
    return list(a)


def cosine(a, b) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a)) or 1.0
    nb = math.sqrt(sum(y * y for y in b)) or 1.0
    return dot / (na * nb)


# ------------------------------------------------------------------------------ chunking
def chunk_text(text: str, target_chars: int = 1800, overlap: int = 200) -> list[dict]:
    """Split on headings/blank lines, pack to ~target size, keep char offsets and the active heading."""
    heading = ""
    paras = [(m.start(), m.end()) for m in re.finditer(r"[^\n](?:.|\n(?!\n))*", text)]
    chunks, cur_start, cur_end = [], None, None
    for s, e in paras:
        para = text[s:e]
        hm = re.match(r"\s*(#{1,6} .+|[A-Z][^\n]{0,80}\n[=-]{3,})", para)
        if hm:
            heading = hm.group(1).splitlines()[0].lstrip("# ").strip()
        if cur_start is None:
            cur_start, cur_end, cur_heading = s, e, heading
        elif e - cur_start <= target_chars:
            cur_end = e
        else:
            chunks.append((cur_start, cur_end, cur_heading))
            cur_start = max(cur_end - overlap, s) if overlap and cur_end - overlap > cur_start else s
            cur_end, cur_heading = e, heading
        while cur_end - cur_start > target_chars * 1.5:  # very long paragraph: hard split
            cut = cur_start + target_chars
            chunks.append((cur_start, cut, cur_heading))
            cur_start = cut - overlap
    if cur_start is not None:
        chunks.append((cur_start, cur_end, cur_heading))
    return [{"text": text[s:e], "start": s, "end": e, "heading": h} for s, e, h in chunks if text[s:e].strip()]


def extract_text(path: Path) -> tuple[str, dict]:
    suf = path.suffix.lower()
    if suf == ".pdf":
        try:
            from pypdf import PdfReader
        except ImportError:
            raise RuntimeError("PDF support needs `pip install pypdf`") from None
        r = PdfReader(str(path))
        pages = [(p.extract_text() or "") for p in r.pages]
        text = "".join(f"\n\n[page {i + 1}]\n{t}" for i, t in enumerate(pages))
        return text, {"pages": len(pages), "type": "pdf"}
    if suf in (".html", ".htm"):
        from .web import html_to_text
        raw = path.read_text(encoding="utf-8", errors="replace")
        text, meta = html_to_text(raw)
        return text, {"type": "html", **meta}
    if suf == ".docx":
        try:
            import docx  # python-docx
        except ImportError:
            raise RuntimeError("DOCX support needs `pip install python-docx`") from None
        d = docx.Document(str(path))
        return "\n\n".join(p.text for p in d.paragraphs), {"type": "docx"}
    if suf in TEXT_EXT or suf == "":
        return path.read_text(encoding="utf-8", errors="replace"), {"type": "text"}
    raise RuntimeError(f"unsupported file type {suf}")


# ------------------------------------------------------------------------------ retriever
class Retriever:
    def __init__(self, store: Store, embedder: Embedder):
        self.store, self.embedder = store, embedder

    def ingest(self, path: Path, label: str | None = None) -> dict:
        text, meta = extract_text(path)
        chunks = chunk_text(text)
        try:
            vecs = self.embedder.embed([c["text"] for c in chunks]) if chunks else []
        except Exception as e:
            vecs, meta["embedding_error"] = None, str(e)[:200]
        for c, v in zip(chunks, vecs or []):
            c["embedding"] = pack(v)
        did = self.store.add_document(str(path), label or path.name, sha256(text), {**meta, "embedder": self.embedder.name},
                                      chunks)
        return {"doc_id": did, "chunks": len(chunks), "chars": len(text), "embedded": bool(vecs), **meta}

    def search(self, query: str, k: int = 8, doc_ids: list[str] | None = None, path_glob: str | None = None,
               min_score: float = 0.0) -> list[dict]:
        lex = self.store.chunk_search_fts(query, limit=50, doc_ids=doc_ids)
        ranked: dict[int, dict] = {}
        for rank, r in enumerate(lex):
            ranked.setdefault(r["id"], {"row": r, "rrf": 0.0, "bm25": r["score"], "cos": None})
            ranked[r["id"]]["rrf"] += 1.0 / (60 + rank)
        qv = None
        try:
            qv = (self.embedder.embed([query]) or [None])[0]
        except Exception:
            qv = None
        if qv:
            scored = []
            for r in self.store.all_chunks(doc_ids):
                v = unpack(r["embedding"])
                if v and len(v) == len(qv):
                    scored.append((cosine(qv, v), r))
            scored.sort(key=lambda x: -x[0])
            for rank, (cs, r) in enumerate(scored[:50]):
                e = ranked.setdefault(r["id"], {"row": r, "rrf": 0.0, "bm25": None, "cos": cs})
                e["cos"] = cs
                e["rrf"] += 1.0 / (60 + rank)
        out = []
        for e in sorted(ranked.values(), key=lambda e: -e["rrf"]):
            r = e["row"]
            if path_glob and not Path(r["path"]).match(path_glob):
                continue
            if e["rrf"] < min_score:
                continue
            out.append({"chunk_id": r["id"], "doc_id": r["doc_id"], "path": r["path"], "heading": r["heading"],
                        "start": r["start"], "end": r["end_"], "text": r["text"], "score": round(e["rrf"], 5),
                        "bm25": e["bm25"], "cosine": None if e["cos"] is None else round(e["cos"], 4)})
            if len(out) >= k:
                break
        return out


def rank_texts(query: str, items: list[tuple[str, str]], embedder: Embedder) -> dict[str, float]:
    """Relevance of in-memory items (id, text) to a query: lexical overlap + embedding cosine, each in [0,1]."""
    q = set(re.findall(r"[a-z0-9]{3,}", query.lower()))
    try:
        vecs = embedder.embed([query] + [t for _, t in items]) or []
    except Exception:
        vecs = []
    out = {}
    for i, (iid, text) in enumerate(items):
        words = set(re.findall(r"[a-z0-9]{3,}", text.lower()))
        lex = len(q & words) / (len(q) or 1)
        cs = cosine(vecs[0], vecs[i + 1]) if len(vecs) == len(items) + 1 else 0.0
        out[iid] = 0.5 * lex + 0.5 * max(0.0, cs)
    return out
