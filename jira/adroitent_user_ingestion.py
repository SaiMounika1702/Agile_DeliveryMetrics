"""
adroitent_user_ingestion.py
----------------------------
Ingestion of Adroitent's own internal Jira (Atlassian Cloud) tickets.

Modeled on tp_user_ingestion.py (Atlassian Cloud + HTTP Basic auth +
accountId-based), with one key difference:

  • Adroitent's [adroitent] config sections have empty
    APPROVED_ASSIGNEES_N lists — these are Adroitent's own internal
    projects (board "SCRUM"), not client engagements with a fixed
    assignee roster. So instead of filtering by an approved-assignee
    allowlist, this script:
      - Builds JQL from `project = "{project_key}"` (all issues).
      - Treats every assignee/worklog author encountered as
        "approved" (IsApprovedAssignee = 1), so the per-user views
        are populated for the whole team.
      - Populates ADUsers dynamically from the `assignee` field of
        ingested issues (accountId, displayName, emailAddress) rather
        than resolving a static name list up front.

  If APPROVED_ASSIGNEES_N is non-empty for an instance, the script
  falls back to the TP-style roster-based flow (assignee was in (...)).

Tables written:
  ADUsers             — assignees seen, with resolved accountIds
  ADTickets           — one row per Jira issue
  ADTicketSprints     — sprint + board membership per ticket
  ADTicketAssignments — full assignment chain (seq 1=Dev, 2=QA, …)
  ADTicketWorkLogs    — raw worklog entries

Usage:
  python jira/adroitent_user_ingestion.py                     # incremental
  python jira/adroitent_user_ingestion.py --full-reload        # wipe and re-ingest
  python jira/adroitent_user_ingestion.py --since 2025-01-01  # custom start date
"""

import configparser
import json
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

import mysql.connector
import requests
from requests.auth import HTTPBasicAuth

CONFIG_PATH = Path(__file__).parent.parent / "config" / "config.ini"
MIN_DATE    = "2024-01-01"
RATE_SLEEP  = 0.1   # seconds between API calls (Cloud has stricter rate limits)
DEFAULT_PROJECT_KEY = "SCRUM"

# ===========================================================================
# DDL
# ===========================================================================

_DDL_TABLES = [
    """
    CREATE TABLE IF NOT EXISTS ADUsers (
        ADUserId           INT          NOT NULL PRIMARY KEY AUTO_INCREMENT,
        ClientId           INT          NOT NULL,
        AccountId          VARCHAR(255) NOT NULL,
        DisplayName        VARCHAR(255),
        EmailAddress       VARCHAR(255),
        IsApprovedAssignee TINYINT(1)   NOT NULL DEFAULT 1,
        LastSyncedAt       DATETIME,
        UNIQUE KEY uq_adu_account (ClientId, AccountId),
        INDEX idx_adu_display (DisplayName)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS ADTickets (
        ADTicketId        INT            NOT NULL PRIMARY KEY AUTO_INCREMENT,
        ClientId          INT            NOT NULL,
        JiraHost          VARCHAR(255)   NOT NULL DEFAULT '',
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
        UNIQUE KEY uq_adt_key  (JiraHost, IssueKey),
        INDEX idx_adt_client   (ClientId),
        INDEX idx_adt_status   (CurrentStatus),
        INDEX idx_adt_assignee (CurrentAssignee),
        INDEX idx_adt_updated  (IssueUpdatedAt)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS ADTicketSprints (
        ADTicketSprintId  INT          NOT NULL PRIMARY KEY AUTO_INCREMENT,
        ADTicketId        INT          NOT NULL,
        JiraSprintId      BIGINT,
        SprintName        VARCHAR(200),
        SprintState       VARCHAR(50),
        SprintStartDate   DATE,
        SprintEndDate     DATE,
        BoardId           BIGINT,
        BoardName         VARCHAR(200),
        UNIQUE KEY uq_adts (ADTicketId, JiraSprintId),
        INDEX idx_adts_ticket (ADTicketId),
        INDEX idx_adts_sprint (JiraSprintId),
        INDEX idx_adts_start  (SprintStartDate),
        INDEX idx_adts_board  (BoardId),
        CONSTRAINT fk_adts_ticket FOREIGN KEY (ADTicketId)
            REFERENCES ADTickets(ADTicketId) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS ADTicketAssignments (
        ADAssignmentId      INT          NOT NULL PRIMARY KEY AUTO_INCREMENT,
        ADTicketId          INT          NOT NULL,
        IssueKey            VARCHAR(50)  NOT NULL,
        Assignee            VARCHAR(255) NOT NULL,
        AssignedAt          DATETIME,
        UnassignedAt        DATETIME,
        SequenceNumber      INT          NOT NULL DEFAULT 1,
        IsApprovedAssignee  TINYINT(1)   NOT NULL DEFAULT 0,
        RoleLabel           VARCHAR(20),
        INDEX idx_ada_ticket   (ADTicketId),
        INDEX idx_ada_assignee (Assignee),
        INDEX idx_ada_approved (IsApprovedAssignee),
        CONSTRAINT fk_ada_ticket FOREIGN KEY (ADTicketId)
            REFERENCES ADTickets(ADTicketId) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS ADTicketWorkLogs (
        ADWorkLogId         INT          NOT NULL PRIMARY KEY AUTO_INCREMENT,
        ADTicketId          INT          NOT NULL,
        IssueKey            VARCHAR(50)  NOT NULL,
        Author              VARCHAR(255) NOT NULL,
        TimeSpentSeconds    INT          DEFAULT 0,
        WorkDate            DATETIME,
        Comment             TEXT,
        JiraWorkLogId       VARCHAR(50),
        IsApprovedAssignee  TINYINT(1)   NOT NULL DEFAULT 0,
        UNIQUE KEY uq_adwl_jira (ADTicketId, JiraWorkLogId),
        INDEX idx_adwl_ticket (ADTicketId),
        INDEX idx_adwl_author (Author),
        INDEX idx_adwl_date   (WorkDate),
        CONSTRAINT fk_adwl_ticket FOREIGN KEY (ADTicketId)
            REFERENCES ADTickets(ADTicketId) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
]

_DDL_VIEWS = [
    """
    CREATE OR REPLACE VIEW vw_ADUserSprintMetrics AS
    SELECT
        ada.Assignee,
        ada.RoleLabel,
        adts.BoardName,
        adts.SprintName,
        adts.SprintState,
        adts.SprintStartDate,
        adts.SprintEndDate,
        COUNT(DISTINCT adt.ADTicketId)
            AS TicketsAssigned,
        SUM(CASE WHEN adt.CurrentStatus IN ('Done','Closed','Resolved','Released') THEN 1 ELSE 0 END)
            AS TicketsCompleted,
        COALESCE(SUM(adt.StoryPoints), 0)
            AS StoryPointsAssigned,
        COALESCE(SUM(CASE WHEN adt.CurrentStatus IN ('Done','Closed','Resolved','Released')
                          THEN adt.StoryPoints ELSE 0 END), 0)
            AS StoryPointsCompleted,
        ROUND(
            CASE WHEN COUNT(DISTINCT adt.ADTicketId) > 0
                 THEN SUM(CASE WHEN adt.CurrentStatus IN ('Done','Closed','Resolved','Released') THEN 1 ELSE 0 END)
                      / COUNT(DISTINCT adt.ADTicketId) * 100
                 ELSE 0 END, 2
        ) AS TicketCompletionPct,
        ROUND(
            CASE WHEN COALESCE(SUM(adt.StoryPoints), 0) > 0
                 THEN COALESCE(SUM(CASE WHEN adt.CurrentStatus IN ('Done','Closed','Resolved','Released')
                                        THEN adt.StoryPoints ELSE 0 END), 0)
                      / SUM(adt.StoryPoints) * 100
                 ELSE 0 END, 2
        ) AS SPCompletionPct,
        CASE
            WHEN COUNT(DISTINCT adt.ADTicketId) = 0 THEN 'N/A'
            WHEN SUM(CASE WHEN adt.CurrentStatus IN ('Done','Closed','Resolved','Released') THEN 1 ELSE 0 END)
                 / COUNT(DISTINCT adt.ADTicketId) >= 0.80 THEN 'Green'
            WHEN SUM(CASE WHEN adt.CurrentStatus IN ('Done','Closed','Resolved','Released') THEN 1 ELSE 0 END)
                 / COUNT(DISTINCT adt.ADTicketId) >= 0.50 THEN 'Amber'
            ELSE 'Red'
        END AS RAGStatus
    FROM ADTicketAssignments ada
    JOIN ADTickets       adt  ON ada.ADTicketId = adt.ADTicketId
    JOIN ADTicketSprints adts ON adt.ADTicketId = adts.ADTicketId
    WHERE ada.IsApprovedAssignee = 1
      AND adts.SprintStartDate IS NOT NULL
    GROUP BY
        ada.Assignee, ada.RoleLabel,
        adts.BoardName, adts.SprintName, adts.SprintState,
        adts.SprintStartDate, adts.SprintEndDate
    ORDER BY adts.SprintStartDate, ada.Assignee
    """,
    """
    CREATE OR REPLACE VIEW vw_ADUserWorklogSummary AS
    SELECT
        adwl.Author,
        adwl.IsApprovedAssignee,
        DATE_FORMAT(adwl.WorkDate, '%Y-%m')         AS WorkMonth,
        ROUND(SUM(adwl.TimeSpentSeconds) / 3600, 2) AS HoursLogged,
        COUNT(DISTINCT adwl.ADTicketId)              AS DistinctTickets
    FROM ADTicketWorkLogs adwl
    WHERE adwl.WorkDate IS NOT NULL
    GROUP BY adwl.Author, adwl.IsApprovedAssignee, DATE_FORMAT(adwl.WorkDate, '%Y-%m')
    ORDER BY WorkMonth, adwl.Author
    """,
    """
    CREATE OR REPLACE VIEW vw_ADUserTicketSummary AS
    SELECT
        ada.Assignee,
        ada.SequenceNumber,
        ada.RoleLabel,
        adt.IssueType,
        adt.CurrentStatus,
        adt.Priority,
        COUNT(DISTINCT adt.ADTicketId)    AS TicketCount,
        COALESCE(SUM(adt.StoryPoints), 0) AS TotalStoryPoints
    FROM ADTicketAssignments ada
    JOIN ADTickets adt ON ada.ADTicketId = adt.ADTicketId
    WHERE ada.IsApprovedAssignee = 1
    GROUP BY
        ada.Assignee, ada.SequenceNumber, ada.RoleLabel,
        adt.IssueType, adt.CurrentStatus, adt.Priority
    ORDER BY ada.Assignee, ada.SequenceNumber
    """,
]

_DDL_MIGRATIONS: list = [
    ("ADTickets", "JiraHost", "VARCHAR(255) NOT NULL DEFAULT '' AFTER ClientId"),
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


def _ensure_unique_key(cursor, db_name, table, index_name, columns):
    """Recreate a unique key if its column list doesn't match `columns`."""
    cursor.execute(
        """SELECT COLUMN_NAME FROM information_schema.STATISTICS
           WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s AND INDEX_NAME=%s
           ORDER BY SEQ_IN_INDEX""",
        (db_name, table, index_name)
    )
    existing_cols = [r[0] for r in cursor.fetchall()]
    if existing_cols == columns:
        return
    if existing_cols:
        cursor.execute(f"ALTER TABLE `{table}` DROP INDEX `{index_name}`")
    cols_sql = ", ".join(f"`{c}`" for c in columns)
    cursor.execute(f"ALTER TABLE `{table}` ADD UNIQUE KEY `{index_name}` ({cols_sql})")
    print(f"  ✅ Rebuilt unique key {table}.{index_name} -> ({', '.join(columns)})")


def ensure_tables(conn):
    db_name = conn.database
    cursor  = conn.cursor()
    for ddl in _DDL_TABLES:
        cursor.execute(ddl)
    for table, column, col_def in _DDL_MIGRATIONS:
        _add_column_if_missing(cursor, db_name, table, column, col_def)
    _ensure_unique_key(cursor, db_name, "ADTickets", "uq_adt_key", ["JiraHost", "IssueKey"])
    for ddl in _DDL_VIEWS:
        cursor.execute(ddl)
    conn.commit()
    cursor.close()
    print("✅ AD tables and views are ready.")


def get_last_ingested_at(conn):
    cursor = conn.cursor()
    cursor.execute("SELECT MAX(LastIngestedAt) FROM ADTickets")
    row = cursor.fetchone()
    cursor.close()
    return row[0] if row and row[0] else None


# ===========================================================================
# Jira Cloud client (Basic auth)
# ===========================================================================

class ADJiraClient:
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

    def _get(self, path, params=None, retries=3):
        url  = f"{self.base_url}{path}"
        for attempt in range(retries):
            try:
                resp = self.session.get(url, params=params, timeout=self.timeout,
                                        allow_redirects=False)
                break
            except (requests.exceptions.ConnectionError, requests.exceptions.Timeout):
                if attempt == retries - 1:
                    raise
                time.sleep(1 * (attempt + 1))
        if resp.is_redirect or resp.status_code in (301, 302, 303, 307, 308):
            loc = resp.headers.get("Location", "")
            raise ConnectionError(
                f"❌ Auth redirect to: {loc}\n"
                f"   Check JIRA_EMAIL and JIRA_API_TOKEN in config [adroitent]."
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


def extract_sprints(sprint_field_value, jira_client, host_label=None):
    """
    Normalise Cloud sprint field into a list of sprint dicts including board info.
    Cloud returns a list of sprint objects with a boardId.

    `host_label` (e.g. "talentalignai") is prefixed onto the board name so
    that boards with the same default name ("SCRUM board") from different
    Jira Cloud sites don't collide when synced into the shared JiraBoards table.
    """
    if not sprint_field_value:
        return []
    items = sprint_field_value if isinstance(sprint_field_value, list) else [sprint_field_value]
    result = []

    def _board_name(board_id):
        if not board_id:
            return None
        name = jira_client.get_board_name(board_id)
        return f"{host_label}: {name}" if host_label and name else name

    for item in items:
        if isinstance(item, dict):
            board_id = item.get("boardId") or item.get("originBoardId") or item.get("rapidViewId")
            result.append({
                "id":        item.get("id"),
                "name":      item.get("name"),
                "state":     item.get("state"),
                "startDate": _parse_date_str(item.get("startDate")),
                "endDate":   _parse_date_str(item.get("endDate")),
                "boardId":   board_id,
                "boardName": _board_name(board_id),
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
                    "boardName": _board_name(board_id),
                })
    return result


def parse_assignment_history(issue_data, approved_display_names, mark_all_approved=False):
    """
    Walk changelog to build the full assignment chain.
    Cloud stores display names in changelog toString/fromString.
    SequenceNumber 1 = developer, 2 = QA, 3+ = other.

    If mark_all_approved is True (no fixed roster configured), every
    assignee in the chain is marked IsApprovedAssignee=1.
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
                    "IsApprovedAssignee": 1 if (mark_all_approved or to_name in approved) else 0,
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
                "IsApprovedAssignee": 1 if (mark_all_approved or name in approved) else 0,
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


def parse_worklogs(worklogs_data, approved_display_names, mark_all_approved=False):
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
            "IsApprovedAssignee": 1 if (mark_all_approved or name in approved) else 0,
        })
    return records


# ===========================================================================
# DB write helpers
# ===========================================================================

def upsert_users(conn, client_id, resolved_users):
    """Sync AD user records into ADUsers."""
    cursor = conn.cursor()
    now    = datetime.now(timezone.utc).replace(tzinfo=None)
    for u in resolved_users:
        cursor.execute(
            "SELECT ADUserId FROM ADUsers WHERE ClientId=%s AND AccountId=%s LIMIT 1",
            (client_id, u["accountId"])
        )
        if cursor.fetchone():
            cursor.execute(
                """UPDATE ADUsers SET DisplayName=%s, EmailAddress=%s,
                   IsApprovedAssignee=1, LastSyncedAt=%s
                   WHERE ClientId=%s AND AccountId=%s""",
                (u["displayName"], u["emailAddress"], now, client_id, u["accountId"])
            )
        else:
            cursor.execute(
                """INSERT INTO ADUsers
                   (ClientId, AccountId, DisplayName, EmailAddress, IsApprovedAssignee, LastSyncedAt)
                   VALUES (%s,%s,%s,%s,1,%s)""",
                (client_id, u["accountId"], u["displayName"], u["emailAddress"], now)
            )
    conn.commit()
    cursor.close()
    print(f"✅ ADUsers synced ({len(resolved_users)} records)")


def upsert_ticket(cursor, client_id, jira_host, issue_key, fields_dict):
    cursor.execute(
        "SELECT ADTicketId FROM ADTickets WHERE JiraHost = %s AND IssueKey = %s LIMIT 1",
        (jira_host, issue_key)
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
            """UPDATE ADTickets SET
               ClientId=%s, IssueType=%s, IssueSummary=%s, CurrentStatus=%s,
               CurrentAssignee=%s, Reporter=%s, StoryPoints=%s, Priority=%s,
               Labels=%s, EpicKey=%s, Resolution=%s,
               IssueCreatedAt=%s, IssueUpdatedAt=%s, IssueResolvedAt=%s,
               LastIngestedAt=%s
               WHERE JiraHost=%s AND IssueKey=%s""",
            common + (jira_host, issue_key),
        )
        return existing[0]

    cursor.execute(
        """INSERT INTO ADTickets
           (ClientId, JiraHost, IssueKey, IssueType, IssueSummary, CurrentStatus,
            CurrentAssignee, Reporter, StoryPoints, Priority, Labels,
            EpicKey, Resolution, IssueCreatedAt, IssueUpdatedAt, IssueResolvedAt,
            LastIngestedAt)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        common[:1] + (jira_host, issue_key) + common[1:],
    )
    return cursor.lastrowid


def upsert_sprints(cursor, ad_ticket_id, sprints):
    for sp in sprints:
        sprint_id = sp.get("id")
        if not sprint_id:
            continue
        cursor.execute(
            "SELECT ADTicketSprintId FROM ADTicketSprints "
            "WHERE ADTicketId=%s AND JiraSprintId=%s LIMIT 1",
            (ad_ticket_id, sprint_id)
        )
        if cursor.fetchone():
            cursor.execute(
                """UPDATE ADTicketSprints
                   SET SprintName=%s, SprintState=%s, SprintStartDate=%s,
                       SprintEndDate=%s, BoardId=%s, BoardName=%s
                   WHERE ADTicketId=%s AND JiraSprintId=%s""",
                (sp.get("name"), sp.get("state"),
                 sp.get("startDate"), sp.get("endDate"),
                 sp.get("boardId"), sp.get("boardName"),
                 ad_ticket_id, sprint_id)
            )
        else:
            cursor.execute(
                """INSERT INTO ADTicketSprints
                   (ADTicketId, JiraSprintId, SprintName, SprintState,
                    SprintStartDate, SprintEndDate, BoardId, BoardName)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
                (ad_ticket_id, sprint_id,
                 sp.get("name"), sp.get("state"),
                 sp.get("startDate"), sp.get("endDate"),
                 sp.get("boardId"), sp.get("boardName"))
            )


def replace_assignments(cursor, ad_ticket_id, issue_key, assignments):
    cursor.execute("DELETE FROM ADTicketAssignments WHERE ADTicketId=%s", (ad_ticket_id,))
    for rec in assignments:
        cursor.execute(
            """INSERT INTO ADTicketAssignments
               (ADTicketId, IssueKey, Assignee, AssignedAt, UnassignedAt,
                SequenceNumber, IsApprovedAssignee, RoleLabel)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
            (ad_ticket_id, issue_key,
             rec["Assignee"], rec["AssignedAt"], rec["UnassignedAt"],
             rec["SequenceNumber"], rec["IsApprovedAssignee"], rec["RoleLabel"])
        )


def replace_worklogs(cursor, ad_ticket_id, issue_key, worklogs):
    cursor.execute("DELETE FROM ADTicketWorkLogs WHERE ADTicketId=%s", (ad_ticket_id,))
    for rec in worklogs:
        cursor.execute(
            """INSERT INTO ADTicketWorkLogs
               (ADTicketId, IssueKey, Author, TimeSpentSeconds, WorkDate,
                Comment, JiraWorkLogId, IsApprovedAssignee)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
            (ad_ticket_id, issue_key,
             rec["Author"], rec["TimeSpentSeconds"], rec["WorkDate"],
             rec["Comment"], rec["JiraWorkLogId"], rec["IsApprovedAssignee"])
        )


def sync_jira_tables(conn, client_id):
    """
    Forward-sync ADTickets/ADTicketSprints into the generic JiraBoards/
    JiraSprints/JiraIssues tables the dashboard reads from (mirrors
    sync_jira_tables in wk_user_ingestion.py).

    Adroitent has two separate Jira Cloud sites both using the default
    "SCRUM board" name and overlapping Jira-side sprint/board IDs, so
    BoardName is host-prefixed at ingestion time (e.g. "devailey: SCRUM
    board") to keep the two sites distinct in JiraBoards/JiraSprints.
    """
    cursor = conn.cursor(dictionary=True)
    boards_inserted = sprints_updated = sprints_inserted = 0
    issues_updated = issues_inserted = past_sprints_closed = 0

    try:
        # ── 0. Ensure JiraBoards rows exist for every board seen ────────────
        cursor.execute("""
            SELECT DISTINCT adts.BoardId, adts.BoardName
            FROM ADTicketSprints adts
            JOIN ADTickets adt ON adts.ADTicketId = adt.ADTicketId
            WHERE adt.ClientId = %s AND adts.BoardName IS NOT NULL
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
                    (client_id, "SCRUM", row["BoardId"], row["BoardName"])
                )
                boards_inserted += 1
        conn.commit()

        # ── 1. Sync JiraSprints ──────────────────────────────────────────────
        cursor.execute("""
            SELECT
                CAST(adts.JiraSprintId AS CHAR)         AS sprint_id_str,
                MAX(adts.SprintName)                     AS sprint_name,
                CASE
                    WHEN MAX(adts.SprintEndDate) IS NOT NULL
                         AND MAX(adts.SprintEndDate) < CURDATE()          THEN 'closed'
                    WHEN MIN(adts.SprintStartDate) IS NOT NULL
                         AND MIN(adts.SprintStartDate) > CURDATE()        THEN 'future'
                    WHEN SUM(UPPER(adts.SprintState) = 'ACTIVE') > 0      THEN 'active'
                    WHEN SUM(UPPER(adts.SprintState) = 'CLOSED') > 0      THEN 'closed'
                    ELSE 'future'
                END                                      AS sprint_state,
                MAX(adts.SprintStartDate)                AS sprint_start,
                MAX(adts.SprintEndDate)                  AS sprint_end,
                jb.JiraBoardId                           AS jira_board_id
            FROM ADTicketSprints adts
            JOIN ADTickets adt ON adts.ADTicketId = adt.ADTicketId
            JOIN JiraBoards jb
              ON jb.ClientId = adt.ClientId AND jb.BoardName = adts.BoardName
            WHERE adt.ClientId = %s
              AND adts.JiraSprintId IS NOT NULL
              AND adts.BoardName    IS NOT NULL
            GROUP BY CAST(adts.JiraSprintId AS CHAR), jb.JiraBoardId
        """, (client_id,))
        sprint_rows = cursor.fetchall()

        for sp in sprint_rows:
            start_str = (sp["sprint_start"].strftime("%Y-%m-%dT00:00:00.000Z")
                         if sp["sprint_start"] else None)
            end_str   = (sp["sprint_end"].strftime("%Y-%m-%dT00:00:00.000Z")
                         if sp["sprint_end"]   else None)

            cursor.execute(
                "SELECT JiraSprintId FROM JiraSprints "
                "WHERE SprintId=%s AND JiraBoardId=%s LIMIT 1",
                (sp["sprint_id_str"], sp["jira_board_id"])
            )
            existing = cursor.fetchone()

            if existing:
                cursor.execute("""
                    UPDATE JiraSprints
                       SET SprintName=%s, SprintState=%s,
                           SprintStart=%s, SprintEnd=%s
                     WHERE SprintId=%s AND JiraBoardId=%s
                """, (sp["sprint_name"], sp["sprint_state"],
                      start_str, end_str,
                      sp["sprint_id_str"], sp["jira_board_id"]))
                sprints_updated += 1
            else:
                cursor.execute("""
                    INSERT INTO JiraSprints
                        (JiraBoardId, SprintId, SprintName, SprintState,
                         SprintStart, SprintEnd)
                    VALUES (%s, %s, %s, %s, %s, %s)
                """, (sp["jira_board_id"], sp["sprint_id_str"],
                      sp["sprint_name"],   sp["sprint_state"],
                      start_str, end_str))
                sprints_inserted += 1

        conn.commit()

        # ── 2. Update existing JiraIssues ────────────────────────────────────
        # Joined through (SprintId, BoardName) so the host-prefixed board
        # name keeps the two Adroitent Jira sites' overlapping IssueKeys
        # (both projects use key "SCRUM") from cross-updating each other.
        cursor.execute("""
            UPDATE JiraIssues ji
              JOIN JiraSprints js  ON ji.JiraSprintId = js.JiraSprintId
              JOIN JiraBoards  jb  ON js.JiraBoardId  = jb.JiraBoardId
              JOIN ADTicketSprints adts
                ON CAST(adts.JiraSprintId AS CHAR) = js.SprintId
               AND adts.BoardName = jb.BoardName
              JOIN ADTickets adt
                ON adts.ADTicketId = adt.ADTicketId
               AND adt.IssueKey    = ji.IssueKey
               SET ji.IssueStatus      = adt.CurrentStatus,
                   ji.IssueStoryPoints = adt.StoryPoints,
                   ji.IssueAssignee    = adt.CurrentAssignee
             WHERE jb.ClientId = %s
        """, (client_id,))
        issues_updated = cursor.rowcount
        conn.commit()

        # ── 3. Insert missing (IssueKey × JiraSprintId) rows ────────────────
        cursor.execute("""
            SELECT DISTINCT
                adt.IssueKey,
                adt.IssueType,
                adt.IssueSummary,
                adt.CurrentStatus,
                adt.StoryPoints,
                adt.Priority,
                adt.CurrentAssignee,
                js.JiraSprintId  AS jira_sprint_pk
            FROM ADTickets adt
            JOIN ADTicketSprints adts ON adt.ADTicketId = adts.ADTicketId
            JOIN JiraBoards jb
              ON jb.ClientId = adt.ClientId AND jb.BoardName = adts.BoardName
            JOIN JiraSprints js
              ON js.SprintId    = CAST(adts.JiraSprintId AS CHAR)
             AND js.JiraBoardId = jb.JiraBoardId
            LEFT JOIN JiraIssues ji
              ON ji.IssueKey     = adt.IssueKey
             AND ji.JiraSprintId = js.JiraSprintId
            WHERE adt.ClientId      = %s
              AND adts.JiraSprintId IS NOT NULL
              AND adts.BoardName    IS NOT NULL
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
                  row["IssueType"],      row["IssueSummary"], row["CurrentStatus"],
                  row["StoryPoints"],    row["Priority"],     row["CurrentAssignee"]))
            issues_inserted += 1

        conn.commit()

        # ── 4. Date-based cleanup ─────────────────────────────────────────────
        cursor.execute("""
            UPDATE JiraSprints js
              JOIN JiraBoards jb ON js.JiraBoardId = jb.JiraBoardId
               SET js.SprintState = 'closed'
             WHERE jb.ClientId = %s
               AND js.SprintEnd IS NOT NULL
               AND js.SprintEnd != 'N/A'
               AND LEFT(js.SprintEnd, 10) < CURDATE()
               AND js.SprintState != 'closed'
        """, (client_id,))
        past_sprints_closed = cursor.rowcount
        conn.commit()

        print(f"✅ JiraBoards/JiraSprints/JiraIssues sync complete — "
              f"boards+{boards_inserted}, sprints upd/ins={sprints_updated}/{sprints_inserted}, "
              f"issues upd/ins={issues_updated}/{issues_inserted}, "
              f"past sprints closed={past_sprints_closed}")

    except Exception as e:
        conn.rollback()
        print(f"⚠️  sync_jira_tables error: {e}")
        raise
    finally:
        cursor.close()


def extract_issue_fields(issue, sp_field, sprint_field, jira_client, host_label=None):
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
        "_sprints":        extract_sprints(f.get(sprint_field), jira_client, host_label),
        "_assignee":       assignee,
    }


# ===========================================================================
# Main ingestion
# ===========================================================================

def build_jql(project_key, since_date, account_ids=None):
    """
    project = "{project_key}" AND updated >= "{since_date}" ORDER BY updated DESC

    If account_ids is a non-empty collection, also filter by
    `assignee was in (...)` (Cloud uses accountId, not display name).
    """
    base = f'project = "{project_key}" AND updated >= "{since_date}"'
    if account_ids:
        quoted = ", ".join(f'"{aid}"' for aid in sorted(account_ids))
        base   = f'project = "{project_key}" AND assignee was in ({quoted}) AND updated >= "{since_date}"'
    return f"{base} ORDER BY updated DESC"


def ingest(conn, client_id, instance: dict, since_date, full_reload=False):
    """Ingest data from a single Adroitent Jira instance."""
    inst_name              = instance["name"]
    project_key            = instance["project_key"]
    approved_display_names = instance["approved"]
    use_roster             = bool(approved_display_names)
    jira_host              = urlparse(instance["url"]).netloc
    host_label             = jira_host.split(".")[0]
    jira                   = ADJiraClient(instance["url"], instance["email"], instance["token"])

    # ── Step 1: resolve approved users (only if a roster is configured) ────
    account_ids        = set()
    display_names_set  = set(approved_display_names)
    if use_roster:
        print(f"📡 {inst_name}: resolving {len(approved_display_names)} approved user(s) …")
        resolved_users = jira.resolve_approved_users(approved_display_names)
        upsert_users(conn, client_id, resolved_users)
        account_ids       = {u["accountId"]   for u in resolved_users}
        display_names_set |= {u["displayName"] for u in resolved_users}
    else:
        print(f"📡 {inst_name}: no approved-assignee roster configured — "
              f"ingesting all issues in project '{project_key}' "
              f"and treating all assignees as approved.")

    # ── Step 2: detect custom fields ──────────────────────────────────────
    print("\n🔍 Detecting Jira custom fields …")
    sp_field     = jira.detect_story_points_field()
    sprint_field = jira.detect_custom_field("Sprint") or "customfield_10020"

    # ── Step 3: optional full reload ──────────────────────────────────────
    if full_reload:
        print(f"🗑️  Full reload: clearing ADTickets for ClientId={client_id} …")
        cursor = conn.cursor()
        cursor.execute("DELETE FROM ADTickets WHERE ClientId = %s", (client_id,))
        conn.commit()
        cursor.close()

    # ── Step 4: JQL search ─────────────────────────────────────────────────
    jql = build_jql(project_key, since_date, account_ids if use_roster else None)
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
    seen_users: dict  = {}
    errors            = 0

    cursor = conn.cursor()

    for idx, issue in enumerate(issues, 1):
        key = issue.get("key", "")
        try:
            extracted = extract_issue_fields(issue, sp_field, sprint_field, jira, host_label)
            sprints   = extracted.pop("_sprints", [])
            assignee  = extracted.pop("_assignee", None)

            if not use_roster and assignee and assignee.get("accountId"):
                seen_users[assignee["accountId"]] = {
                    "originalName": assignee.get("displayName", ""),
                    "accountId":    assignee["accountId"],
                    "displayName":  assignee.get("displayName", ""),
                    "emailAddress": assignee.get("emailAddress", ""),
                }

            for sp in sprints:
                if sp.get("boardId"):
                    boards_seen.add(sp["boardId"])

            ad_ticket_id = upsert_ticket(cursor, client_id, jira_host, key, extracted)
            tickets_upserted += 1

            upsert_sprints(cursor, ad_ticket_id, sprints)
            sprints_upserted += len(sprints)

            assignments = parse_assignment_history(issue, display_names_set, mark_all_approved=not use_roster)
            replace_assignments(cursor, ad_ticket_id, key, assignments)
            assignments_saved += len(assignments)

            wl_raw   = jira.get_worklogs(key)
            worklogs = parse_worklogs(wl_raw, display_names_set, mark_all_approved=not use_roster)
            replace_worklogs(cursor, ad_ticket_id, key, worklogs)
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

    if not use_roster and seen_users:
        upsert_users(conn, client_id, list(seen_users.values()))

    print("\n" + "=" * 70)
    print("✅ AD Ingestion complete")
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

    # Parse all Adroitent Jira instances from config (numbered keys _1, _2 …)
    instances = []
    idx = 1
    while config.has_option("adroitent", f"JIRA_URL_{idx}"):
        instances.append({
            "index":       idx,
            "name":        config.get("adroitent", f"JIRA_NAME_{idx}",         fallback=f"Jira Instance {idx}"),
            "url":         config.get("adroitent", f"JIRA_URL_{idx}"),
            "project_key": config.get("adroitent", f"JIRA_PROJECT_KEY_{idx}",  fallback=DEFAULT_PROJECT_KEY),
            "email":       config.get("adroitent", f"JIRA_EMAIL_{idx}",        fallback=""),
            "token":       config.get("adroitent", f"JIRA_API_TOKEN_{idx}",    fallback=""),
            "approved":    json.loads(config.get("adroitent", f"APPROVED_ASSIGNEES_{idx}", fallback="[]")),
        })
        idx += 1

    if not instances:
        print("❌ No Jira instances found in config [adroitent]. Nothing to ingest.")
        sys.exit(1)

    print(f"🔗 Adroitent Jira instances : {len(instances)}")
    for inst in instances:
        print(f"   {inst['name']} → {inst['url']}  (project={inst['project_key']}, "
              f"{len(inst['approved'])} approved assignees)")

    try:
        conn = get_db_conn(config)
    except Exception as e:
        print(f"❌ DB connection failed: {e}")
        sys.exit(1)

    ensure_tables(conn)

    try:
        client_id = lookup_client_id(conn, config, "Adroitent")
        print(f"✅ Adroitent client ID from registry: {client_id}")
    except ValueError as e:
        print(f"❌ {e}")
        conn.close()
        sys.exit(1)

    for i, inst in enumerate(instances):
        print(f"\n{'='*70}")
        print(f"🔄 Instance {inst['index']}: {inst['name']}  ({inst['url']})")
        try:
            ingest(conn, client_id, inst, since_date,
                   full_reload=(full_reload and i == 0))
        except KeyboardInterrupt:
            print("\n⚠️  Interrupted by user")
            break
        except Exception as e:
            print(f"❌ Ingestion error for {inst['name']}: {e}")
            conn.rollback()

    # Forward-sync fresh AD data into JiraSprints/JiraIssues so the dashboard
    # sees current sprint states and ticket statuses immediately.
    try:
        sync_jira_tables(conn, client_id)
    except Exception as e:
        print(f"⚠️  JiraSprints/JiraIssues sync skipped due to error: {e}")

    conn.close()
