"""Identify the public WOM release repository across GitHub owner renames."""
from functools import lru_cache
from http.client import HTTPException
import json
import re
import urllib.parse
import urllib.request


REPOSITORY_ID = 1246801493
HISTORICAL_OWNER = "mow-coding"
WHEEL_PATH = re.compile(
    r"^/(?P<owner>[A-Za-z0-9][A-Za-z0-9-]{0,38})/zettel-kasten/releases/download/"
    r"v(?P<version>(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)(?:b[1-9][0-9]*)?)/"
    r"wom_kit-(?P=version)-py3-none-any\.whl$"
)


@lru_cache(maxsize=1)
def _current_repository() -> str:
    # GitHub's numeric repository ID survives an owner rename. Never use
    # a caller-supplied URL for the lookup or persist its reply.
    url = f"https://api.github.com/repositories/{REPOSITORY_ID}"
    request = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json",
                                                   "User-Agent": "wom-kit-project-runtime"})
    with urllib.request.urlopen(request, timeout=5) as response:
        if response.geturl() != url:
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


def official_wheel_match(url: str) -> re.Match | None:
    parsed = urllib.parse.urlparse(url)
    if (parsed.scheme != "https" or parsed.netloc.lower() != "github.com"
            or parsed.params or parsed.query or parsed.fragment):
        return None
    match = WHEEL_PATH.fullmatch(parsed.path)
    if not match or match["owner"] == HISTORICAL_OWNER:
        return match
    try:
        current = _current_repository()
    except (OSError, ValueError, HTTPException):
        return None
    return match if current == match["owner"] + "/zettel-kasten" else None


def repository_move(source_url: str, target_url: str) -> bool:
    source = official_wheel_match(source_url)
    if not source or source["owner"] != HISTORICAL_OWNER:
        return False
    target = official_wheel_match(target_url)
    return bool(target and target["owner"] != HISTORICAL_OWNER and source["version"] == target["version"])
