"""Live vision check: render a known page in real Chromium, deliver the screenshot as a native image part to a local
vision model (Ollama), and assert the model perceives it. Run once: python -m acceptance.visual_live [--model NAME]
Writes reports/v030-completion/visual-live.json."""
import argparse
import base64
import hashlib
import json
import tempfile
import time
import urllib.request
from pathlib import Path

PAGE = ("<!doctype html><html lang='en'><meta charset='utf-8'><title>live</title><body style='margin:0;background:#fff'>"
        "<div style='position:absolute;left:60px;top:60px;width:220px;height:220px;background:#e00000'></div>"
        "<div style='position:absolute;left:340px;top:120px;font:bold 72px Arial;color:#000'>HELLO 42</div></body></html>")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="qwen3-vl:8b-instruct")
    ap.add_argument("--base-url", default="http://127.0.0.1:11434")
    ap.add_argument("--out", default="reports/v030-completion/visual-live.json")
    a = ap.parse_args()
    from harness.adapters import OllamaAdapter
    from harness.config import Config
    from harness.devserver import DevServer
    from harness.store import Store
    from harness.vision import hydrate, screenshot_ref
    from harness.visual_eval import judge
    from harness.visual_session import VisualSession
    t0 = time.time()
    with tempfile.TemporaryDirectory() as d:
        site = Path(d) / "site"
        site.mkdir()
        (site / "index.html").write_text(PAGE)
        with DevServer(site) as srv, VisualSession(viewport=(720, 400)) as s:
            s.open(srv.url)
            png = s.screenshot()
        store = Store(Path(d) / "data")
        try:
            tid = store.create_task(store.new_session(), "live vision", "t", {})
            p = store.dir / "artifacts" / "shot-live.png"
            p.parent.mkdir(exist_ok=True)
            p.write_bytes(png)
            ref = screenshot_ref(store, tid, p)
            cfg = Config(backend="ollama", base_url=a.base_url, model=a.model, vision=True, num_ctx=4096)
            ad = OllamaAdapter(cfg)
            prompt = "Describe what you see in this image: list each shape with its colour and transcribe any text exactly."
            msgs = hydrate(store, tid, [{"role": "user", "content": prompt, "image_refs": [ref]}])
            assert base64.b64decode(msgs[0]["images"][0]) == png
            r = ad.chat(msgs, think=False, max_tokens=300)
            low = r.content.lower()
            res = {"model": a.model, "backend": "ollama", "prompt": prompt, "reply": r.content,
                   "image": {"sha256": hashlib.sha256(png).hexdigest(), "bytes": len(png), "width": ref["width"], "height": ref["height"]},
                   "assert_mentions_red": "red" in low, "assert_mentions_42": "42" in low, "total_s": r.total_s, "prompt_tokens": r.prompt_tokens}
            try:
                j = judge(lambda m: ad.chat(m, think=False, max_tokens=700).content,
                          "A white page with a red square on the left and the bold text HELLO 42 on the right.", [("live screenshot", png)])
                res["judge"] = {k: j[k] for k in ("scores", "overall", "passed", "defects", "observations")}
            except Exception as e:  # judge output format is model dependent; recorded, not asserted
                res["judge_error"] = f"{type(e).__name__}: {e}"
            res["elapsed_s"] = time.time() - t0
            res["passed"] = res["assert_mentions_red"] and res["assert_mentions_42"]
        finally:
            store.close()
    try:  # release VRAM
        req = urllib.request.Request(a.base_url + "/api/generate", json.dumps({"model": a.model, "keep_alive": 0}).encode(),
                                     {"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=30).read()
    except Exception:
        pass
    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(res, indent=2))
    print(json.dumps(res, indent=2)[:3000])
    return 0 if res["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
