"""Download the embedding model (all-MiniLM-L6-v2, int8 ONNX, about 23 MB, Apache-2.0)."""
import os
import sys
import urllib.request
from pathlib import Path

BASE = "https://huggingface.co/Xenova/all-MiniLM-L6-v2/resolve/main/"
FILES = {"model.onnx": "onnx/model_quantized.onnx", "tokenizer.json": "tokenizer.json"}

dest = Path(os.getenv("EMBED_MODEL_DIR", Path(__file__).resolve().parents[1] / ".models" / "minilm"))
dest.mkdir(parents=True, exist_ok=True)
for name, remote in FILES.items():
    target = dest / name
    if target.exists():
        continue
    print("downloading", remote, file=sys.stderr)
    tmp = target.with_suffix(".part")
    urllib.request.urlretrieve(BASE + remote, tmp)
    tmp.rename(target)
print("model ready in", dest)
