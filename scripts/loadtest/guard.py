"""Where the load test may send requests: this machine, nowhere else (ticket M4-08).

    python guard.py http://127.0.0.1:8080     exit 0, prints the port
    python guard.py http://example.com         exit 2

Only the literal address 127.0.0.1 over plain http is accepted, written without
user info, a path, a query or a fragment. "localhost", other loopback spellings,
names that merely start with 127.0.0.1, and every other host are refused: a name
can be pointed anywhere, and a typo must not turn a load test into an attack.
"""

import re
import sys

_ALLOWED = re.compile(r"http://127\.0\.0\.1:([0-9]{1,5})/?")


def port_of(url):
    """The port, or None if url is not exactly http://127.0.0.1:<port>."""
    match = _ALLOWED.fullmatch(url) if isinstance(url, str) else None
    if not match:
        return None
    port = int(match.group(1))
    return port if 1 <= port <= 65535 else None


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else ""
    found = port_of(target)
    if found is None:
        print(f"refused: the load test may only target http://127.0.0.1:<port>, not {target!r}",
              file=sys.stderr)
        sys.exit(2)
    print(found)
