"""Path to the learning adapter in the running bundle."""
from pathlib import Path


def adapter_path() -> Path:
    return Path(__file__).with_name('adapter.py')


def running_adapter():
    return adapter_path().resolve()
