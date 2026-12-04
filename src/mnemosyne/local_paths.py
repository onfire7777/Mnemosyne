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
    from mnemosyne.project_observations import _is_raw_repo_path

    missing, checked = [], 0
    for token in dict.fromkeys(_PATH_TOKEN.findall(str(text or ""))):
        token = token.rstrip(".")
        # A file name with a directory: prose like "and/or" and bare names are not checkable.
        if "/" not in token or "." not in os.path.basename(token) or token.startswith(("~", "..")) \
                or not _is_raw_repo_path(token):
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
