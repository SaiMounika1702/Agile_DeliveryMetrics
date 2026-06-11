"""
list_jira_users.py
------------------
Lists all active users from a configured Jira instance.
Useful for verifying display names / account IDs before setting APPROVED_ASSIGNEES.

Usage:
    python jira/list_jira_users.py --instance wk 2              # all users from WK Instance 2
    python jira/list_jira_users.py --instance wk 1              # all users from WK Instance 1
    python jira/list_jira_users.py --instance tp 1              # all users from TP
    python jira/list_jira_users.py --search "Ahuja"             # filter by single name
    python jira/list_jira_users.py --search "Ishan" "Lalit"     # multiple search terms (OR)
"""

import configparser
import json
import sys
import time
from pathlib import Path

import requests
from requests.auth import HTTPBasicAuth

CONFIG_PATH = Path(__file__).parent.parent / "config" / "config.ini"


def get_instance(config, section: str, index: int) -> dict:
    key = f"_{index}" if index > 0 else ""
    # Try numbered key first, then plain key for index 1
    url_key   = f"JIRA_URL_{index}"
    plain_url = "JIRA_URL"

    if config.has_option(section, url_key):
        return {
            "name":      config.get(section, f"JIRA_NAME_{index}",      fallback=f"Instance {index}"),
            "url":       config.get(section, url_key),
            "email":     config.get(section, f"JIRA_EMAIL_{index}",     fallback=""),
            "token":     config.get(section, f"JIRA_API_TOKEN_{index}", fallback=""),
            "auth_type": config.get(section, f"JIRA_AUTH_TYPE_{index}", fallback="bearer"),
        }
    elif index == 1 and config.has_option(section, plain_url):
        return {
            "name":      config.get(section, "JIRA_NAME",      fallback="Instance 1"),
            "url":       config.get(section, plain_url),
            "email":     config.get(section, "JIRA_EMAIL",     fallback=""),
            "token":     config.get(section, "JIRA_API_TOKEN", fallback=""),
            "auth_type": config.get(section, "JIRA_AUTH_TYPE", fallback="bearer"),
        }
    else:
        raise ValueError(f"No Jira instance {index} found in config [{section}].")


def make_session(inst: dict) -> requests.Session:
    session = requests.Session()
    session.headers.update({"Accept": "application/json"})
    if inst["auth_type"].lower() == "basic":
        session.auth = HTTPBasicAuth(inst["email"], inst["token"])
    else:
        session.headers["Authorization"] = f"Bearer {inst['token']}"
    return session


def _get(session: requests.Session, base_url: str, path: str, params=None) -> dict | list:
    url  = f"{base_url}{path}"
    resp = session.get(url, params=params, timeout=30, allow_redirects=False)
    if resp.is_redirect or resp.status_code in (301, 302, 303, 307, 308):
        raise ConnectionError(f"Auth redirect → {resp.headers.get('Location', '?')}")
    if not resp.ok:
        raise ConnectionError(f"HTTP {resp.status_code}: {resp.text[:300]}")
    ct = resp.headers.get("Content-Type", "")
    if "application/json" not in ct:
        raise ConnectionError(f"Expected JSON but got '{ct}'.\n"
                              f"Response: {resp.text[:400]}")
    return resp.json()


def _matches(user: dict, filters: list[str]) -> bool:
    """
    Return True if the display name matches ANY filter term (OR logic).

    Each filter term is treated as a name-aware pattern:
      "Ishan"  → matches ishan/kishan/krishan/harikishan but NOT dishant/nishant
      "Lalit"  → matches lalit/lalitha/srilalitha (substring on display name)

    Special rules built for common South Asian compound name patterns:
      - "ishan" matches only when preceded by start-of-word or the letter k/kr
      - All other terms use simple case-insensitive substring on display name
    """
    import re
    if not filters:
        return True
    display = (user.get("displayName") or "").lower()

    ISHAN_PAT = re.compile(r'(?:^|(?<=\s)|k)ishan|krishan', re.IGNORECASE)

    for f in filters:
        fl = f.lower()
        if fl == "ishan":
            if ISHAN_PAT.search(display):
                return True
        else:
            if fl in display:
                return True
    return False


def list_users_cloud(session: requests.Session, base_url: str,
                     name_filters: list[str]) -> list[dict]:
    """Atlassian Cloud: GET /rest/api/3/users/search (paginated, OR filter)."""
    users     = []
    start_at  = 0
    page_size = 50
    while True:
        data = _get(session, base_url, "/rest/api/3/users/search",
                    params={"startAt": start_at, "maxResults": page_size})
        if not isinstance(data, list):
            break
        users.extend(data)
        if len(data) < page_size:
            break
        start_at += len(data)
        time.sleep(0.1)

    return [
        u for u in users
        if u.get("accountType") == "atlassian"
        and u.get("active", True)
        and _matches(u, name_filters)
    ]


def list_users_dc(session: requests.Session, base_url: str,
                  name_filters: list[str]) -> list[dict]:
    """Data Center: GET /rest/api/2/user/search (paginated, OR filter)."""
    query     = name_filters[0] if len(name_filters) == 1 else "."
    users     = []
    start_at  = 0
    page_size = 50
    while True:
        data = _get(session, base_url, "/rest/api/2/user/search",
                    params={"username": query, "startAt": start_at,
                            "maxResults": page_size, "includeActive": True})
        if not isinstance(data, list):
            break
        users.extend(data)
        if len(data) < page_size:
            break
        start_at += len(data)
        time.sleep(0.1)

    return [u for u in users if _matches(u, name_filters)]


def print_users(users: list[dict], is_cloud: bool) -> None:
    if not users:
        print("  (no users found)")
        return

    # Sort by display name
    users = sorted(users, key=lambda u: (u.get("displayName") or "").lower())

    if is_cloud:
        hdr = f"{'Display Name':<35} {'Account ID':<45} {'Email'}"
        sep = "-" * 110
        print(hdr)
        print(sep)
        for u in users:
            print(f"{(u.get('displayName') or ''):<35} "
                  f"{(u.get('accountId') or ''):<45} "
                  f"{(u.get('emailAddress') or '')}")
    else:
        hdr = f"{'Display Name':<35} {'Username':<30} {'Email'}"
        sep = "-" * 100
        print(hdr)
        print(sep)
        for u in users:
            print(f"{(u.get('displayName') or ''):<35} "
                  f"{(u.get('name') or ''):<30} "
                  f"{(u.get('emailAddress') or '')}")

    print(f"\nTotal: {len(users)} user(s)")


# ── Main ─────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    config = configparser.ConfigParser()
    config.read(CONFIG_PATH)

    # Parse CLI args
    section      = "wk"
    inst_index   = 2
    # Default: always filter for Ishan or Lalit unless --search overrides
    name_filters: list[str] = ["Ishan", "Lalit"]

    args = sys.argv[1:]
    i = 0
    while i < len(args):
        if args[i] == "--instance" and i + 2 < len(args):
            section    = args[i + 1].lower()
            inst_index = int(args[i + 2])
            i += 3
        elif args[i] == "--search":
            # Consume all following non-flag tokens as search terms
            i += 1
            while i < len(args) and not args[i].startswith("--"):
                name_filters.append(args[i])
                i += 1
        else:
            i += 1

    try:
        inst = get_instance(config, section, inst_index)
    except ValueError as e:
        print(f"❌ {e}")
        sys.exit(1)

    is_cloud = inst["auth_type"].lower() == "basic"
    session  = make_session(inst)

    print(f"\n📋 Listing users from: {inst['name']}  ({inst['url']})")
    print(f"   Auth type : {'Cloud (Basic)' if is_cloud else 'Data Center (Bearer)'}")
    if name_filters:
        print(f"   Filter    : {name_filters}  (OR)")
    print()

    try:
        if is_cloud:
            users = list_users_cloud(session, inst["url"], name_filters)
        else:
            users = list_users_dc(session, inst["url"], name_filters)
        print_users(users, is_cloud)
    except ConnectionError as e:
        print(f"❌ {e}")
        sys.exit(1)
