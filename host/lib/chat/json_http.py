"""Small HTTPS transport for channel services. No redirects, proxy settings or ambient auth."""

import http.client
import json


def request_json(host, path, token, *, method="POST", payload=None, timeout=5):
    connection = http.client.HTTPSConnection(host, timeout=timeout)
    try:
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
        body = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(payload).encode()
        connection.request(method, path, body, headers)
        with connection.getresponse() as response:
            if response.status != 200:
                return response.status, response.getheader("Retry-After"), {}
            limit = 1024 * 1024
            raw = response.read(limit + 1)
            if len(raw) > limit:
                raise ValueError("JSON response too large")
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError("Expected a JSON object")
            return response.status, None, data
    finally:
        connection.close()
