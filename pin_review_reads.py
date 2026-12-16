"""Transient GitHub read failures eligible for pin review retries."""

import errno
from http.client import IncompleteRead
import re
import socket
from urllib.error import HTTPError, URLError


def retry_delay(error, *, allow_not_found=False):
    """Return the minimum delay in seconds, or None if the read must fail."""
    if isinstance(error, HTTPError):
        if error.code not in (500, 502, 503, 504) and not (allow_not_found and error.code == 404):
            return None
        values = [value.strip() for key, value in (error.headers or {}).items() if key.lower() == 'retry-after']
        if not values:
            return 0
        if len(values) == 1 and (seconds := re.fullmatch(r'0*([0-5])', values[0])):
            return int(seconds[1])
        return None
    if isinstance(error, URLError):
        error = error.reason
    if isinstance(error, socket.gaierror) and error.errno == socket.EAI_AGAIN:
        return 0
    if isinstance(error, (TimeoutError, ConnectionError, IncompleteRead)) or (
            isinstance(error, OSError) and error.errno == errno.ETIMEDOUT):
        return 0
    return None
