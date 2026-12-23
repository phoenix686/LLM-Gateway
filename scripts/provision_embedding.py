"""Download and verify the pinned public MiniLM model for local inference."""
import argparse
import hashlib
from pathlib import Path

from huggingface_hub import snapshot_download

REVISION = "1110a243fdf4706b3f48f1d95db1a4f5529b4d41"
WEIGHTS_SHA256 = "53aa51172d142c89d9012cce15ae4d6cc0ca6895895114379cacb4fab128d9db"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", default=".codex-deps/models/all-MiniLM-L6-v2")
    args = parser.parse_args()
    root = Path(args.directory)
    snapshot_download("sentence-transformers/all-MiniLM-L6-v2", revision=REVISION, local_dir=root,
        allow_patterns=["*.json", "*.txt", "*.safetensors", "*.model", "*.vocab", "modules.json"])
    checksum = hashlib.sha256()
    with (root / "model.safetensors").open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            checksum.update(chunk)
    if checksum.hexdigest() != WEIGHTS_SHA256:
        raise ValueError("Embedding model checksum does not match the pinned revision")
    print("Pinned local embedding weights verified")


if __name__ == "__main__":
    main()
