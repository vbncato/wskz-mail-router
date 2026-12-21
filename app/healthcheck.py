"""Container healthcheck: the API answers /ready and serves the Swagger page. Standard library only."""

import sys
import urllib.request

for path in ("/ready", "/api/v1/docs"):
    with urllib.request.urlopen("http://127.0.0.1:8000" + path, timeout=3) as response:
        if response.status != 200:
            sys.exit(1)
