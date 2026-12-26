"""Identify the public WOM release repository across GitHub owner renames."""
from functools import lru_cache
from http.client import HTTPException
import json
import re
import urllib.error
import urllib.parse
import urllib.request


REPOSITORY_ID = 1246801493
REPOSITORY_URL = f"https://api.github.com/repositories/{REPOSITORY_ID}"
HISTORICAL_OWNER = "mow-coding"
WHEEL_PATH = re.compile(
    r"^/(?P<owner>[A-Za-z0-9][A-Za-z0-9-]{0,38})/zettel-kasten/releases/download/"
    r"v(?P<version>(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)(?:b[1-9][0-9]*)?)/"
    r"wom_kit-(?P=version)-py3-none-any\.whl$"
)


class RepositoryIdentityRateLimited(Exception):
    """The fixed GitHub repository lookup was throttled, with no verified owner."""


def _rate_limited(error: urllib.error.HTTPError) -> bool:
    if error.geturl() != REPOSITORY_URL or error.code not in {403, 429}:
        return False
    if error.code == 429:
        return True
    # A plain 403 may be a permission failure. Secondary limits can leave
    # remaining quota, so also check GitHub's message without exposing it.
    headers = {key.lower(): value for key, value in (error.headers or {}).items()}
    if headers.get("x-ratelimit-remaining") == "0":
        return True
    try:
        raw = error.read(8193)
        if len(raw) > 8192:
            return False
        reply = json.loads(raw)
    except (OSError, ValueError, HTTPException, RecursionError):
        return False
    message = reply.get("message") if isinstance(reply, dict) else None
    return isinstance(message, str) and message.lower().startswith(
        ("api rate limit exceeded", "you have exceeded a secondary rate limit")
    )


@lru_cache(maxsize=1)
def _current_repository() -> str:
    # GitHub's numeric repository ID survives an owner rename. Never use
    # a caller-supplied URL for the lookup or persist its reply.
    request = urllib.request.Request(
        REPOSITORY_URL,
        headers={"Accept": "application/vnd.github+json", "User-Agent": "wom-kit-project-runtime"},
    )
    with urllib.request.urlopen(request, timeout=5) as response:
        if response.geturl() != REPOSITORY_URL:
            raise ValueError("unexpected repository metadata redirect")
        raw = response.read(32_769)
    if len(raw) > 32_768:
        raise ValueError("repository metadata exceeds limit")
    document = json.loads(raw)
    if not isinstance(document, dict) or document.get("id") != REPOSITORY_ID:
        raise ValueError("unexpected repository identity")
    name = document.get("full_name")
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/zettel-kasten", name):
        raise ValueError("unexpected release repository name")
    return name


def resolve_official_wheel(
    url: str, *, expected_version: str | None = None, preflight_repository: bool = False,
) -> re.Match | None:
    parsed = urllib.parse.urlparse(url)
    if (parsed.scheme != "https" or parsed.netloc.lower() != "github.com"
            or parsed.params or parsed.query or parsed.fragment):
        return None
    match = WHEEL_PATH.fullmatch(parsed.path)
    if not match or (expected_version is not None and match["version"] != expected_version):
        return None
    # An installed wheel may record the historical owner even though GitHub
    # now redirects its download. On update approval, resolve that move before
    # reserving a transaction. The redirect handler still checks the exact hop
    # against the same cached numeric-ID lookup. Failures never enter the cache.
    historical = match["owner"] == HISTORICAL_OWNER
    if historical and not preflight_repository:
        return match
    try:
        current = _current_repository()
    except urllib.error.HTTPError as error:
        with error:
            if _rate_limited(error):
                raise RepositoryIdentityRateLimited() from None
        return None
    except (OSError, ValueError, HTTPException, RecursionError):
        return None
    return match if historical or current == match["owner"] + "/zettel-kasten" else None


def official_wheel_match(url: str) -> re.Match | None:
    """Callers that only need a trust decision treat unavailable identity as unverified."""
    try:
        return resolve_official_wheel(url)
    except RepositoryIdentityRateLimited:
        return None


def repository_move(source_url: str, target_url: str) -> bool:
    source = official_wheel_match(source_url)
    if not source or source["owner"] != HISTORICAL_OWNER:
        return False
    target = resolve_official_wheel(target_url, expected_version=source["version"])
    return bool(target and target["owner"] != HISTORICAL_OWNER)
