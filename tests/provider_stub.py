"""Importable offline providers executed in disposable child processes."""
import os
import time
from pathlib import Path


def hang(marker):
    marker_path = Path(marker)
    tmp_path = marker_path.with_suffix(".tmp")
    tmp_path.write_text(str(os.getpid()))
    tmp_path.replace(marker_path)
    while True:
        time.sleep(1)


def echo(value):
    print('provider diagnostic output')
    return value


def fail():
    raise ConnectionError('https://example.invalid/?token=secret')
