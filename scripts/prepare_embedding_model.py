"""Downloads all-MiniLM-L6-v2 and shrinks it to 8-bit weights: 90 MB to 23 MB, 4x faster on a CPU.

uv run --no-project --with onnx --with onnxruntime python scripts/prepare_embedding_model.py
"""

import hashlib
import io
import sys
import tarfile
import tempfile
import urllib.request
from pathlib import Path

from onnxruntime.quantization import QuantType, quantize_dynamic

URL = "https://chroma-onnx-models.s3.amazonaws.com/all-MiniLM-L6-v2/onnx.tar.gz"
SHA256 = "913d7300ceae3b2dbc2c50d1de4baacab4be7b9380491c27fab7418616a16ec3"


def main(target: Path) -> None:
    if (target / "model.onnx").exists():
        return
    with urllib.request.urlopen(URL, timeout=300) as r:
        archive = r.read()
    if hashlib.sha256(archive).hexdigest() != SHA256:
        sys.exit("the download does not match the expected hash")
    target.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar, tempfile.TemporaryDirectory() as tmp:
        full = Path(tmp) / "full.onnx"
        full.write_bytes(tar.extractfile("onnx/model.onnx").read())
        (target / "tokenizer.json").write_bytes(tar.extractfile("onnx/tokenizer.json").read())
        quantize_dynamic(full, target / "model.onnx", weight_type=QuantType.QInt8)


if __name__ == "__main__":
    main(Path(sys.argv[1] if len(sys.argv) > 1 else "models/all-MiniLM-L6-v2"))
