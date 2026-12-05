"""Skip-suppression and recovery-record helpers for wiki dedup resolution."""
from __future__ import annotations

import json
import os
import stat
import uuid
from pathlib import Path

from memvane.wiki.dedup import wiki_dedup_scan as dedup_scan

now_iso = dedup_scan.now_iso


def _skip_row(first: str, second: str, texts: dict[str, str], *,
              evidence=None, route_scope=None, verdict=None, reason=None) -> dict:
    row = {
        "pageA": first,
        "pageB": second,
        "pageAHash": dedup_scan.body_hash(texts[first]),
        "pageBHash": dedup_scan.body_hash(texts[second]),
        "skippedAt": now_iso(),
    }
    extras = (("evidence", evidence), ("routeScope", route_scope), ("verdict", verdict), ("reason", reason))
    for key, value in extras:
        if value is not None and (key != "reason" or value):
            row[key] = value
    return row


def record_skip(root: Path, wiki_root: Path, compile_dir: Path, entry: dict, *,
                reviewed=None, evidence=None, route_scope=None, verdict=None, reason=None) -> bool:
    """Record the skip judgment as a ``dedup`` suppression so the scanner does
    not re-queue this pair while both bodies are unchanged.

    Returns False -- recording NOTHING -- for stale skips: either page
    missing, path-unsafe, or unreadable. A stale skip is not a content
    judgment, and recording one would create a bogus permanent suppression.
    Recording failure never fails the skip itself.

    The hashes are computed HERE, by the CLI, at skip time -- never supplied
    by the resolver agent (an agent-supplied hash would be nondeterministic).

    An unwritable ledger returns False (working-rules 1): without the row the scanner
    re-queues this pair and the judge re-bills it, so the failure is visible
    (`recorded: false` in the CLI's JSON) rather than a traceback.
    """
    page_a = entry.get("pageA")
    page_b = entry.get("pageB")
    if not (isinstance(page_a, str) and isinstance(page_b, str)) or page_a == page_b:
        return False
    texts: dict[str, str] = {}
    for rel in (page_a, page_b):
        if reviewed is not None:
            texts[rel] = reviewed[rel][1]
            continue
        target = (wiki_root / rel).resolve()
        try:
            target.relative_to(wiki_root)
        except ValueError:
            return False
        if not target.is_file():
            return False  # stale skip: no content judgment happened
        try:
            texts[rel] = target.read_text(encoding="utf-8")
        except OSError:
            return False
    from memvane.wiki.pipeline import api as pipeline
    first, second = sorted((page_a, page_b))  # order-independent pair key
    row = _skip_row(first, second, texts, evidence=evidence, route_scope=route_scope,
                    verdict=verdict, reason=reason)
    return pipeline.set_suppression(root, 'dedup', first + '\n' + second,
                                    row['pageAHash'] + ':' + row['pageBHash'], row)


def record_recovery(compile_dir: Path, delete_rel: str, paired_with: str, content: str) -> Path:
    """Keep a non-trimmed, private copy before selected-Laya card deletion."""
    recovery_dir = compile_dir / 'dedup-recovery'
    recovery_dir.mkdir(mode=0o700, exist_ok=True)
    info = recovery_dir.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
            or info.st_mode & 0o077):
        raise ValueError('unsafe_dedup_recovery_dir')
    path = recovery_dir / (uuid.uuid4().hex + '.json')
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as output:
            json.dump({'deletedPath': delete_rel, 'pairedWith': paired_with,
                       'content': content, 'savedAt': now_iso()}, output,
                      ensure_ascii=False, sort_keys=True)
            output.write('\n')
            output.flush()
            os.fsync(output.fileno())
        directory_fd = os.open(recovery_dir, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except Exception:
        path.unlink(missing_ok=True)
        raise
    return path
