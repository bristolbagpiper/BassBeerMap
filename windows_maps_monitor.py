"""Hermes script-only shim for the default standalone BassBeerMap installation."""

import os
from pathlib import Path
import subprocess
import sys


def main():
    try:
        local_app_data = Path(os.environ['LOCALAPPDATA'])
        worker = local_app_data / 'BassBeerMap-MapsScheduler-v1' / 'windows_maps.py'
        if not local_app_data.is_absolute() or not worker.is_file():
            raise FileNotFoundError
        result = subprocess.run([sys.executable, '-I', '-S', '-B', str(worker), 'notify-once'],
                                stdin=subprocess.DEVNULL, timeout=90, check=False)
    except (KeyError, OSError, subprocess.TimeoutExpired):
        print('BassBeerMap Windows scheduler monitor could not run the installed worker.', file=sys.stderr)
        return 1
    if result.returncode:
        print('BassBeerMap Windows scheduler monitor worker failed.', file=sys.stderr)
        return result.returncode if result.returncode > 0 else 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
