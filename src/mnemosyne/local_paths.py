"""Canonical local workspace paths shared by capture and historical replay."""
from __future__ import annotations

import os
import re
from urllib.parse import unquote, urlsplit


def normalize_workspace(value):
    if not isinstance(value, str) or not value or '\0' in value:
        return None
    if value[:5].casefold() == 'file:':
        try:
            parsed = urlsplit(value)
        except ValueError:
            return None
        if parsed.netloc.casefold() not in {'', 'localhost'} or parsed.query or parsed.fragment:
            return None
        value = unquote(parsed.path)
    if '\0' in value or not os.path.isabs(value):
        return None
    return os.path.normpath(value)


def same_workspace(a, b):
    """True when two normalized workspaces are equal or one contains the other (a cwd subdirectory)."""
    if not a or not b:
        return False
    try:
        return os.path.commonpath([a, b]) in {a, b}
    except ValueError:
        return False


_PATH_TOKEN = re.compile(r"[\w.~/-]+")


def missing_cited_paths(text, root, limit=8):
    """File paths a memory cites under ``root`` that no longer exist there; stat calls only."""
    missing, checked = [], 0
    for token in dict.fromkeys(_PATH_TOKEN.findall(str(text or ""))):
        token = token.rstrip(".")
        # A file name with a directory: prose like "and/or" and bare names are not checkable.
        if "/" not in token or "." not in os.path.basename(token) or token.startswith(("~", "..")) \
                or not is_raw_repo_path(token):
            continue
        path = os.path.normpath(os.path.join(root, token))
        if os.path.commonpath([root, path]) != root:
            continue
        checked += 1
        rel = os.path.relpath(path, root)
        # Flag only when the path's top folder exists here: otherwise it is relative to another base
        # (a repo-root path asked from a subdirectory) or a scheme-less URL such as github.com/a/b.py.
        if not os.path.lexists(path) and (os.sep not in rel or os.path.isdir(os.path.join(root, rel.split(os.sep)[0]))):
            missing.append(token)
        if checked >= limit:
            break
    return missing


_REPO_PATH_PREFIXES = (
    "./", "../", "~/", "src/", "test/", "tests/", "integrations/", "eval/",
    "docs/", "doc/", "sql/", "infra/", "scripts/", "lib/", "app/", "pkg/",
    "cmd/", "internal/", "config/", "configs/", ".github/", ".agents/",
    "mnemosyne/", "a/", "b/",
)
_CODE_CONFIG_EXT_RE = re.compile(
    r"\.(?:py|pyi|ts|tsx|js|jsx|mjs|cjs|rs|go|sql|md|rst|json|toml|yaml|yml|ini|cfg|sh|zsh|bash|c|cc|cpp|h|hpp|java|kt|swift|rb|php|css|scss|html|xml|lock|txt|csv|diff|patch)$",
    re.I,
)
_BRAND_DOT_NAMES = frozenset({
    "node.js", "next.js", "vue.js", "react.js", "nuxt.js", "three.js",
    "d3.js", "express.js", "bun.sh", "angular.js", "backbone.js",
    "ember.js", "svelte.js", "solid.js", "alpine.js", "chart.js",
    "p5.js", "pixi.js", "babylon.js", "reveal.js", "pdf.js",
    "meteor.js", "preact.js", "lit.js", "mithril.js", "koa.js",
})


def is_raw_repo_path(value: object) -> bool:
    if not isinstance(value, str):
        return False
    s = " ".join(value.split()).lstrip(" `'\"?!,;").rstrip(" `'\"?!,;:")
    if s.endswith(".") and not s.endswith(".."):
        s = s.rstrip(".")
    if not s or "://" in s or s.startswith("git@") or not any(ch.isalnum() for ch in s):
        return False
    if any(ch.isspace() for ch in s):
        tokens = s.split()
        return 1 <= len(tokens) <= 5 and any(is_raw_repo_path(tok) for tok in tokens)
    if "\\" in s:
        return True
    base = re.sub(r"(?::\d+(?::\d+)?|#[\w.-]+)$", "", s)
    if "/" in base:
        lower = base.casefold()
        if base.startswith(("/", "./", "../", "~/")) or lower.startswith(_REPO_PATH_PREFIXES):
            return True
        if base.count("/") >= 2 or "_" in base:
            return True
        segs = [seg for seg in base.split("/") if seg]
        for seg in segs:
            seg_cf = seg.casefold()
            if seg_cf in _BRAND_DOT_NAMES or re.fullmatch(r"v?\d+(?:\.\d+)+", seg, re.I):
                continue
            if seg.islower() or _CODE_CONFIG_EXT_RE.search(seg):
                return True
        return False
    if _CODE_CONFIG_EXT_RE.search(base) and base.casefold() not in _BRAND_DOT_NAMES:
        return not re.fullmatch(r"v?\d+(?:\.\d+)+", base, re.I)
    return False
