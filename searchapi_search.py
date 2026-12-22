"""SearchApi Google web search over its REST API, using the standard library."""

import json
import os
import time
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


ENDPOINT = "https://www.searchapi.io/api/v1/search"
USER_AGENT = "MiniAGI/SearchApiSearch (+https://github.com/muellerberndt/mini-agi)"
TIMEOUT = 30
MAX_RESULTS = 5
MAX_RESPONSE_BYTES = 1024 * 1024
NO_RESULTS = "Google didn't return any results."
RESOLVE_BUDGET = 60
RESOLVE_IDLE_ROUNDS = 2
DEFAULT_RETRY_AFTER = 2


def _call(request, timeout):
    """Send one request and return its JSON object, with readable HTTP errors."""
    try:
        with urlopen(request, timeout=timeout) as response:
            raw = response.read(MAX_RESPONSE_BYTES + 1)
    except HTTPError as error:
        reasons = {401: "invalid SEARCHAPI_API_KEY", 429: "rate limited"}
        reason = reasons.get(error.code, error.reason)
        raise RuntimeError(f"SearchApi HTTP error {error.code}: {reason}") from error
    if len(raw) > MAX_RESPONSE_BYTES:
        raise ValueError("SearchApi response is too large")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("SearchApi response is not a JSON object")
    return data


def _headers(api_key):
    return {"Accept": "application/json", "Authorization": f"Bearer {api_key}",
            "User-Agent": USER_AGENT}


def _resolve_enabled():
    value = os.getenv("SEARCHAPI_RESOLVE_LINKS", "true").strip().lower()
    return value not in ("false", "0", "no", "off")


def _resolve(api_key, pending):
    """Swap Google redirect tokens for publisher URLs; return {id: url} for those resolved."""
    resolved = {}
    deadline = time.monotonic() + RESOLVE_BUDGET
    idle = 0
    while pending and idle < RESOLVE_IDLE_ROUNDS:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        body = {"results": [{"link_token": token, "id": key} for key, token in pending.items()]}
        request = Request(f"{ENDPOINT}?engine=google_resolve",
                          data=json.dumps(body).encode(),
                          headers={**_headers(api_key), "Content-Type": "application/json"},
                          method="POST")
        try:
            data = _call(request, remaining)
        except Exception:  # pylint: disable=broad-exception-caught
            break  # Keep what earlier rounds resolved.
        rows = data.get("results")
        if not isinstance(rows, list):
            break
        found = False
        for row in rows:
            key = str(row.get("id")) if isinstance(row, dict) else None
            if key not in pending:
                continue
            link = row.get("link")
            if not row.get("link_token"):
                if isinstance(link, str) and link.startswith(("http://", "https://")):
                    resolved[key] = link
                    found = True
                del pending[key]
            elif row.get("error"):
                del pending[key]
        idle = 0 if found else idle + 1
        if pending and idle < RESOLVE_IDLE_ROUNDS and not _wait(data, deadline):
            break
    return resolved


def _wait(data, deadline):
    """Sleep for the Resolve API's retry_after, or return False when the budget is spent."""
    retry_after = data.get("retry_after")
    if not isinstance(retry_after, (int, float)) or retry_after < 0:
        retry_after = DEFAULT_RETRY_AFTER
    wait = min(retry_after, deadline - time.monotonic())
    if wait <= 0:
        return False
    time.sleep(wait)
    return True


def search(query: str) -> str:
    """Return up to five Google results as title, URL and snippet blocks."""
    if not query.strip():
        raise ValueError("Search query must not be empty")
    api_key = os.getenv("SEARCHAPI_API_KEY", "").strip()
    if not api_key:
        raise ValueError("SEARCHAPI_API_KEY must be set to use SEARCH_PROVIDER=searchapi")
    if not (api_key.isascii() and api_key.isprintable()):
        # http.client would repeat the whole header, key included, in its error.
        raise ValueError("SEARCHAPI_API_KEY contains invalid characters")
    request = Request(f"{ENDPOINT}?{urlencode({'engine': 'google', 'q': query})}",
                      headers=_headers(api_key), method="GET")
    data = _call(request, TIMEOUT)
    error = data.get("error")
    if error == NO_RESULTS:
        return "No results found."
    if error:
        raise RuntimeError(f"SearchApi error: {error}")
    hits = data.get("organic_results")
    if hits is None and data.get("search_metadata", {}).get("status") == "Success":
        return "No results found."
    if not isinstance(hits, list):
        raise ValueError("SearchApi response has no organic_results")
    rows = hits
    hits = [hit for hit in rows if isinstance(hit, dict) and hit.get("link")][:MAX_RESULTS]
    if rows and not hits:
        raise ValueError("SearchApi response has no usable organic_results")
    tokens = {str(index): hit["link_token"] for index, hit in enumerate(hits)
              if hit.get("link_token")}
    resolved = _resolve(api_key, tokens) if tokens and _resolve_enabled() else {}
    results = []
    for index, hit in enumerate(hits):
        link = resolved.get(str(index), hit["link"])
        title = hit.get("title") or link
        if link == hit["link"] and hit.get("link_token") and hit.get("domain"):
            title = f"{title} ({hit['domain']})"
        results.append(f"{title}\n{link}\n{hit.get('snippet') or ''}".strip())
    return "\n\n".join(results) if results else "No results found."
