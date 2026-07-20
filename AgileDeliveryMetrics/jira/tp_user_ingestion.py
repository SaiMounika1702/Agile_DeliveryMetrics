"""
tp_user_ingestion.py
--------------------
User-centric ingestion of TradePending (Atlassian Cloud) Jira tickets.

Key differences from wk_user_ingestion.py (Jira Data Center):
  • Auth        : HTTP Basic (email + API token) instead of Bearer PAT
  • User IDs    : Atlassian Cloud uses accountId (not username) everywhere
  • JQL         : assignee was in ("accountId1", ...) — accountIds, not names
  • API version : /rest/api/3/ for user/search and worklogs; /rest/api/2/
                  still works for issue search and field listing on Cloud
  • Sprint data : sprint objects in Cloud are dicts with originBoardId

Tables written:
  TPUsers            — approved assignees with resolved accountIds
  TPTickets          — one row per Jira issue
  TPTicketSprints    — sprint + board membership per ticket
  TPTicketAssignments — full assignment chain (seq 1=Dev, 2=QA, …)
  TPTicketWorkLogs   — raw worklog entries

Usage:
  python jira/tp_user_ingestion.py                     # incremental
  python jira/tp_user_ingestion.py --full-reload        # wipe and re-ingest
  python jira/tp_user_ingestion.py --since 2025-01-01  # custom start date
"""

import configparser
import json
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import mysql.connector
import requests
from requests.auth import HTTPBasicAuth

CONFIG_PATH = Path(__file__).parent.parent / "config" / "config.ini"
MIN_DATE    = "2024-01-01"
RATE_SLEEP  = 0.1   # seconds between API calls (Cloud has stricter rate limits)

# ===========================================================================
# DDL
# ===========================================================================

_DDL_TABLES = [
    """
    CREATE TABLE IF NOT EXISTS TPUsers (
        TPUserId           INT          NOT NULL PRIMARY KEY AUTO_INCREMENT,
        ClientId           INT          NOT NULL,
        AccountId          VARCHAR(255) NOT NULL,
        DisplayName        VARCHAR(255),
        EmailAddress       VARCHAR(255),
        IsApprovedAssignee TINYINT(1)   NOT NULL DEFAULT 1,
        LastSyncedAt       DATETIME,
        UNIQUE KEY uq_tpu_account (ClientId, AccountId),
        INDEX idx_tpu_display (DisplayName)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS TPTickets (
        TPTicketId        INT            NOT NULL PRIMARY KEY AUTO_INCREMENT,
        ClientId          INT            NOT NULL,
        IssueKey          VARCHAR(50)    NOT NULL,
        IssueType         VARCHAR(50),
        IssueSummary      VARCHAR(2000),
        CurrentStatus     VARCHAR(50),
        CurrentAssignee   VARCHAR(255),
        Reporter          VARCHAR(255),
        StoryPoints       DECIMAL(5, 2)  DEFAULT 0.0,
        Priority          VARCHAR(50),
        Labels            VARCHAR(1000),
        EpicKey           VARCHAR(50),
        Resolution        VARCHAR(100),
        IssueCreatedAt    DATETIME,
        IssueUpdatedAt    DATETIME,
        IssueResolvedAt   DATETIME,
        LastIngestedAt    DATETIME,
        UNIQUE KEY uq_tpt_key  (IssueKey),
        INDEX idx_tpt_client   (ClientId),
        INDEX idx_tpt_status   (CurrentStatus),
        INDEX idx_tpt_assignee (CurrentAssignee),
        INDEX idx_tpt_updated  (IssueUpdatedAt)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS TPTicketSprints (
        TPTicketSprintId  INT          NOT NULL PRIMARY KEY AUTO_INCREMENT,
        TPTicketId        INT          NOT NULL,
        JiraSprintId      BIGINT,
        SprintName        VARCHAR(200),
        SprintState       VARCHAR(50),
        SprintStartDate   DATE,
        SprintEndDate     DATE,
        BoardId           BIGINT,
        BoardName         VARCHAR(200),
        UNIQUE KEY uq_tpts (TPTicketId, JiraSprintId),
        INDEX idx_tpts_ticket (TPTicketId),
        INDEX idx_tpts_sprint (JiraSprintId),
        INDEX idx_tpts_start  (SprintStartDate),
        INDEX idx_tpts_board  (BoardId),
        CONSTRAINT fk_tpts_ticket FOREIGN KEY (TPTicketId)
            REFERENCES TPTickets(TPTicketId) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS TPTicketAssignments (
        TPAssignmentId      INT          NOT NULL PRIMARY KEY AUTO_INCREMENT,
        TPTicketId          INT          NOT NULL,
        IssueKey            VARCHAR(50)  NOT NULL,
        Assignee            VARCHAR(255) NOT NULL,
        AssignedAt          DATETIME,
        UnassignedAt        DATETIME,
        SequenceNumber      INT          NOT NULL DEFAULT 1,
        IsApprovedAssignee  TINYINT(1)   NOT NULL DEFAULT 0,
        RoleLabel           VARCHAR(20),
        INDEX idx_tpa_ticket   (TPTicketId),
        INDEX idx_tpa_assignee (Assignee),
        INDEX idx_tpa_approved (IsApprovedAssignee),
        CONSTRAINT fk_tpa_ticket FOREIGN KEY (TPTicketId)
            REFERENCES TPTickets(TPTicketId) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS TPTicketWorkLogs (
        TPWorkLogId         INT          NOT NULL PRIMARY KEY AUTO_INCREMENT,
        TPTicketId          INT          NOT NULL,
        IssueKey            VARCHAR(50)  NOT NULL,
        Author              VARCHAR(255) NOT NULL,
        TimeSpentSeconds    INT          DEFAULT 0,
        WorkDate            DATETIME,
        Comment             TEXT,
        JiraWorkLogId       VARCHAR(50),
        IsApprovedAssignee  TINYINT(1)   NOT NULL DEFAULT 0,
        UNIQUE KEY uq_tpwl_jira (TPTicketId, JiraWorkLogId),
        INDEX idx_tpwl_ticket (TPTicketId),
        INDEX idx_tpwl_author (Author),
        INDEX idx_tpwl_date   (WorkDate),
        CONSTRAINT fk_tpwl_ticket FOREIGN KEY (TPTicketId)
            REFERENCES TPTickets(TPTicketId) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
]

_DDL_VIEWS = [
    """
    CREATE OR REPLACE VIEW vw_TPUserSprintMetrics AS
    SELECT
        tpa.Assignee,
        tpa.RoleLabel,
        tpts.BoardName,
        tpts.SprintName,
        tpts.SprintState,
        tpts.SprintStartDate,
        tpts.SprintEndDate,
        COUNT(DISTINCT tpt.TPTicketId)
            AS TicketsAssigned,
        SUM(CASE WHEN tpt.CurrentStatus IN ('Done','Closed','Resolved','Released') THEN 1 ELSE 0 END)
            AS TicketsCompleted,
        COALESCE(SUM(tpt.StoryPoints), 0)
            AS StoryPointsAssigned,
        COALESCE(SUM(CASE WHEN tpt.CurrentStatus IN ('Done','Closed','Resolved','Released')
                          THEN tpt.StoryPoints ELSE 0 END), 0)
            AS StoryPointsCompleted,
        ROUND(
            CASE WHEN COUNT(DISTINCT tpt.TPTicketId) > 0
                 THEN SUM(CASE WHEN tpt.CurrentStatus IN ('Done','Closed','Resolved','Released') THEN 1 ELSE 0 END)
                      / COUNT(DISTINCT tpt.TPTicketId) * 100
                 ELSE 0 END, 2
        ) AS TicketCompletionPct,
        ROUND(
            CASE WHEN COALESCE(SUM(tpt.StoryPoints), 0) > 0
                 THEN COALESCE(SUM(CASE WHEN tpt.CurrentStatus IN ('Done','Closed','Resolved','Released')
                                        THEN tpt.StoryPoints ELSE 0 END), 0)
                      / SUM(tpt.StoryPoints) * 100
                 ELSE 0 END, 2
        ) AS SPCompletionPct,
        CASE
            WHEN COUNT(DISTINCT tpt.TPTicketId) = 0 THEN 'N/A'
            WHEN SUM(CASE WHEN tpt.CurrentStatus IN ('Done','Closed','Resolved','Released') THEN 1 ELSE 0 END)
                 / COUNT(DISTINCT tpt.TPTicketId) >= 0.80 THEN 'Green'
            WHEN SUM(CASE WHEN tpt.CurrentStatus IN ('Done','Closed','Resolved','Released') THEN 1 ELSE 0 END)
                 / COUNT(DISTINCT tpt.TPTicketId) >= 0.50 THEN 'Amber'
            ELSE 'Red'
        END AS RAGStatus
    FROM TPTicketAssignments tpa
    JOIN TPTickets       tpt  ON tpa.TPTicketId = tpt.TPTicketId
    JOIN TPTicketSprints tpts ON tpt.TPTicketId = tpts.TPTicketId
    WHERE tpa.IsApprovedAssignee = 1
      AND tpts.SprintStartDate IS NOT NULL
    GROUP BY
        tpa.Assignee, tpa.RoleLabel,
        tpts.BoardName, tpts.SprintName, tpts.SprintState,
        tpts.SprintStartDate, tpts.SprintEndDate
    ORDER BY tpts.SprintStartDate, tpa.Assignee
    """,
    """
    CREATE OR REPLACE VIEW vw_TPUserWorklogSummary AS
    SELECT
        tpwl.Author,
        tpwl.IsApprovedAssignee,
        DATE_FORMAT(tpwl.WorkDate, '%Y-%m')         AS WorkMonth,
        ROUND(SUM(tpwl.TimeSpentSeconds) / 3600, 2) AS HoursLogged,
        COUNT(DISTINCT tpwl.TPTicketId)              AS DistinctTickets
    FROM TPTicketWorkLogs tpwl
    WHERE tpwl.WorkDate IS NOT NULL
    GROUP BY tpwl.Author, tpwl.IsApprovedAssignee, DATE_FORMAT(tpwl.WorkDate, '%Y-%m')
    ORDER BY WorkMonth, tpwl.Author
    """,
    """
    CREATE OR REPLACE VIEW vw_TPUserTicketSummary AS
    SELECT
        tpa.Assignee,
        tpa.SequenceNumber,
        tpa.RoleLabel,
        tpt.IssueType,
        tpt.CurrentStatus,
        tpt.Priority,
        COUNT(DISTINCT tpt.TPTicketId)    AS TicketCount,
        COALESCE(SUM(tpt.StoryPoints), 0) AS TotalStoryPoints
    FROM TPTicketAssignments tpa
    JOIN TPTickets tpt ON tpa.TPTicketId = tpt.TPTicketId
    WHERE tpa.IsApprovedAssignee = 1
    GROUP BY
        tpa.Assignee, tpa.SequenceNumber, tpa.RoleLabel,
        tpt.IssueType, tpt.CurrentStatus, tpt.Priority
    ORDER BY tpa.Assignee, tpa.SequenceNumber
    """,
]

_DDL_MIGRATIONS = [
    # Schema migrations — idempotent column additions
    ("TPTicketSprints", "BoardId",   "BIGINT"),
    ("TPTicketSprints", "BoardName", "VARCHAR(200)"),
]


# ===========================================================================
# Database helpers
# ===========================================================================

def get_db_conn(config):
    return mysql.connector.connect(
        host=config.get("db", "DB_SERVER"),
        database=config.get("db", "DB_DATABASE"),
        user=config.get("db", "DB_USERNAME", fallback=None),
        password=config.get("db", "DB_PASSWORD", fallback=None),
        port=config.getint("db", "DB_PORT", fallback=3306),
        connection_timeout=config.getint("db", "DB_CONNECTION_TIMEOUT", fallback=30),
    )


def lookup_client_id(conn, config, client_name):
    """Read client ID from the registry DB — never hardcoded."""
    db_name    = config.get("client_registry", "DB_NAME",    fallback="aaram_db")
    table_name = config.get("client_registry", "TABLE_NAME", fallback="client")
    name_col   = config.get("client_registry", "NAME_COL",   fallback="name")
    id_col     = config.get("client_registry", "ID_COL",     fallback="id")

    cursor = conn.cursor()
    cursor.execute(
        f"SELECT {id_col} FROM {db_name}.{table_name} WHERE {name_col} = %s LIMIT 1",
        (client_name,)
    )
    row = cursor.fetchone()
    cursor.close()
    if not row:
        raise ValueError(
            f"Client '{client_name}' not found in {db_name}.{table_name}. "
            "Check [client_registry] in config.ini."
        )
    return row[0]


def _add_column_if_missing(cursor, db_name, table, column, col_def):
    cursor.execute(
        """SELECT COUNT(*) FROM information_schema.COLUMNS
           WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s AND COLUMN_NAME = %s""",
        (db_name, table, column)
    )
    if cursor.fetchone()[0] == 0:
        cursor.execute(f"ALTER TABLE `{table}` ADD COLUMN `{column}` {col_def}")
        print(f"  ✅ Added column {table}.{column}")


def ensure_tables(conn):
    db_name = conn.database
    cursor  = conn.cursor()
    for ddl in _DDL_TABLES:
        cursor.execute(ddl)
    for table, column, col_def in _DDL_MIGRATIONS:
        _add_column_if_missing(cursor, db_name, table, column, col_def)
    for ddl in _DDL_VIEWS:
        cursor.execute(ddl)
    conn.commit()
    cursor.close()
    print("✅ TP tables and views are ready.")


def get_last_ingested_at(conn):
    cursor = conn.cursor()
    cursor.execute("SELECT MAX(LastIngestedAt) FROM TPTickets")
    row = cursor.fetchone()
    cursor.close()
    return row[0] if row and row[0] else None


# ===========================================================================
# Jira Cloud client (Basic auth)
# ===========================================================================

class TPJiraClient:
    """Atlassian Cloud Jira client using HTTP Basic auth (email + API token)."""

    def __init__(self, base_url, email, token, timeout=30):
        self.base_url    = base_url.rstrip("/")
        self.timeout     = timeout
        self._board_cache: dict = {}
        self.session     = requests.Session()
        self.session.auth = HTTPBasicAuth(email, token)
        self.session.headers.update({
            "Accept":       "application/json",
            "Content-Type": "application/json",
        })

    def _get(self, path, params=None):
        url  = f"{self.base_url}{path}"
        resp = self.session.get(url, params=params, timeout=self.timeout,
                                allow_redirects=False)
        if resp.is_redirect or resp.status_code in (301, 302, 303, 307, 308):
            loc = resp.headers.get("Location", "")
            raise ConnectionError(
                f"❌ Auth redirect to: {loc}\n"
                f"   Check JIRA_EMAIL and JIRA_API_TOKEN in config [tp]."
            )
        if not resp.ok:
            raise ConnectionError(f"❌ HTTP {resp.status_code} from {url}: {resp.text[:300]}")
        ct = resp.headers.get("Content-Type", "")
        if "application/json" not in ct:
            raise ConnectionError(f"❌ Expected JSON from {url}, got '{ct}'")
        return resp.json()

    # ── User resolution (Cloud: search returns accountId) ─────────────────

    def find_user(self, display_name):
        """
        Search Atlassian Cloud for a user by display name.
        Endpoint: GET /rest/api/3/user/search?query={name}
        Returns the best-matching user dict (with accountId), or None.
        """
        try:
            results = self._get(
                "/rest/api/3/user/search",
                params={"query": display_name, "maxResults": 10},
            )
            if not results:
                return None
            for u in results:
                if (u.get("displayName") or "").strip().lower() == display_name.strip().lower():
                    return u
            return results[0]
        except Exception as e:
            print(f"  ⚠️  User search failed for '{display_name}': {e}")
            return None

    def resolve_approved_users(self, display_names):
        """
        Resolve display names → Jira accountIds.
        Returns list of dicts: {originalName, accountId, displayName, emailAddress}
        """
        resolved = []
        for name in display_names:
            print(f"  🔍 Resolving: {name}")
            user = self.find_user(name)
            if user:
                account_id = user.get("accountId", name)
                resolved.append({
                    "originalName": name,
                    "accountId":    account_id,
                    "displayName":  user.get("displayName", name),
                    "emailAddress": user.get("emailAddress", ""),
                })
                print(f"     ✅ {name} → accountId: {account_id}  ({user.get('displayName','')})")
            else:
                resolved.append({
                    "originalName": name,
                    "accountId":    name,   # fallback; JQL may not find anything
                    "displayName":  name,
                    "emailAddress": "",
                })
                print(f"     ⚠️  Not found — using display name as accountId (JQL may miss): '{name}'")
            time.sleep(RATE_SLEEP)
        return resolved

    # ── Field discovery ───────────────────────────────────────────────────

    def detect_custom_field(self, target_name):
        """Return the customfield_XXXXX ID whose name matches target_name."""
        try:
            all_fields = self._get("/rest/api/2/field")
            exact = prefix = None
            for f in all_fields:
                name = (f.get("name") or "").strip()
                fid  = f.get("id", "")
                if not fid.startswith("customfield_"):
                    continue
                if name == target_name:
                    exact = fid
                    break
                if name.startswith(target_name) and prefix is None:
                    prefix = fid
            found = exact or prefix
            print(f"  {'✅' if found else '⚠️ '} Field '{target_name}' → {found or 'not found'}")
            return found
        except Exception as e:
            print(f"  ⚠️  Could not fetch fields: {e}")
            return None

    def detect_story_points_field(self):
        field = self.detect_custom_field("Story Points")
        if not field:
            print("  ⚠️  Defaulting story points to customfield_10016")
            field = "customfield_10016"
        return field

    # ── Board name lookup ─────────────────────────────────────────────────

    def get_board_name(self, board_id):
        if board_id is None:
            return None
        if board_id in self._board_cache:
            return self._board_cache[board_id]
        try:
            data = self._get(f"/rest/agile/1.0/board/{board_id}")
            name = data.get("name") or f"Board {board_id}"
            self._board_cache[board_id] = name
            return name
        except Exception as e:
            print(f"  ⚠️  Could not fetch board name for ID {board_id}: {e}")
            self._board_cache[board_id] = f"Board {board_id}"
            return self._board_cache[board_id]

    def get_sprint_board_id(self, sprint_id):
        """Fetch originBoardId for a sprint via the Agile API (cached)."""
        cache_key = f"sprint_{sprint_id}"
        if cache_key in self._board_cache:
            return self._board_cache[cache_key]
        try:
            data = self._get(f"/rest/agile/1.0/sprint/{sprint_id}")
            board_id = data.get("originBoardId")
            self._board_cache[cache_key] = board_id
            return board_id
        except Exception:
            self._board_cache[cache_key] = None
            return None

    # ── JQL search ────────────────────────────────────────────────────────

    def search_all_issues(self, jql, fields, page_size=100):
        """
        Paginate through all JQL results with changelog expansion.
        Uses /rest/api/3/search/jql with nextPageToken cursor pagination
        (/rest/api/3/search was removed — HTTP 410 on Cloud).
        """
        issues     = []
        next_token = None
        while True:
            params: dict = {
                "jql":        jql,
                "maxResults": page_size,
                "fields":     ",".join(fields),
                "expand":     "changelog",
            }
            if next_token:
                params["nextPageToken"] = next_token
            data       = self._get("/rest/api/3/search/jql", params=params)
            batch      = data.get("issues", [])
            issues.extend(batch)
            next_token = data.get("nextPageToken")
            print(f"    … fetched {len(issues)}", end="\r", flush=True)
            if not next_token or not batch:
                break
            time.sleep(RATE_SLEEP)
        print()
        return issues

    # ── Worklogs ──────────────────────────────────────────────────────────

    def get_worklogs(self, issue_key):
        """Fetch all worklogs for an issue (Cloud: /rest/api/3/issue/{key}/worklog)."""
        try:
            data    = self._get(f"/rest/api/3/issue/{issue_key}/worklog")
            total   = data.get("total", 0)
            wl_list = data.get("worklogs", data.get("values", []))
            start   = len(wl_list)
            while start < total:
                page  = self._get(
                    f"/rest/api/3/issue/{issue_key}/worklog",
                    params={"startAt": start, "maxResults": 100},
                )
                batch = page.get("worklogs", page.get("values", []))
                if not batch:
                    break
                wl_list.extend(batch)
                start += len(batch)
            return wl_list
        except Exception as e:
            print(f"    ⚠️  Worklogs for {issue_key}: {e}")
            return []


# ===========================================================================
# Parsing helpers
# ===========================================================================

def _parse_dt(value):
    if not value:
        return None
    try:
        s = re.sub(r"\.\d+", "", str(value).strip())
        return datetime.fromisoformat(s.replace("Z", "+00:00")).replace(tzinfo=None)
    except Exception:
        return None


def _parse_date_str(value):
    if not value:
        return None
    try:
        s = str(value).strip()
        if "T" in s:
            s = re.sub(r"\.\d+", "", s).replace("Z", "+00:00")
            return datetime.fromisoformat(s).date()
        return datetime.strptime(s[:10], "%Y-%m-%d").date()
    except Exception:
        return None


def extract_sprints(sprint_field_value, jira_client):
    """
    Normalise Cloud sprint field into a list of sprint dicts including board info.
    Cloud returns a list of sprint objects with originBoardId.
    """
    if not sprint_field_value:
        return []
    items = sprint_field_value if isinstance(sprint_field_value, list) else [sprint_field_value]
    result = []
    for item in items:
        if isinstance(item, dict):
            board_id = item.get("originBoardId") or item.get("rapidViewId")
            sprint_id = item.get("id")
            # Fallback: fetch board from Agile sprint API when field data lacks it
            if not board_id and sprint_id:
                board_id = jira_client.get_sprint_board_id(sprint_id)
            result.append({
                "id":        sprint_id,
                "name":      item.get("name"),
                "state":     item.get("state"),
                "startDate": _parse_date_str(item.get("startDate")),
                "endDate":   _parse_date_str(item.get("endDate")),
                "boardId":   board_id,
                "boardName": jira_client.get_board_name(board_id) if board_id else None,
            })
        elif isinstance(item, str):
            # Older Cloud format: string representation (rare)
            m_id = re.search(r"\bid=(\d+)", item)
            m_bv = re.search(r"\brapidViewId=(\d+)", item)
            if m_id:
                board_id = int(m_bv.group(1)) if m_bv else None
                result.append({
                    "id":        int(m_id.group(1)),
                    "name":      (re.search(r"\bname=([^,\]]+)", item) or [None, None])[1],
                    "state":     (re.search(r"\bstate=([^,\]]+)", item) or [None, None])[1],
                    "startDate": None,
                    "endDate":   None,
                    "boardId":   board_id,
                    "boardName": jira_client.get_board_name(board_id) if board_id else None,
                })
    return result


def parse_assignment_history(issue_data, approved_display_names):
    """
    Walk changelog to build the full assignment chain.
    Cloud stores display names in changelog toString/fromString.
    SequenceNumber 1 = developer, 2 = QA, 3+ = other.
    """
    approved = set(approved_display_names)
    histories = sorted(
        (issue_data.get("changelog") or {}).get("histories", []),
        key=lambda h: h.get("created", ""),
    )
    chain = []
    seq   = 1

    for history in histories:
        created_dt = _parse_dt(history.get("created", ""))
        for item in history.get("items", []):
            if item.get("field") != "assignee":
                continue
            from_name = (item.get("fromString") or "").strip()
            to_name   = (item.get("toString")   or "").strip()

            if from_name and chain and chain[-1]["UnassignedAt"] is None:
                chain[-1]["UnassignedAt"] = created_dt

            if to_name:
                chain.append({
                    "Assignee":           to_name,
                    "AssignedAt":         created_dt,
                    "UnassignedAt":       None,
                    "SequenceNumber":     seq,
                    "IsApprovedAssignee": 1 if to_name in approved else 0,
                    "RoleLabel":          "Dev" if seq == 1 else ("QA" if seq == 2 else "Other"),
                })
                seq += 1

    if not chain:
        fields   = (issue_data.get("fields") or {})
        assignee = fields.get("assignee")
        name     = (assignee.get("displayName") or "").strip() if assignee else ""
        if name:
            chain.append({
                "Assignee":           name,
                "AssignedAt":         _parse_dt(fields.get("created")),
                "UnassignedAt":       None,
                "SequenceNumber":     1,
                "IsApprovedAssignee": 1 if name in approved else 0,
                "RoleLabel":          "Dev",
            })
    return chain


def _extract_comment(raw) -> str | None:
    """Return plain text from a worklog comment (string or ADF dict)."""
    if not raw:
        return None
    if isinstance(raw, str):
        return raw[:1000] or None
    # Atlassian Document Format — recursively collect text nodes
    def _collect(node):
        if isinstance(node, dict):
            if node.get("type") == "text":
                yield node.get("text", "")
            for child in node.get("content", []):
                yield from _collect(child)
    return ("".join(_collect(raw))[:1000]) or None


def parse_worklogs(worklogs_data, approved_display_names):
    approved = set(approved_display_names)
    records  = []
    for wl in worklogs_data:
        author = (wl.get("author") or wl.get("updateAuthor") or {})
        name   = (author.get("displayName") or author.get("name") or "Unknown").strip()
        records.append({
            "Author":             name,
            "TimeSpentSeconds":   wl.get("timeSpentSeconds") or 0,
            "WorkDate":           _parse_dt(wl.get("started") or wl.get("created")),
            "Comment":            _extract_comment(wl.get("comment")),
            "JiraWorkLogId":      str(wl.get("id") or ""),
            "IsApprovedAssignee": 1 if name in approved else 0,
        })
    return records


# ===========================================================================
# DB write helpers
# ===========================================================================

def upsert_users(conn, client_id, resolved_users):
    """Sync approved TP user records into TPUsers."""
    cursor = conn.cursor()
    now    = datetime.now(timezone.utc).replace(tzinfo=None)
    for u in resolved_users:
        cursor.execute(
            "SELECT TPUserId FROM TPUsers WHERE ClientId=%s AND AccountId=%s LIMIT 1",
            (client_id, u["accountId"])
        )
        if cursor.fetchone():
            cursor.execute(
                """UPDATE TPUsers SET DisplayName=%s, EmailAddress=%s,
                   IsApprovedAssignee=1, LastSyncedAt=%s
                   WHERE ClientId=%s AND AccountId=%s""",
                (u["displayName"], u["emailAddress"], now, client_id, u["accountId"])
            )
        else:
            cursor.execute(
                """INSERT INTO TPUsers
                   (ClientId, AccountId, DisplayName, EmailAddress, IsApprovedAssignee, LastSyncedAt)
                   VALUES (%s,%s,%s,%s,1,%s)""",
                (client_id, u["accountId"], u["displayName"], u["emailAddress"], now)
            )
    conn.commit()
    cursor.close()
    print(f"✅ TPUsers synced ({len(resolved_users)} records)")


def upsert_ticket(cursor, client_id, issue_key, fields_dict):
    cursor.execute(
        "SELECT TPTicketId FROM TPTickets WHERE IssueKey = %s LIMIT 1",
        (issue_key,)
    )
    existing = cursor.fetchone()
    now      = datetime.now(timezone.utc).replace(tzinfo=None)

    common = (
        client_id,
        fields_dict.get("IssueType"),
        fields_dict.get("IssueSummary"),
        fields_dict.get("CurrentStatus"),
        fields_dict.get("CurrentAssignee"),
        fields_dict.get("Reporter"),
        fields_dict.get("StoryPoints") or 0.0,
        fields_dict.get("Priority"),
        fields_dict.get("Labels"),
        fields_dict.get("EpicKey"),
        fields_dict.get("Resolution"),
        fields_dict.get("IssueCreatedAt"),
        fields_dict.get("IssueUpdatedAt"),
        fields_dict.get("IssueResolvedAt"),
        now,
    )

    if existing:
        cursor.execute(
            """UPDATE TPTickets SET
               ClientId=%s, IssueType=%s, IssueSummary=%s, CurrentStatus=%s,
               CurrentAssignee=%s, Reporter=%s, StoryPoints=%s, Priority=%s,
               Labels=%s, EpicKey=%s, Resolution=%s,
               IssueCreatedAt=%s, IssueUpdatedAt=%s, IssueResolvedAt=%s,
               LastIngestedAt=%s
               WHERE IssueKey=%s""",
            common + (issue_key,),
        )
        return existing[0]

    cursor.execute(
        """INSERT INTO TPTickets
           (ClientId, IssueKey, IssueType, IssueSummary, CurrentStatus,
            CurrentAssignee, Reporter, StoryPoints, Priority, Labels,
            EpicKey, Resolution, IssueCreatedAt, IssueUpdatedAt, IssueResolvedAt,
            LastIngestedAt)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        common[:1] + (issue_key,) + common[1:],
    )
    return cursor.lastrowid


def upsert_sprints(cursor, tp_ticket_id, sprints):
    for sp in sprints:
        sprint_id = sp.get("id")
        if not sprint_id:
            continue
        cursor.execute(
            "SELECT TPTicketSprintId FROM TPTicketSprints "
            "WHERE TPTicketId=%s AND JiraSprintId=%s LIMIT 1",
            (tp_ticket_id, sprint_id)
        )
        if cursor.fetchone():
            cursor.execute(
                """UPDATE TPTicketSprints
                   SET SprintName=%s, SprintState=%s, SprintStartDate=%s,
                       SprintEndDate=%s, BoardId=%s, BoardName=%s
                   WHERE TPTicketId=%s AND JiraSprintId=%s""",
                (sp.get("name"), sp.get("state"),
                 sp.get("startDate"), sp.get("endDate"),
                 sp.get("boardId"), sp.get("boardName"),
                 tp_ticket_id, sprint_id)
            )
        else:
            cursor.execute(
                """INSERT INTO TPTicketSprints
                   (TPTicketId, JiraSprintId, SprintName, SprintState,
                    SprintStartDate, SprintEndDate, BoardId, BoardName)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
                (tp_ticket_id, sprint_id,
                 sp.get("name"), sp.get("state"),
                 sp.get("startDate"), sp.get("endDate"),
                 sp.get("boardId"), sp.get("boardName"))
            )


def replace_assignments(cursor, tp_ticket_id, issue_key, assignments):
    cursor.execute("DELETE FROM TPTicketAssignments WHERE TPTicketId=%s", (tp_ticket_id,))
    for rec in assignments:
        cursor.execute(
            """INSERT INTO TPTicketAssignments
               (TPTicketId, IssueKey, Assignee, AssignedAt, UnassignedAt,
                SequenceNumber, IsApprovedAssignee, RoleLabel)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
            (tp_ticket_id, issue_key,
             rec["Assignee"], rec["AssignedAt"], rec["UnassignedAt"],
             rec["SequenceNumber"], rec["IsApprovedAssignee"], rec["RoleLabel"])
        )


def replace_worklogs(cursor, tp_ticket_id, issue_key, worklogs):
    cursor.execute("DELETE FROM TPTicketWorkLogs WHERE TPTicketId=%s", (tp_ticket_id,))
    for rec in worklogs:
        cursor.execute(
            """INSERT INTO TPTicketWorkLogs
               (TPTicketId, IssueKey, Author, TimeSpentSeconds, WorkDate,
                Comment, JiraWorkLogId, IsApprovedAssignee)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
            (tp_ticket_id, issue_key,
             rec["Author"], rec["TimeSpentSeconds"], rec["WorkDate"],
             rec["Comment"], rec["JiraWorkLogId"], rec["IsApprovedAssignee"])
        )


# ===========================================================================
# JiraIssues sync — forward-sync TP data into the dashboard tables
# ===========================================================================

def sync_jira_tables(conn, client_id):
    """
    Forward-sync TPTickets/TPTicketSprints into JiraBoards/JiraSprints/JiraIssues.
    Includes Sub-task type issues so they count as tickets in the dashboard.
    Mirrors sync_jira_tables in wk_user_ingestion.py.
    """
    cursor = conn.cursor(dictionary=True)
    boards_inserted = sprints_updated = sprints_inserted = 0
    issues_updated = issues_inserted = past_sprints_closed = 0

    try:
        # 0. Ensure JiraBoards rows exist for every board seen in TPTicketSprints
        cursor.execute("""
            SELECT DISTINCT tpts.BoardId, tpts.BoardName
            FROM TPTicketSprints tpts
            JOIN TPTickets tpt ON tpts.TPTicketId = tpt.TPTicketId
            WHERE tpt.ClientId = %s AND tpts.BoardName IS NOT NULL
        """, (client_id,))
        for row in cursor.fetchall():
            cursor.execute(
                "SELECT JiraBoardId FROM JiraBoards WHERE ClientId=%s AND BoardName=%s LIMIT 1",
                (client_id, row["BoardName"])
            )
            if not cursor.fetchone():
                cursor.execute(
                    """INSERT INTO JiraBoards (ClientId, ProjectName, BoardId, BoardName)
                       VALUES (%s, %s, %s, %s)""",
                    (client_id, "TP", row["BoardId"], row["BoardName"])
                )
                boards_inserted += 1
        conn.commit()

        # 1. Sync JiraSprints
        cursor.execute("""
            SELECT
                CAST(tpts.JiraSprintId AS CHAR)     AS sprint_id_str,
                MAX(tpts.SprintName)                AS sprint_name,
                CASE
                    WHEN MAX(tpts.SprintEndDate) IS NOT NULL
                         AND MAX(tpts.SprintEndDate) < CURDATE()         THEN 'closed'
                    WHEN MIN(tpts.SprintStartDate) IS NOT NULL
                         AND MIN(tpts.SprintStartDate) > CURDATE()       THEN 'future'
                    WHEN SUM(UPPER(tpts.SprintState) = 'ACTIVE') > 0    THEN 'active'
                    WHEN SUM(UPPER(tpts.SprintState) = 'CLOSED') > 0    THEN 'closed'
                    ELSE 'future'
                END                                 AS sprint_state,
                MAX(tpts.SprintStartDate)           AS sprint_start,
                MAX(tpts.SprintEndDate)             AS sprint_end,
                jb.JiraBoardId                       AS jira_board_id
            FROM TPTicketSprints tpts
            JOIN TPTickets tpt ON tpts.TPTicketId = tpt.TPTicketId
            JOIN JiraBoards jb
              ON jb.ClientId = tpt.ClientId AND jb.BoardName = tpts.BoardName
            WHERE tpt.ClientId = %s
              AND tpts.JiraSprintId IS NOT NULL
              AND tpts.BoardName    IS NOT NULL
            GROUP BY CAST(tpts.JiraSprintId AS CHAR), jb.JiraBoardId
        """, (client_id,))
        sprint_rows = cursor.fetchall()

        for sp in sprint_rows:
            start_str = (sp["sprint_start"].strftime("%Y-%m-%dT00:00:00.000Z")
                         if sp["sprint_start"] else None)
            end_str   = (sp["sprint_end"].strftime("%Y-%m-%dT00:00:00.000Z")
                         if sp["sprint_end"]   else None)
            cursor.execute(
                "SELECT JiraSprintId FROM JiraSprints WHERE SprintId=%s AND JiraBoardId=%s LIMIT 1",
                (sp["sprint_id_str"], sp["jira_board_id"])
            )
            existing = cursor.fetchone()
            if existing:
                cursor.execute("""
                    UPDATE JiraSprints
                       SET SprintName=%s, SprintState=%s, SprintStart=%s, SprintEnd=%s
                     WHERE SprintId=%s AND JiraBoardId=%s
                """, (sp["sprint_name"], sp["sprint_state"], start_str, end_str,
                      sp["sprint_id_str"], sp["jira_board_id"]))
                sprints_updated += 1
            else:
                cursor.execute("""
                    INSERT INTO JiraSprints
                        (JiraBoardId, SprintId, SprintName, SprintState, SprintStart, SprintEnd)
                    VALUES (%s, %s, %s, %s, %s, %s)
                """, (sp["jira_board_id"], sp["sprint_id_str"], sp["sprint_name"],
                      sp["sprint_state"], start_str, end_str))
                sprints_inserted += 1
        conn.commit()

        # 2. Update existing JiraIssues rows
        cursor.execute("""
            UPDATE JiraIssues ji
              JOIN JiraSprints js   ON ji.JiraSprintId = js.JiraSprintId
              JOIN JiraBoards  jb   ON js.JiraBoardId  = jb.JiraBoardId
              JOIN TPTicketSprints tpts
                ON CAST(tpts.JiraSprintId AS CHAR) = js.SprintId
               AND tpts.BoardName = jb.BoardName
              JOIN TPTickets tpt
                ON tpts.TPTicketId = tpt.TPTicketId
               AND tpt.IssueKey    = ji.IssueKey
               SET ji.IssueStatus      = tpt.CurrentStatus,
                   ji.IssueStoryPoints = tpt.StoryPoints,
                   ji.IssueAssignee    = tpt.CurrentAssignee
             WHERE jb.ClientId = %s
        """, (client_id,))
        issues_updated = cursor.rowcount
        conn.commit()

        # 3. Insert missing (IssueKey × JiraSprintId) rows — includes Sub-tasks
        cursor.execute("""
            SELECT DISTINCT
                tpt.IssueKey,
                tpt.IssueType,
                tpt.IssueSummary,
                tpt.CurrentStatus,
                tpt.StoryPoints,
                tpt.Priority,
                tpt.CurrentAssignee,
                js.JiraSprintId AS jira_sprint_pk
            FROM TPTickets tpt
            JOIN TPTicketSprints tpts ON tpt.TPTicketId = tpts.TPTicketId
            JOIN JiraBoards jb
              ON jb.ClientId = tpt.ClientId AND jb.BoardName = tpts.BoardName
            JOIN JiraSprints js
              ON js.SprintId    = CAST(tpts.JiraSprintId AS CHAR)
             AND js.JiraBoardId = jb.JiraBoardId
            LEFT JOIN JiraIssues ji
              ON ji.IssueKey     = tpt.IssueKey
             AND ji.JiraSprintId = js.JiraSprintId
            WHERE tpt.ClientId      = %s
              AND tpts.JiraSprintId IS NOT NULL
              AND tpts.BoardName    IS NOT NULL
              AND ji.JiraIssueId    IS NULL
        """, (client_id,))
        missing = cursor.fetchall()

        for row in missing:
            cursor.execute("""
                INSERT INTO JiraIssues
                    (JiraSprintId, IssueKey, IssueType, IssueSummary, IssueStatus,
                     IssueStoryPoints, IssuePriority, IssueAssignee)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            """, (row["jira_sprint_pk"], row["IssueKey"],
                  row["IssueType"],      row["IssueSummary"],  row["CurrentStatus"],
                  row["StoryPoints"],    row["Priority"],       row["CurrentAssignee"]))
            issues_inserted += 1
        conn.commit()

        # 4. Close sprints whose end date has passed
        cursor.execute("""
            UPDATE JiraSprints js
              JOIN JiraBoards jb ON js.JiraBoardId = jb.JiraBoardId
               SET js.SprintState = 'closed'
             WHERE jb.ClientId = %s
               AND js.SprintEnd IS NOT NULL AND js.SprintEnd != 'N/A'
               AND LEFT(js.SprintEnd, 10) < CURDATE()
               AND js.SprintState != 'closed'
        """, (client_id,))
        past_sprints_closed = cursor.rowcount
        conn.commit()

        # 5. Sync worklogs into normalized JiraIssueWorkLog
        # Dashboard's effort_logging_rate Process metric reads this table;
        # TPTicketWorkLogs alone is never consulted by the dashboard.
        cursor.execute("""
            SELECT ji.JiraIssueId, ji.IssueKey, ji.JiraSprintId, js.SprintStart
            FROM JiraIssues ji
            JOIN JiraSprints js ON ji.JiraSprintId = js.JiraSprintId
            JOIN JiraBoards  jb ON js.JiraBoardId  = jb.JiraBoardId
            WHERE jb.ClientId = %s
        """, (client_id,))
        issue_map: dict = {}
        for r in cursor.fetchall():
            start = r["SprintStart"] or ""
            if start == "N/A":
                start = ""
            prev = issue_map.get(r["IssueKey"])
            if prev is None or start > prev[2]:
                issue_map[r["IssueKey"]] = (r["JiraIssueId"], r["JiraSprintId"], start)

        cursor.execute("""
            SELECT tpwl.IssueKey, tpwl.Author, tpwl.TimeSpentSeconds,
                   tpwl.WorkDate, tpwl.Comment, tpwl.JiraWorkLogId
            FROM TPTicketWorkLogs tpwl
            JOIN TPTickets tpt ON tpwl.TPTicketId = tpt.TPTicketId
            WHERE tpt.ClientId = %s
        """, (client_id,))
        worklogs_synced = 0
        touched_issue_ids: set = set()
        for wl in cursor.fetchall():
            target = issue_map.get(wl["IssueKey"])
            if not target:
                continue
            jira_issue_id, jira_sprint_id, _ = target
            if jira_issue_id not in touched_issue_ids:
                cursor.execute("DELETE FROM JiraIssueWorkLog WHERE JiraIssueId=%s", (jira_issue_id,))
                touched_issue_ids.add(jira_issue_id)
            cursor.execute("""
                INSERT INTO JiraIssueWorkLog
                    (JiraIssueId, IssueKey, JiraSprintId, ClientId, Author,
                     TimeSpentSeconds, WorkDate, Comment, JiraWorkLogId)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
            """, (jira_issue_id, wl["IssueKey"], jira_sprint_id, client_id,
                  wl["Author"], wl["TimeSpentSeconds"], wl["WorkDate"],
                  wl["Comment"], wl["JiraWorkLogId"]))
            worklogs_synced += 1
        conn.commit()

    except Exception as e:
        conn.rollback()
        print(f"⚠️  sync_jira_tables error: {e}")
        raise
    finally:
        cursor.close()

    print(f"\n{'='*70}")
    print(f"✅ JiraBoards/JiraSprints/JiraIssues sync complete")
    print(f"   Boards inserted    : {boards_inserted}")
    print(f"   Sprints updated    : {sprints_updated}")
    print(f"   Sprints inserted   : {sprints_inserted}")
    print(f"   Issues updated     : {issues_updated}")
    print(f"   Issues inserted    : {issues_inserted}")
    print(f"   Past sprints closed: {past_sprints_closed}")
    print(f"   Worklogs synced    : {worklogs_synced}")
    print(f"{'='*70}")


def extract_issue_fields(issue, sp_field, sprint_field, jira_client):
    f          = issue.get("fields") or {}
    assignee   = f.get("assignee")
    reporter   = f.get("reporter")
    labels     = f.get("labels") or []
    sp_value   = f.get(sp_field)
    # Cloud epic link: customfield_10014 or parent
    epic_key   = f.get("customfield_10014") or f.get("customfield_10008")
    if isinstance(epic_key, dict):
        epic_key = epic_key.get("key")

    return {
        "IssueType":       (f.get("issuetype") or {}).get("name"),
        "IssueSummary":    (f.get("summary") or "")[:2000],
        "CurrentStatus":   (f.get("status") or {}).get("name"),
        "CurrentAssignee": (assignee.get("displayName") or "").strip() if assignee else "Unassigned",
        "Reporter":        (reporter.get("displayName") or "").strip() if reporter else None,
        "StoryPoints":     float(sp_value) if isinstance(sp_value, (int, float)) else None,
        "Priority":        (f.get("priority") or {}).get("name"),
        "Labels":          ", ".join(labels)[:1000] if labels else None,
        "EpicKey":         str(epic_key)[:50] if epic_key else None,
        "Resolution":      (f.get("resolution") or {}).get("name"),
        "IssueCreatedAt":  _parse_dt(f.get("created")),
        "IssueUpdatedAt":  _parse_dt(f.get("updated")),
        "IssueResolvedAt": _parse_dt(f.get("resolutiondate")),
        "_sprints":        extract_sprints(f.get(sprint_field), jira_client),
    }


# ===========================================================================
# Main ingestion
# ===========================================================================

def build_jql(account_ids, since_date):
    """
    Cloud JQL uses accountId (not display name or username).
    Quote each accountId to handle special characters.
    """
    quoted = ", ".join(f'"{aid}"' for aid in sorted(account_ids))
    return (
        f'assignee was in ({quoted}) '
        f'AND updated >= "{since_date}" '
        f'ORDER BY updated DESC'
    )


def ingest(conn, client_id, instance: dict, since_date, full_reload=False):
    """Ingest data from a single TP Jira instance."""
    inst_name              = instance["name"]
    approved_display_names = instance["approved"]
    jira                   = TPJiraClient(instance["url"], instance["email"], instance["token"])

    # ── Step 1: resolve display names → accountIds ─────────────────────────
    print(f"📡 {inst_name}: resolving {len(approved_display_names)} approved user(s) …")
    resolved_users = jira.resolve_approved_users(approved_display_names)
    upsert_users(conn, client_id, resolved_users)

    account_ids       = {u["accountId"]   for u in resolved_users}
    display_names_set = {u["displayName"] for u in resolved_users} | set(approved_display_names)

    # ── Step 2: detect custom fields ──────────────────────────────────────
    print("\n🔍 Detecting Jira custom fields …")
    sp_field     = jira.detect_story_points_field()
    sprint_field = jira.detect_custom_field("Sprint") or "customfield_10020"

    # ── Step 3: optional full reload ──────────────────────────────────────
    if full_reload:
        print(f"🗑️  Full reload: clearing TPTickets for ClientId={client_id} …")
        cursor = conn.cursor()
        cursor.execute("DELETE FROM TPTickets WHERE ClientId = %s", (client_id,))
        conn.commit()
        cursor.close()

    # ── Step 4: JQL search by accountId ───────────────────────────────────
    jql = build_jql(account_ids, since_date)
    print(f"\n📋 JQL: {jql}")

    fields_to_fetch = [
        "summary", "issuetype", "assignee", "reporter", "status", "priority",
        "resolution", "resolutiondate", "created", "updated", "labels",
        "timetracking", "customfield_10014", "customfield_10008",
        sp_field, sprint_field,
    ]

    print("\n🔄 Fetching issues from Jira Cloud …")
    issues = jira.search_all_issues(jql, fields_to_fetch)
    print(f"✅ {len(issues)} issues retrieved\n")

    # ── Step 5: process each issue ────────────────────────────────────────
    tickets_upserted  = 0
    sprints_upserted  = 0
    assignments_saved = 0
    worklogs_saved    = 0
    boards_seen: set  = set()
    errors            = 0

    cursor = conn.cursor()

    for idx, issue in enumerate(issues, 1):
        key = issue.get("key", "")
        try:
            extracted = extract_issue_fields(issue, sp_field, sprint_field, jira)
            sprints   = extracted.pop("_sprints", [])

            for sp in sprints:
                if sp.get("boardId"):
                    boards_seen.add(sp["boardId"])

            tp_ticket_id = upsert_ticket(cursor, client_id, key, extracted)
            tickets_upserted += 1

            upsert_sprints(cursor, tp_ticket_id, sprints)
            sprints_upserted += len(sprints)

            assignments = parse_assignment_history(issue, display_names_set)
            replace_assignments(cursor, tp_ticket_id, key, assignments)
            assignments_saved += len(assignments)

            wl_raw   = jira.get_worklogs(key)
            worklogs = parse_worklogs(wl_raw, display_names_set)
            replace_worklogs(cursor, tp_ticket_id, key, worklogs)
            worklogs_saved += len(worklogs)

            if idx % 50 == 0:
                conn.commit()
                print(f"  … {idx}/{len(issues)}  "
                      f"tickets={tickets_upserted}  worklogs={worklogs_saved}  "
                      f"boards={len(boards_seen)}")

            time.sleep(RATE_SLEEP)

        except Exception as e:
            print(f"  ⚠️  {key}: {e}")
            errors += 1

    conn.commit()
    cursor.close()

    print("\n" + "=" * 70)
    print("✅ TP Ingestion complete")
    print(f"   Issues processed : {len(issues)}")
    print(f"   Tickets upserted : {tickets_upserted}")
    print(f"   Sprint rows      : {sprints_upserted}")
    print(f"   Boards seen      : {len(boards_seen)}  {sorted(boards_seen)}")
    print(f"   Assignment rows  : {assignments_saved}")
    print(f"   Worklog rows     : {worklogs_saved}")
    print(f"   Errors           : {errors}")
    print("=" * 70)


# ===========================================================================
# Entry point
# ===========================================================================

if __name__ == "__main__":
    config = configparser.ConfigParser()
    config.read(CONFIG_PATH)

    full_reload = "--full-reload" in sys.argv
    since_date  = MIN_DATE
    i = 1
    while i < len(sys.argv):
        if sys.argv[i] == "--since" and i + 1 < len(sys.argv):
            since_date = sys.argv[i + 1]
            i += 2
        else:
            i += 1

    if not full_reload:
        try:
            conn_tmp = get_db_conn(config)
            last     = get_last_ingested_at(conn_tmp)
            conn_tmp.close()
            if last:
                candidate  = (datetime.fromisoformat(str(last)) - timedelta(days=30)).strftime("%Y-%m-%d")
                since_date = max(since_date, candidate)
                print(f"ℹ️  Incremental mode: fetching updates since {since_date}")
            else:
                print(f"ℹ️  No prior ingest found. Using MIN_DATE: {since_date}")
        except Exception:
            pass

    # Parse all TP Jira instances from config (numbered keys _1, _2 …)
    instances = []
    idx = 1
    while config.has_option("tp", f"JIRA_URL_{idx}"):
        instances.append({
            "index":    idx,
            "name":     config.get("tp", f"JIRA_NAME_{idx}",         fallback=f"Jira Instance {idx}"),
            "url":      config.get("tp", f"JIRA_URL_{idx}"),
            "email":    config.get("tp", f"JIRA_EMAIL_{idx}",        fallback=""),
            "token":    config.get("tp", f"JIRA_API_TOKEN_{idx}",    fallback=""),
            "approved": json.loads(config.get("tp", f"APPROVED_ASSIGNEES_{idx}", fallback="[]")),
        })
        idx += 1
    # Fallback: legacy plain keys
    if not instances and config.has_option("tp", "JIRA_URL"):
        instances.append({
            "index":    1,
            "name":     "Jira Instance 1",
            "url":      config.get("tp", "JIRA_URL"),
            "email":    config.get("tp", "JIRA_EMAIL",        fallback=""),
            "token":    config.get("tp", "JIRA_API_TOKEN",    fallback=""),
            "approved": json.loads(config.get("tp", "APPROVED_ASSIGNEES", fallback="[]")),
        })

    if not instances:
        print("❌ No Jira instances found in config [tp]. Nothing to ingest.")
        sys.exit(1)

    print(f"🔗 TP Jira instances  : {len(instances)}")
    for inst in instances:
        print(f"   {inst['name']} → {inst['url']}  "
              f"({len(inst['approved'])} approved assignees)")

    try:
        conn = get_db_conn(config)
    except Exception as e:
        print(f"❌ DB connection failed: {e}")
        sys.exit(1)

    ensure_tables(conn)

    try:
        client_id = None
        for registry_name in ("TradePending", "Tradepending", "TP"):
            try:
                client_id = lookup_client_id(conn, config, registry_name)
                print(f"✅ TP client ID from registry ('{registry_name}'): {client_id}")
                break
            except ValueError:
                continue
        if client_id is None:
            raise ValueError("TP client not found in registry under TradePending / TP.")
    except ValueError as e:
        print(f"❌ {e}")
        conn.close()
        sys.exit(1)

    for i, inst in enumerate(instances):
        print(f"\n{'='*70}")
        print(f"🔄 Instance {inst['index']}: {inst['name']}  ({inst['url']})")
        if not inst["approved"]:
            print("  ⚠️  No approved assignees — skipping.")
            continue
        try:
            ingest(conn, client_id, inst, since_date,
                   full_reload=(full_reload and i == 0))
        except KeyboardInterrupt:
            print("\n⚠️  Interrupted by user")
            break
        except Exception as e:
            print(f"❌ Ingestion error for {inst['name']}: {e}")
            conn.rollback()

    # Forward-sync fresh TP data into JiraSprints/JiraIssues so the dashboard
    # reads the latest data including Sub-tasks.
    try:
        sync_jira_tables(conn, client_id)
    except Exception as e:
        print(f"⚠️  JiraBoards/JiraSprints/JiraIssues sync skipped due to error: {e}")

    conn.close()
