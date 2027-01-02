"""Which Claude folder holds the installs, and whether a record names one of them.

A Claude profile (``CLAUDE_CONFIG_DIR``) may link its ``plugins`` folder to the
account's ``~/.claude/plugins``; records then carry the path through that link.
"""
import os
from pathlib import Path

from memvane.kernel.bundle_paths import claude_install_root, owned_real_path


def install_home(claude, account):
    """``account`` when the ``plugins`` link of the profile ``claude`` leads to the account's, else ``claude``."""
    claude, account = Path(claude), Path(account)
    try:
        plugins = account.resolve(strict=True) / 'plugins'
        if (claude / 'plugins').is_symlink() and owned_real_path(claude / 'plugins', plugins / 'cache') == plugins:
            return account
    except (OSError, ValueError):
        pass  # ``host_bundle._candidate`` refuses a linked plugins folder.
    return claude


def configured():
    """The install home of this process's own configuration."""
    account = Path.home() / '.claude'
    return install_home(os.environ.get('CLAUDE_CONFIG_DIR') or account, account)


def records(row, root):
    """Whether ``installPath`` of ``row`` leads to the verified bundle folder ``root``."""
    try:
        return claude_install_root(row.get('installPath'), root.parents[3], root.parents[1].name, root.name) == root
    except ValueError:
        return False
