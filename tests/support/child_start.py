"""Start-up files (``sitecustomize.py``) that tests put in front of a child's PYTHONPATH.

``site`` catches an ``Exception`` a start-up file raises, prints one line and
runs the child anyway, without the stand-ins the test relies on. A start-up
file written here ends such a child with a non-zero exit code instead.
"""
from __future__ import annotations

from pathlib import Path

_STARTUP = '''\
try:
    exec(compile(%r, '<test sitecustomize>', 'exec'), globals())
except Exception:
    import traceback
    traceback.print_exc()
    raise SystemExit('test sitecustomize failed') from None
'''


def write_sitecustomize(directory, source: str) -> Path:
    """Write ``source`` as ``directory``'s start-up file; a failure in it ends the child."""
    path = Path(directory) / 'sitecustomize.py'
    path.write_text(_STARTUP % source, encoding='utf-8')
    return path
