"""Embed extracted media text using the configured host embedding vector space."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys

ROOT = Path(os.environ.get('MNEMOSYNE_HOST_ROOT', Path.home() / '.local/share/mnemosyne'))
_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))
if _HERE == (ROOT / 'codex').resolve():
    _release_manifest = ROOT / 'codex/active-release.json'
    if _release_manifest.exists():
        _release_root = Path(json.loads(_release_manifest.read_text())['path']).resolve()
        if _release_root.parent != (ROOT / 'releases').resolve() or not (_release_root / 'mnemosyne').is_dir():
            raise RuntimeError('Installed memory release is invalid')
        if str(_release_root) not in sys.path:
            sys.path.insert(0, str(_release_root))

from mnemosyne.media_embedded_text import extract_embedded_text  # noqa: E402
from retrieval_config import embedding_provider  # noqa: E402


def embed_media_request(request: dict, path: Path) -> dict[str, list[float]]:
    text, _sources = extract_embedded_text(path.read_bytes(), media_type=request.get('media_type', ''))
    if not text.strip():
        metadata = request.get('metadata') or {}
        text = '\n'.join(
            str(metadata.get(key) or '')
            for key in ('derived_text', 'ocr_text', 'transcript', 'caption', 'alt_text', 'description')
        ).strip()
    if not text:
        # no shared placeholder vector: the caller stores the row and text maintenance fills it later
        raise SystemExit('no embeddable text in media asset')
    return {'embedding': embedding_provider().embed_sensitive(text)}


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if not args:
        raise ValueError('media_embedding.py requires a media file path argument')
    request = json.load(sys.stdin)
    path = Path(args[-1])
    print(json.dumps(embed_media_request(request, path)))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
