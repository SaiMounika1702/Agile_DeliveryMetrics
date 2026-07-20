"""
wk_user_ingestion.py
--------------------
User-centric ingestion of WK Jira tickets into AgileDeliveryMetrics.

Strategy
--------
1. Resolve each APPROVED_ASSIGNEES display name to its Jira username via the
   user-search API.  Jira Data Center JQL requires usernames, not display names.
2. Search all tickets ever assigned to those users across ALL boards (no board
   filter) using: assignee was in ("username1", ...) AND updated >= since_date
3. Extract board identity from each ticket's sprint field (rapidViewId) and
   cache board names via the Agile API.
4. Parse the full dev → QA assignment chain from the changelog so both roles
   are credited for the same ticket in metrics queries.
5. Fetch and store raw worklogs per ticket.

Tables written:
  WKUsers            — display name ↔ Jira username mapping
  WKTickets          — one row per Jira issue
  WKTicketSprints    — sprint + board membership per ticket
  WKTicketAssignments — full assignment chain (seq 1=Dev, 2=QA, …)
  WKTicketWorkLogs   — raw worklog entries

Views (created once, live queries):
  vw_WKUserSprintMetrics   — tickets/SP assigned vs completed + RAG per sprint
  vw_WKUserWorklogSummary  — hours logged per user per month
  vw_WKUserTicketSummary   — ticket counts by role / status / type

Usage
-----
  python jira/wk_user_ingestion.py                     # incremental
  python jira/wk_user_ingestion.py --full-reload        # wipe and re-ingest all
  python jira/wk_user_ingestion.py --since 2025-01-01  # custom start date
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

# ---------------------------------------------------------------------------
CONFIG_PATH = Path(__file__).parent.parent / "config" / "config.ini"
MIN_DATE    = "2024-01-01"
RATE_SLEEP  = 0.08   # seconds between Jira API calls

# ===========================================================================
# DDL — tables and views (idempotent; safe to run on every startup)
# ===========================================================================

_DDL_TABLES = [
    # WKUsers — approved assignees with resolved Jira usernames
    """
    CREATE TABLE IF NOT EXISTS WKUsers (
        WKUserId           INT          NOT NULL PRIMARY KEY AUTO_INCREMENT,
        ClientId           INT          NOT NULL,
        JiraUsername       VARCHAR(255) NOT NULL,
        DisplayName        VARCHAR(255),
        EmailAddress       VARCHAR(255),
        IsApprovedAssignee TINYINT(1)   NOT NULL DEFAULT 1,
        LastSyncedAt       DATETIME,
        UNIQUE KEY uq_wku_user   (ClientId, JiraUsername),
        INDEX idx_wku_display    (DisplayName)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    # WKTickets — one row per Jira issue key
    """
    CREATE TABLE IF NOT EXISTS WKTickets (
        WKTicketId        INT            NOT NULL PRIMARY KEY AUTO_INCREMENT,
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
        UNIQUE KEY uq_wkt_key  (IssueKey),
        INDEX idx_wkt_client   (ClientId),
        INDEX idx_wkt_status   (CurrentStatus),
        INDEX idx_wkt_assignee (CurrentAssignee),
        INDEX idx_wkt_updated  (IssueUpdatedAt)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    # WKTicketSprints — sprint + board membership (many per ticket)
    """
    CREATE TABLE IF NOT EXISTS WKTicketSprints (
        WKTicketSprintId  INT          NOT NULL PRIMARY KEY AUTO_INCREMENT,
        WKTicketId        INT          NOT NULL,
        JiraSprintId      BIGINT,
        SprintName        VARCHAR(200),
        SprintState       VARCHAR(50),
        SprintStartDate   DATE,
        SprintEndDate     DATE,
        BoardId           BIGINT,
        BoardName         VARCHAR(200),
        UNIQUE KEY uq_wkts (WKTicketId, JiraSprintId),
        INDEX idx_wkts_ticket (WKTicketId),
        INDEX idx_wkts_sprint (JiraSprintId),
        INDEX idx_wkts_start  (SprintStartDate),
        INDEX idx_wkts_board  (BoardId),
        CONSTRAINT fk_wkts_ticket FOREIGN KEY (WKTicketId)
            REFERENCES WKTickets(WKTicketId) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    # WKTicketAssignments — full assignment chain per ticket
    """
    CREATE TABLE IF NOT EXISTS WKTicketAssignments (
        WKAssignmentId      INT          NOT NULL PRIMARY KEY AUTO_INCREMENT,
        WKTicketId          INT          NOT NULL,
        IssueKey            VARCHAR(50)  NOT NULL,
        Assignee            VARCHAR(255) NOT NULL,
        AssignedAt          DATETIME,
        UnassignedAt        DATETIME,
        SequenceNumber      INT          NOT NULL DEFAULT 1,
        IsApprovedAssignee  TINYINT(1)   NOT NULL DEFAULT 0,
        RoleLabel           VARCHAR(20),
        INDEX idx_wka_ticket   (WKTicketId),
        INDEX idx_wka_assignee (Assignee),
        INDEX idx_wka_approved (IsApprovedAssignee),
        CONSTRAINT fk_wka_ticket FOREIGN KEY (WKTicketId)
            REFERENCES WKTickets(WKTicketId) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    # WKTicketWorkLogs — raw worklog entries
    """
    CREATE TABLE IF NOT EXISTS WKTicketWorkLogs (
        WKWorkLogId         INT          NOT NULL PRIMARY KEY AUTO_INCREMENT,
        WKTicketId          INT          NOT NULL,
        IssueKey            VARCHAR(50)  NOT NULL,
        Author              VARCHAR(255) NOT NULL,
        TimeSpentSeconds    INT          DEFAULT 0,
        WorkDate            DATETIME,
        Comment             TEXT,
        JiraWorkLogId       VARCHAR(50),
        IsApprovedAssignee  TINYINT(1)   NOT NULL DEFAULT 0,
        UNIQUE KEY uq_wkwl_jira (WKTicketId, JiraWorkLogId),
        INDEX idx_wkwl_ticket (WKTicketId),
        INDEX idx_wkwl_author (Author),
        INDEX idx_wkwl_date   (WorkDate),
        CONSTRAINT fk_wkwl_ticket FOREIGN KEY (WKTicketId)
            REFERENCES WKTickets(WKTicketId) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
]

_DDL_VIEWS = [
    """
    CREATE OR REPLACE VIEW vw_WKUserSprintMetrics AS
    SELECT
        base.Assignee,
        base.SprintName,
        base.SprintState,
        base.SprintStartDate,
        base.SprintEndDate,
        COUNT(*)                                                     AS TicketsAssigned,
        SUM(base.IsDone)                                             AS TicketsCompleted,
        COALESCE(SUM(base.StoryPoints), 0)                           AS StoryPointsAssigned,
        COALESCE(SUM(CASE WHEN base.IsDone THEN base.StoryPoints ELSE 0 END), 0)
                                                                     AS StoryPointsCompleted,
        ROUND(
            CASE WHEN COUNT(*) > 0
                 THEN SUM(base.IsDone) * 100.0 / COUNT(*)
                 ELSE 0 END, 1
        )                                                            AS TicketCompletionPct,
        CASE
            WHEN COUNT(*) = 0                               THEN 'N/A'
            WHEN SUM(base.IsDone) * 1.0 / COUNT(*) >= 0.80 THEN 'Green'
            WHEN SUM(base.IsDone) * 1.0 / COUNT(*) >= 0.50 THEN 'Amber'
            ELSE 'Red'
        END                                                          AS RAGStatus
    FROM (
        SELECT DISTINCT
            wkt.WKTicketId,
            wkt.CurrentAssignee                                      AS Assignee,
            COALESCE(wkt.StoryPoints, 0)                             AS StoryPoints,
            CASE WHEN wkt.CurrentStatus
                 IN ('Done','Closed','Resolved','Released')
                 THEN 1 ELSE 0 END                                   AS IsDone,
            wkts.SprintName,
            CASE
                WHEN wkts.SprintEndDate IS NOT NULL
                     AND wkts.SprintEndDate < CURDATE()              THEN 'CLOSED'
                WHEN wkts.SprintStartDate IS NOT NULL
                     AND wkts.SprintStartDate > CURDATE()            THEN 'FUTURE'
                ELSE 'ACTIVE'
            END                                                      AS SprintState,
            wkts.SprintStartDate,
            wkts.SprintEndDate
        FROM WKTickets wkt
        JOIN WKUsers wku
          ON wku.ClientId           = wkt.ClientId
         AND wku.DisplayName        = wkt.CurrentAssignee
         AND wku.IsApprovedAssignee = 1
        JOIN WKTicketSprints wkts ON wkt.WKTicketId = wkts.WKTicketId
        JOIN (
            SELECT wkts2.WKTicketId, MAX(wkts2.SprintStartDate) AS max_started
            FROM WKTicketSprints wkts2
            WHERE wkts2.SprintStartDate IS NOT NULL
              AND wkts2.SprintStartDate <= CURDATE()
            GROUP BY wkts2.WKTicketId
        ) lsp ON lsp.WKTicketId      = wkt.WKTicketId
             AND wkts.SprintStartDate = lsp.max_started
        WHERE wkts.SprintStartDate IS NOT NULL
    ) base
    GROUP BY
        base.Assignee,
        base.SprintName, base.SprintState,
        base.SprintStartDate, base.SprintEndDate
    ORDER BY base.SprintStartDate DESC, base.SprintName, base.Assignee
    """,
    """
    CREATE OR REPLACE VIEW vw_WKUserWorklogSummary AS
    SELECT
        wkwl.Author,
        wkwl.IsApprovedAssignee,
        DATE_FORMAT(wkwl.WorkDate, '%Y-%m')         AS WorkMonth,
        ROUND(SUM(wkwl.TimeSpentSeconds) / 3600, 2) AS HoursLogged,
        COUNT(DISTINCT wkwl.WKTicketId)              AS DistinctTickets
    FROM WKTicketWorkLogs wkwl
    WHERE wkwl.WorkDate IS NOT NULL
    GROUP BY wkwl.Author, wkwl.IsApprovedAssignee, DATE_FORMAT(wkwl.WorkDate, '%Y-%m')
    ORDER BY WorkMonth, wkwl.Author
    """,
    """
    CREATE OR REPLACE VIEW vw_WKUserTicketSummary AS
    SELECT
        wka.Assignee,
        wka.SequenceNumber,
        wka.RoleLabel,
        wkt.IssueType,
        wkt.CurrentStatus,
        wkt.Priority,
        COUNT(DISTINCT wkt.WKTicketId)    AS TicketCount,
        COALESCE(SUM(wkt.StoryPoints), 0) AS TotalStoryPoints
    FROM WKTicketAssignments wka
    JOIN WKTickets wkt ON wka.WKTicketId = wkt.WKTicketId
    WHERE wka.IsApprovedAssignee = 1
    GROUP BY
        wka.Assignee, wka.SequenceNumber, wka.RoleLabel,
        wkt.IssueType, wkt.CurrentStatus, wkt.Priority
    ORDER BY wka.Assignee, wka.SequenceNumber
    """,
]


# ===========================================================================
# Multi-instance config helper
# ===========================================================================

def get_wk_instances(config) -> list[dict]:
    """
    Parse all WK Jira instances from config.ini.
    Supports numbered keys (JIRA_URL_1, JIRA_URL_2 …) and the legacy
    plain key (JIRA_URL) for backward compatibility.
    Each dict: {index, name, url, email, token, auth_type, approved}
    """
    instances = []
    i = 1
    while config.has_option("wk", f"JIRA_URL_{i}"):
        instances.append({
            "index":     i,
            "name":      config.get("wk", f"JIRA_NAME_{i}",         fallback=f"Jira Instance {i}"),
            "url":       config.get("wk", f"JIRA_URL_{i}"),
            "email":     config.get("wk", f"JIRA_EMAIL_{i}",         fallback=""),
            "token":     config.get("wk", f"JIRA_API_TOKEN_{i}",    fallback=""),
            "auth_type": config.get("wk", f"JIRA_AUTH_TYPE_{i}",    fallback="bearer"),
            "approved":  json.loads(config.get("wk", f"APPROVED_ASSIGNEES_{i}", fallback="[]")),
        })
        i += 1
    # Fallback: legacy plain keys treated as instance 1
    if not instances and config.has_option("wk", "JIRA_URL"):
        instances.append({
            "index":     1,
            "name":      "Jira Instance 1",
            "url":       config.get("wk", "JIRA_URL"),
            "token":     config.get("wk", "JIRA_API_TOKEN", fallback=""),
            "auth_type": "bearer",
            "approved":  json.loads(config.get("wk", "APPROVED_ASSIGNEES", fallback="[]")),
        })
    return instances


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
    """
    Look up the client ID from the registry table at runtime.
    DB_NAME and TABLE_NAME are read from [client_registry] in config.ini
    so they can differ between dev and prod without touching any code.
    """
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
            "Check [client_registry] DB_NAME / TABLE_NAME in config.ini."
        )
    return row[0]


def ensure_tables(conn):
    cursor = conn.cursor()

    for ddl in _DDL_TABLES:
        cursor.execute(ddl)

    # Column migrations — safe on any MySQL version by checking information_schema
    db_name = conn.database
    _add_column_if_missing(cursor, db_name, "WKTicketSprints", "BoardId",   "BIGINT")
    _add_column_if_missing(cursor, db_name, "WKTicketSprints", "BoardName", "VARCHAR(200)")
    _add_index_if_missing(cursor,  db_name, "WKTicketSprints", "idx_wkts_board", "BoardId")

    for ddl in _DDL_VIEWS:
        cursor.execute(ddl)

    conn.commit()
    cursor.close()
    print("✅ Tables and views are ready.")


def _add_column_if_missing(cursor, db_name, table, column, col_def):
    cursor.execute(
        """SELECT COUNT(*) FROM information_schema.COLUMNS
           WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s AND COLUMN_NAME = %s""",
        (db_name, table, column)
    )
    if cursor.fetchone()[0] == 0:
        cursor.execute(f"ALTER TABLE `{table}` ADD COLUMN `{column}` {col_def}")
        print(f"  ✅ Added column {table}.{column}")


def _add_index_if_missing(cursor, db_name, table, index_name, column):
    cursor.execute(
        """SELECT COUNT(*) FROM information_schema.STATISTICS
           WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s AND INDEX_NAME = %s""",
        (db_name, table, index_name)
    )
    if cursor.fetchone()[0] == 0:
        cursor.execute(f"ALTER TABLE `{table}` ADD INDEX `{index_name}` (`{column}`)")


def get_last_ingested_at(conn):
    cursor = conn.cursor()
    cursor.execute("SELECT MAX(LastIngestedAt) FROM WKTickets")
    row = cursor.fetchone()
    cursor.close()
    return row[0] if row and row[0] else None


# ===========================================================================
# Jira HTTP client (Bearer / PAT auth for Jira Data Center)
# ===========================================================================

class WKJiraClient:

    def __init__(self, base_url, token, auth_type="bearer", email="", timeout=30):
        self.base_url     = base_url.rstrip("/")
        self.timeout      = timeout
        self._board_cache = {}
        # Cloud = basic auth + v3 APIs; Data Center = bearer + v2 APIs
        self._is_cloud = auth_type.lower() == "basic"
        self._api       = "3" if self._is_cloud else "2"
        self.session    = requests.Session()
        self.session.headers.update({
            "Accept":       "application/json",
            "Content-Type": "application/json",
        })
        if self._is_cloud:
            self.session.auth = HTTPBasicAuth(email, token)
        else:
            self.session.headers["Authorization"] = f"Bearer {token}"

    def _get(self, path, params=None):
        url  = f"{self.base_url}{path}"
        resp = self.session.get(url, params=params, timeout=self.timeout,
                                allow_redirects=False)
        if resp.is_redirect or resp.status_code in (301, 302, 303, 307, 308):
            loc = resp.headers.get("Location", "")
            raise ConnectionError(
                f"❌ Auth failed — redirected to: {loc}\n"
                f"   Token may be expired. Regenerate in Jira → Profile → Personal Access Tokens."
            )
        if not resp.ok:
            raise ConnectionError(f"❌ HTTP {resp.status_code} from {url}: {resp.text[:300]}")
        ct = resp.headers.get("Content-Type", "")
        if "application/json" not in ct:
            raise ConnectionError(
                f"❌ Expected JSON but got '{ct}' from {url}\n"
                f"   Response: {resp.text[:300]}"
            )
        return resp.json()

    # ── User resolution ────────────────────────────────────────────────────

    def find_user(self, display_name):
        """
        Locate a user by display name.
        • Data Center: GET /rest/api/2/user/search?username=
        • Cloud:       GET /rest/api/3/user/search?query=  (primary)
                       Falls back to paginating /rest/api/3/users/search and
                       doing a local display-name match if the direct search
                       returns nothing (token lacks read:jira-user scope).
        """
        target = display_name.strip().lower()

        if not self._is_cloud:
            # Data Center path
            try:
                results = self._get("/rest/api/2/user/search",
                                    params={"username": display_name, "maxResults": 10})
                for u in (results or []):
                    if (u.get("displayName") or "").strip().lower() == target:
                        return u
                return (results or [None])[0]
            except Exception as e:
                print(f"  ⚠️  User search failed for '{display_name}': {e}")
                return None

        # Cloud: try direct search first
        try:
            results = self._get("/rest/api/3/user/search",
                                params={"query": display_name, "maxResults": 10})
            for u in (results or []):
                if (u.get("displayName") or "").strip().lower() == target:
                    return u
            if results:
                return results[0]
        except Exception:
            pass  # fall through to paginated lookup

        # Cloud fallback: paginate /rest/api/3/users/search and match locally
        try:
            start_at  = 0
            page_size = 50
            while True:
                page = self._get("/rest/api/3/users/search",
                                 params={"startAt": start_at, "maxResults": page_size})
                if not isinstance(page, list):
                    break
                for u in page:
                    if (u.get("displayName") or "").strip().lower() == target:
                        return u
                if len(page) < page_size:
                    break
                start_at += len(page)
                time.sleep(0.05)
        except Exception as e:
            print(f"  ⚠️  User search failed for '{display_name}': {e}")

        return None

    def resolve_approved_users(self, display_names):
        """
        Resolve a list of display names to Jira user dicts.
        Returns list of dicts: {username, displayName, emailAddress, originalName}
        """
        resolved = []
        for name in display_names:
            print(f"  🔍 Resolving user: {name}")
            user = self.find_user(name)
            if user:
                username = user.get("name") or user.get("accountId") or name
                resolved.append({
                    "originalName":  name,
                    "username":      username,
                    "displayName":   user.get("displayName", name),
                    "emailAddress":  user.get("emailAddress", ""),
                })
                print(f"     ✅ {name} → username: '{username}'  ({user.get('displayName', '')})")
            else:
                # Fall back: use the display name as-is as the username
                resolved.append({
                    "originalName":  name,
                    "username":      name,
                    "displayName":   name,
                    "emailAddress":  "",
                })
                print(f"     ⚠️  Not found — using display name as username: '{name}'")
            time.sleep(RATE_SLEEP)
        return resolved

    # ── Field discovery ────────────────────────────────────────────────────

    def detect_custom_field(self, target_name):
        """Return the customfield_XXXXX ID whose name matches target_name."""
        try:
            all_fields = self._get(f"/rest/api/{self._api}/field")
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
            print(f"  ⚠️  Could not fetch field list: {e}")
            return None

    def detect_story_points_field(self):
        field = self.detect_custom_field("Story Points")
        if not field:
            print("  ⚠️  Defaulting story points field to customfield_10016")
            field = "customfield_10016"
        return field

    # ── Board name lookup ──────────────────────────────────────────────────

    def get_board_name(self, board_id):
        """Return the board name for a given board ID, using an in-process cache."""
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
        """Paginate through all JQL results, expanding changelog.
        Cloud uses /rest/api/3/search/jql with nextPageToken cursor pagination.
        Data Center uses /rest/api/2/search with startAt offset pagination.
        """
        issues = []
        if self._is_cloud:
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
        else:
            start_at = 0
            while True:
                data  = self._get(
                    "/rest/api/2/search",
                    params={
                        "jql":        jql,
                        "startAt":    start_at,
                        "maxResults": page_size,
                        "fields":     ",".join(fields),
                        "expand":     "changelog",
                    },
                )
                batch = data.get("issues", [])
                issues.extend(batch)
                total = data.get("total", 0)
                start_at += len(batch)
                print(f"    … fetched {start_at}/{total}", end="\r", flush=True)
                if start_at >= total or not batch:
                    break
                time.sleep(RATE_SLEEP)
        print()
        return issues

    # ── Worklogs ──────────────────────────────────────────────────────────

    def get_worklogs(self, issue_key):
        """Fetch all worklogs for an issue, handling Jira's 20-entry page limit."""
        try:
            data    = self._get(f"/rest/api/{self._api}/issue/{issue_key}/worklog")
            total   = data.get("total", 0)
            wl_list = data.get("worklogs", data.get("values", []))
            start   = len(wl_list)
            while start < total:
                page  = self._get(
                    f"/rest/api/{self._api}/issue/{issue_key}/worklog",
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


def _parse_sprint_str(raw):
    """
    Parse Jira Data Center sprint string into a dict including the board ID
    (rapidViewId).

    Example:
      com.atlassian.greenhopper…Sprint@[id=123,rapidViewId=45,state=CLOSED,
       name=Sprint 1,startDate=2024-01-08T00:00:00.000Z,
       endDate=2024-01-19T00:00:00.000Z]
    """
    if not isinstance(raw, str):
        return None
    m_id     = re.search(r"\bid=(\d+)",              raw)
    m_rvid   = re.search(r"\brapidViewId=(\d+)",     raw)
    m_name   = re.search(r"\bname=([^,\]]+)",        raw)
    m_state  = re.search(r"\bstate=([^,\]]+)",       raw)
    m_start  = re.search(r"\bstartDate=([^,\]]+)",   raw)
    m_end    = re.search(r"\bendDate=([^,\]]+)",     raw)
    if not m_id:
        return None
    return {
        "id":          int(m_id.group(1)),
        "rapidViewId": int(m_rvid.group(1)) if m_rvid else None,
        "name":        m_name.group(1).strip()  if m_name  else None,
        "state":       m_state.group(1).strip() if m_state else None,
        "startDate":   _parse_date_str(m_start.group(1)) if m_start else None,
        "endDate":     _parse_date_str(m_end.group(1))   if m_end   else None,
    }


def extract_sprints(sprint_field_value):
    """
    Normalise the sprint custom field into a list of sprint dicts.
    Handles: None | list of dicts (newer Jira) | list of strings (Jira DC).
    """
    if not sprint_field_value:
        return []
    items = sprint_field_value if isinstance(sprint_field_value, list) else [sprint_field_value]
    result = []
    for item in items:
        if isinstance(item, dict):
            result.append({
                "id":          item.get("id"),
                "rapidViewId": item.get("rapidViewId") or item.get("originBoardId") or item.get("boardId"),
                "name":        item.get("name"),
                "state":       item.get("state"),
                "startDate":   _parse_date_str(item.get("startDate") or item.get("startDateIso")),
                "endDate":     _parse_date_str(item.get("endDate")   or item.get("endDateIso")),
            })
        elif isinstance(item, str):
            parsed = _parse_sprint_str(item)
            if parsed:
                result.append(parsed)
    return result


def parse_assignment_history(issue_data, approved_usernames, approved_display_names):
    """
    Walk the issue changelog and build the full assignment chain.

    Approved check uses both Jira usernames and display names because the
    changelog stores display names in toString/fromString.

    Returns list of dicts for WKTicketAssignments:
      SequenceNumber 1 = developer (first assignee)
      SequenceNumber 2 = QA / reviewer
      SequenceNumber 3+ = subsequent reassignments
    """
    approved = approved_usernames | approved_display_names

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

    # No changelog → fall back to current assignee field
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


def parse_worklogs(worklogs_data, approved_usernames, approved_display_names):
    approved = approved_usernames | approved_display_names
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
    """Sync approved user records into WKUsers."""
    cursor = conn.cursor()
    now    = datetime.now(timezone.utc).replace(tzinfo=None)
    for u in resolved_users:
        cursor.execute(
            "SELECT WKUserId FROM WKUsers WHERE ClientId=%s AND JiraUsername=%s LIMIT 1",
            (client_id, u["username"])
        )
        if cursor.fetchone():
            cursor.execute(
                """UPDATE WKUsers SET DisplayName=%s, EmailAddress=%s,
                   IsApprovedAssignee=1, LastSyncedAt=%s
                   WHERE ClientId=%s AND JiraUsername=%s""",
                (u["displayName"], u["emailAddress"], now, client_id, u["username"])
            )
        else:
            cursor.execute(
                """INSERT INTO WKUsers
                   (ClientId, JiraUsername, DisplayName, EmailAddress,
                    IsApprovedAssignee, LastSyncedAt)
                   VALUES (%s,%s,%s,%s,1,%s)""",
                (client_id, u["username"], u["displayName"], u["emailAddress"], now)
            )
    conn.commit()
    cursor.close()
    print(f"✅ WKUsers synced ({len(resolved_users)} records)")


def upsert_ticket(cursor, client_id, issue_key, fields_dict):
    """Insert or update WKTickets. Returns WKTicketId."""
    cursor.execute(
        "SELECT WKTicketId FROM WKTickets WHERE IssueKey = %s LIMIT 1",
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
            """UPDATE WKTickets SET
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
        """INSERT INTO WKTickets
           (ClientId, IssueKey, IssueType, IssueSummary, CurrentStatus,
            CurrentAssignee, Reporter, StoryPoints, Priority, Labels,
            EpicKey, Resolution, IssueCreatedAt, IssueUpdatedAt, IssueResolvedAt,
            LastIngestedAt)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        common[:1] + (issue_key,) + common[1:],
    )
    return cursor.lastrowid


def upsert_sprints(cursor, wk_ticket_id, sprints):
    for sp in sprints:
        sprint_id = sp.get("id")
        if not sprint_id:
            continue
        cursor.execute(
            "SELECT WKTicketSprintId FROM WKTicketSprints "
            "WHERE WKTicketId=%s AND JiraSprintId=%s LIMIT 1",
            (wk_ticket_id, sprint_id)
        )
        if cursor.fetchone():
            cursor.execute(
                """UPDATE WKTicketSprints
                   SET SprintName=%s, SprintState=%s, SprintStartDate=%s,
                       SprintEndDate=%s, BoardId=%s, BoardName=%s
                   WHERE WKTicketId=%s AND JiraSprintId=%s""",
                (sp.get("name"), sp.get("state"),
                 sp.get("startDate"), sp.get("endDate"),
                 sp.get("boardId"), sp.get("boardName"),
                 wk_ticket_id, sprint_id)
            )
        else:
            cursor.execute(
                """INSERT INTO WKTicketSprints
                   (WKTicketId, JiraSprintId, SprintName, SprintState,
                    SprintStartDate, SprintEndDate, BoardId, BoardName)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
                (wk_ticket_id, sprint_id,
                 sp.get("name"), sp.get("state"),
                 sp.get("startDate"), sp.get("endDate"),
                 sp.get("boardId"), sp.get("boardName"))
            )


def replace_assignments(cursor, wk_ticket_id, issue_key, assignments):
    cursor.execute("DELETE FROM WKTicketAssignments WHERE WKTicketId=%s", (wk_ticket_id,))
    for rec in assignments:
        cursor.execute(
            """INSERT INTO WKTicketAssignments
               (WKTicketId, IssueKey, Assignee, AssignedAt, UnassignedAt,
                SequenceNumber, IsApprovedAssignee, RoleLabel)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
            (wk_ticket_id, issue_key,
             rec["Assignee"], rec["AssignedAt"], rec["UnassignedAt"],
             rec["SequenceNumber"], rec["IsApprovedAssignee"], rec["RoleLabel"])
        )


def replace_worklogs(cursor, wk_ticket_id, issue_key, worklogs):
    cursor.execute("DELETE FROM WKTicketWorkLogs WHERE WKTicketId=%s", (wk_ticket_id,))
    for rec in worklogs:
        cursor.execute(
            """INSERT INTO WKTicketWorkLogs
               (WKTicketId, IssueKey, Author, TimeSpentSeconds, WorkDate,
                Comment, JiraWorkLogId, IsApprovedAssignee)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
            (wk_ticket_id, issue_key,
             rec["Author"], rec["TimeSpentSeconds"], rec["WorkDate"],
             rec["Comment"], rec["JiraWorkLogId"], rec["IsApprovedAssignee"])
        )


def extract_issue_fields(issue, sp_field, sprint_field):
    """Map a raw Jira issue dict to WKTickets column values + sprint list."""
    f          = issue.get("fields") or {}
    assignee   = f.get("assignee")
    reporter   = f.get("reporter")
    labels     = f.get("labels") or []
    epic_key   = f.get("customfield_10014") or f.get("customfield_10008")
    sp_value   = f.get(sp_field)
    sprints    = extract_sprints(f.get(sprint_field))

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
        "_sprints":        sprints,
    }


# ===========================================================================
# Main ingestion
# ===========================================================================

def build_jql(usernames, since_date):
    """JQL using resolved Jira usernames (not display names)."""
    quoted = ", ".join(f'"{u}"' for u in sorted(usernames))
    return (
        f'assignee was in ({quoted}) '
        f'AND updated >= "{since_date}" '
        f'ORDER BY updated DESC'
    )


def ingest(conn, client_id, instance: dict, since_date, full_reload=False):
    """Ingest data from a single WK Jira instance."""
    inst_name              = instance["name"]
    approved_display_names = instance["approved"]
    jira = WKJiraClient(
        instance["url"],
        instance["token"],
        auth_type = instance.get("auth_type", "bearer"),
        email     = instance.get("email", ""),
    )

    # ── Step 1: resolve display names → Jira usernames ────────────────────
    print(f"📡 {inst_name}: resolving {len(approved_display_names)} approved user(s) …")
    resolved_users = jira.resolve_approved_users(approved_display_names)
    upsert_users(conn, client_id, resolved_users)

    usernames         = {u["username"]    for u in resolved_users}
    display_names_set = {u["displayName"] for u in resolved_users} | set(approved_display_names)

    # ── Step 2: detect Jira custom fields ─────────────────────────────────
    print(f"\n🔍 Detecting Jira custom fields …")
    sp_field     = jira.detect_story_points_field()
    sprint_field = jira.detect_custom_field("Sprint") or "customfield_10020"

    # ── Step 3: optional full reload ──────────────────────────────────────
    if full_reload:
        print(f"🗑️  Full reload: clearing WKTickets for ClientId={client_id} …")
        cursor = conn.cursor()
        cursor.execute("DELETE FROM WKTickets WHERE ClientId = %s", (client_id,))
        conn.commit()
        cursor.close()

    # ── Step 4: JQL search by username ────────────────────────────────────
    jql = build_jql(usernames, since_date)
    print(f"\n📋 JQL: {jql}")

    fields_to_fetch = [
        "summary", "issuetype", "assignee", "reporter", "status", "priority",
        "resolution", "resolutiondate", "created", "updated", "labels",
        "timetracking", "customfield_10014", "customfield_10008",
        sp_field, sprint_field,
    ]

    print("\n🔄 Fetching issues from Jira …")
    issues = jira.search_all_issues(jql, fields_to_fetch)
    print(f"✅ {len(issues)} issues retrieved\n")

    # ── Step 5: process each issue ────────────────────────────────────────
    tickets_upserted  = 0
    sprints_upserted  = 0
    assignments_saved = 0
    worklogs_saved    = 0
    boards_seen       = set()
    errors            = 0

    cursor = conn.cursor()

    for idx, issue in enumerate(issues, 1):
        key = issue.get("key", "")
        try:
            extracted = extract_issue_fields(issue, sp_field, sprint_field)
            sprints   = extracted.pop("_sprints", [])

            # Resolve board name for each sprint
            for sp in sprints:
                board_id = sp.get("rapidViewId")
                if board_id:
                    sp["boardId"]   = board_id
                    sp["boardName"] = jira.get_board_name(board_id)
                    boards_seen.add(board_id)
                    time.sleep(RATE_SLEEP)
                else:
                    sp["boardId"]   = None
                    sp["boardName"] = None

            wk_ticket_id = upsert_ticket(cursor, client_id, key, extracted)
            tickets_upserted += 1

            upsert_sprints(cursor, wk_ticket_id, sprints)
            sprints_upserted += len(sprints)

            assignments = parse_assignment_history(issue, usernames, display_names_set)
            replace_assignments(cursor, wk_ticket_id, key, assignments)
            assignments_saved += len(assignments)

            wl_raw   = jira.get_worklogs(key)
            worklogs = parse_worklogs(wl_raw, usernames, display_names_set)
            replace_worklogs(cursor, wk_ticket_id, key, worklogs)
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
    print(f"✅ {inst_name} — Ingestion complete")
    print(f"   Issues processed : {len(issues)}")
    print(f"   Tickets upserted : {tickets_upserted}")
    print(f"   Sprint rows      : {sprints_upserted}")
    print(f"   Boards seen      : {len(boards_seen)}  {sorted(boards_seen)}")
    print(f"   Assignment rows  : {assignments_saved}")
    print(f"   Worklog rows     : {worklogs_saved}")
    print(f"   Errors           : {errors}")
    print("=" * 70)


# ===========================================================================
# Sprint report: print per-sprint, per-user completion summary after ingest
# ===========================================================================

def print_sprint_report(conn, client_id):
    """
    Print a formatted sprint-completion report for the WK client using the
    same carryover + date-based SprintState logic as the
    vw_WKUserSprintMetrics view, but limited to the last 90 days so the output
    stays concise.
    """
    cursor = conn.cursor(dictionary=True)
    try:
        # Use a derived-table approach: DISTINCT inside dedups tickets that
        # appear in multiple WKTicketSprints rows for the same sprint (e.g.
        # same sprint ingested under different board names). SUM in the outer
        # query then counts each ticket's story points exactly once.
        cursor.execute("""
            SELECT
                base.SprintName,
                base.SprintState,
                base.SprintStartDate,
                base.SprintEndDate,
                base.Assignee,
                COUNT(*)                                               AS Assigned,
                SUM(base.IsDone)                                       AS Completed,
                COALESCE(SUM(base.StoryPoints), 0)                     AS SPAssigned,
                COALESCE(SUM(CASE WHEN base.IsDone THEN base.StoryPoints ELSE 0 END), 0)
                                                                       AS SPCompleted
            FROM (
                SELECT DISTINCT
                    wkt.WKTicketId,
                    COALESCE(wkt.StoryPoints, 0)                       AS StoryPoints,
                    CASE WHEN wkt.CurrentStatus
                         IN ('Done','Closed','Resolved','Released')
                         THEN 1 ELSE 0 END                             AS IsDone,
                    wkt.CurrentAssignee                                AS Assignee,
                    wkts.SprintName,
                    CASE
                        WHEN wkts.SprintEndDate IS NOT NULL
                             AND wkts.SprintEndDate < CURDATE()        THEN 'CLOSED'
                        WHEN wkts.SprintStartDate IS NOT NULL
                             AND wkts.SprintStartDate > CURDATE()      THEN 'FUTURE'
                        ELSE 'ACTIVE'
                    END                                                AS SprintState,
                    wkts.SprintStartDate,
                    wkts.SprintEndDate
                FROM WKTickets wkt
                JOIN WKUsers wku
                  ON wku.ClientId           = wkt.ClientId
                 AND wku.DisplayName        = wkt.CurrentAssignee
                 AND wku.IsApprovedAssignee = 1
                JOIN WKTicketSprints wkts ON wkt.WKTicketId = wkts.WKTicketId
                JOIN (
                    SELECT wkts2.WKTicketId, MAX(wkts2.SprintStartDate) AS max_started
                    FROM WKTicketSprints wkts2
                    WHERE wkts2.SprintStartDate IS NOT NULL
                      AND wkts2.SprintStartDate <= CURDATE()
                    GROUP BY wkts2.WKTicketId
                ) lsp
                  ON lsp.WKTicketId      = wkt.WKTicketId
                 AND wkts.SprintStartDate = lsp.max_started
                WHERE wkt.ClientId          = %s
                  AND wkts.SprintStartDate IS NOT NULL
                  AND wkts.SprintStartDate >= DATE_SUB(CURDATE(), INTERVAL 90 DAY)
            ) base
            GROUP BY
                base.SprintName, base.SprintState,
                base.SprintStartDate, base.SprintEndDate,
                base.Assignee
            ORDER BY base.SprintStartDate DESC, base.SprintName, base.Assignee
        """, (client_id,))
        rows = cursor.fetchall()
    finally:
        cursor.close()

    if not rows:
        print("\n📊 Sprint Report: no sprint data in the last 90 days.")
        return

    # Group by sprint
    from collections import OrderedDict
    sprints = OrderedDict()
    for r in rows:
        key = (r["SprintName"], r["SprintStartDate"], r["SprintEndDate"], r["SprintState"])
        sprints.setdefault(key, []).append(r)

    rag_icon = {"Green": "🟢", "Amber": "🟡", "Red": "🔴", "N/A": "⬜"}

    print()
    print("=" * 90)
    print("📊 WK Sprint Report (last 90 days)")
    print("=" * 90)

    for (sprint_name, start_dt, end_dt, state), members in sprints.items():
        start_str = start_dt.strftime("%Y-%m-%d") if start_dt else "—"
        end_str   = end_dt.strftime("%Y-%m-%d")   if end_dt   else "—"
        print(f"\n  Sprint : {sprint_name}")
        print(f"  Period : {start_str} → {end_str}   [{state}]")
        print(f"  {'Assignee':<28}  {'Assigned':>8}  {'Done':>6}  {'Compl%':>7}  {'SP Asgn':>8}  {'SP Done':>8}  RAG")
        print(f"  {'-'*28}  {'-'*8}  {'-'*6}  {'-'*7}  {'-'*8}  {'-'*8}  ---")

        tot_assigned = tot_completed = tot_sp_assigned = tot_sp_completed = 0
        for m in members:
            assigned    = m["Assigned"]
            completed   = m["Completed"]
            sp_assigned = float(m["SPAssigned"])
            sp_done     = float(m["SPCompleted"])
            pct         = (completed / assigned * 100) if assigned else 0
            if assigned == 0:
                rag = "N/A"
            elif pct >= 80:
                rag = "Green"
            elif pct >= 50:
                rag = "Amber"
            else:
                rag = "Red"
            icon = rag_icon.get(rag, "")
            print(f"  {m['Assignee']:<28}  {assigned:>8}  {completed:>6}  {pct:>6.1f}%  "
                  f"{sp_assigned:>8.1f}  {sp_done:>8.1f}  {icon} {rag}")
            tot_assigned    += assigned
            tot_completed   += completed
            tot_sp_assigned += sp_assigned
            tot_sp_completed += sp_done

        # Sprint totals row
        tot_pct = (tot_completed / tot_assigned * 100) if tot_assigned else 0
        if tot_assigned == 0:
            tot_rag = "N/A"
        elif tot_pct >= 80:
            tot_rag = "Green"
        elif tot_pct >= 50:
            tot_rag = "Amber"
        else:
            tot_rag = "Red"
        tot_icon = rag_icon.get(tot_rag, "")
        print(f"  {'TOTAL':<28}  {tot_assigned:>8}  {tot_completed:>6}  {tot_pct:>6.1f}%  "
              f"{tot_sp_assigned:>8.1f}  {tot_sp_completed:>8.1f}  {tot_icon} {tot_rag}")

    print()
    print("=" * 90)


# ===========================================================================
# Jira-table sync: forward-sync WK data into JiraSprints / JiraIssues
# ===========================================================================

def sync_jira_tables(conn, client_id):
    """
    Keep JiraSprints and JiraIssues aligned with the freshly ingested
    WKTickets/WKTicketSprints data so the dashboard sees current sprint states
    and ticket statuses without depending on any external sync pipeline.

    Steps
    -----
    1. Upsert each (sprint × board) into JiraSprints, resolving conflicting
       SprintState values with priority 'active' > 'closed' > 'future' and
       normalising to lowercase to match the dashboard filter.
    2. Bulk-update IssueStatus/IssueStoryPoints/IssueAssignee for every
       IssueKey that already has a row in JiraIssues.
    3. Insert missing (IssueKey × JiraSprintId) rows so Sprint 3 tickets
       (and future sprints) become visible in the dashboard.
    """
    cursor = conn.cursor(dictionary=True)
    sprints_updated = sprints_inserted = issues_updated = issues_inserted = past_sprints_closed = 0

    try:
        # ── 0. Ensure all boards from WKTicketSprints exist in JiraBoards ───
        # Insert missing board rows so the sprint sync can find them.
        boards_inserted = 0
        cursor.execute("""
            SELECT DISTINCT BoardId, BoardName FROM WKTicketSprints
            WHERE BoardName IS NOT NULL
        """)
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
        if boards_inserted > 0:
            print(f"  📌 {boards_inserted} boards inserted into JiraBoards")

        # ── 1. Sync JiraSprints ──────────────────────────────────────────────
        # Group by (JiraSprintId, JiraBoardId) so each (sprint × board) pair
        # is processed exactly once. Resolve mixed SprintState: active wins.
        cursor.execute("""
            SELECT
                CAST(wkts.JiraSprintId AS CHAR)         AS sprint_id_str,
                MAX(wkts.SprintName)                     AS sprint_name,
                -- Date-aware state resolution:
                -- If the sprint end date has passed it is definitively closed,
                -- regardless of any stale 'ACTIVE' rows from earlier ingestions.
                -- If the sprint hasn't started yet it is future.
                -- Otherwise trust the Jira-reported state (active wins).
                CASE
                    WHEN MAX(wkts.SprintEndDate) IS NOT NULL
                         AND MAX(wkts.SprintEndDate) < CURDATE()          THEN 'closed'
                    WHEN MIN(wkts.SprintStartDate) IS NOT NULL
                         AND MIN(wkts.SprintStartDate) > CURDATE()        THEN 'future'
                    WHEN SUM(UPPER(wkts.SprintState) = 'ACTIVE') > 0     THEN 'active'
                    WHEN SUM(UPPER(wkts.SprintState) = 'CLOSED') > 0     THEN 'closed'
                    ELSE 'future'
                END                                      AS sprint_state,
                MAX(wkts.SprintStartDate)                AS sprint_start,
                MAX(wkts.SprintEndDate)                  AS sprint_end,
                jb.JiraBoardId                           AS jira_board_id
            FROM WKTicketSprints wkts
            JOIN WKTickets wkt ON wkts.WKTicketId = wkt.WKTicketId
            JOIN JiraBoards jb
              ON jb.ClientId = wkt.ClientId AND jb.BoardName = wkts.BoardName
            WHERE wkt.ClientId = %s
              AND wkts.JiraSprintId IS NOT NULL
              AND wkts.BoardName    IS NOT NULL
            GROUP BY CAST(wkts.JiraSprintId AS CHAR), jb.JiraBoardId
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
        cursor.execute("""
            UPDATE JiraIssues ji
              JOIN WKTickets wkt ON ji.IssueKey = wkt.IssueKey
               SET ji.IssueStatus      = wkt.CurrentStatus,
                   ji.IssueStoryPoints = wkt.StoryPoints,
                   ji.IssueAssignee    = wkt.CurrentAssignee
             WHERE wkt.ClientId = %s
        """, (client_id,))
        issues_updated = cursor.rowcount
        conn.commit()

        # ── 3. Insert missing (IssueKey × JiraSprintId) rows ────────────────
        # A single query finds every WKTicket × WKTicketSprint pair that
        # has no corresponding JiraIssues row, joining via the now-synced
        # JiraSprints table so newly inserted sprints are covered too.
        cursor.execute("""
            SELECT DISTINCT
                wkt.IssueKey,
                wkt.IssueType,
                wkt.CurrentStatus,
                wkt.StoryPoints,
                wkt.Priority,
                wkt.CurrentAssignee,
                js.JiraSprintId  AS jira_sprint_pk
            FROM WKTickets wkt
            JOIN WKTicketSprints wkts ON wkt.WKTicketId = wkts.WKTicketId
            JOIN JiraBoards jb
              ON jb.ClientId = wkt.ClientId AND jb.BoardName = wkts.BoardName
            JOIN JiraSprints js
              ON js.SprintId    = CAST(wkts.JiraSprintId AS CHAR)
             AND js.JiraBoardId = jb.JiraBoardId
            LEFT JOIN JiraIssues ji
              ON ji.IssueKey     = wkt.IssueKey
             AND ji.JiraSprintId = js.JiraSprintId
            WHERE wkt.ClientId      = %s
              AND wkts.JiraSprintId IS NOT NULL
              AND wkts.BoardName    IS NOT NULL
              AND ji.JiraIssueId    IS NULL
        """, (client_id,))
        missing = cursor.fetchall()

        for row in missing:
            cursor.execute("""
                INSERT INTO JiraIssues
                    (JiraSprintId, IssueKey, IssueType, IssueStatus,
                     IssueStoryPoints, IssuePriority, IssueAssignee)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
            """, (row["jira_sprint_pk"], row["IssueKey"],
                  row["IssueType"],      row["CurrentStatus"],
                  row["StoryPoints"],    row["Priority"],
                  row["CurrentAssignee"]))
            issues_inserted += 1

        conn.commit()

        # ── 4. Date-based cleanup for ALL boards ─────────────────────────────
        # Some JiraSprints rows (especially from secondary boards not tracked
        # in WKTicketSprints) may still carry a stale 'active' state after the
        # sprint's end date has passed.  Fix them unconditionally by date.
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

        # ── 5. Sync worklogs into normalized JiraIssueWorkLog ───────────────
        # Dashboard's effort_logging_rate Process metric reads this table;
        # WKTicketWorkLogs alone is never consulted by the dashboard.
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
            SELECT wkwl.IssueKey, wkwl.Author, wkwl.TimeSpentSeconds,
                   wkwl.WorkDate, wkwl.Comment, wkwl.JiraWorkLogId
            FROM WKTicketWorkLogs wkwl
            JOIN WKTickets wkt ON wkwl.WKTicketId = wkt.WKTicketId
            WHERE wkt.ClientId = %s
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
    print(f"✅ JiraSprints/JiraIssues sync complete")
    print(f"   Past sprints auto-closed: {past_sprints_closed}")
    print(f"   Sprints updated  : {sprints_updated}")
    print(f"   Sprints inserted : {sprints_inserted}")
    print(f"   Issues updated   : {issues_updated}")
    print(f"   Issues inserted  : {issues_inserted}")
    print(f"   Worklogs synced  : {worklogs_synced}")
    print(f"{'='*70}")


# ===========================================================================
# Entry point
# ===========================================================================

if __name__ == "__main__":
    config = configparser.ConfigParser()
    config.read(CONFIG_PATH)

    full_reload    = "--full-reload" in sys.argv
    explicit_since = None          # set only when --since is given on CLI
    since_date     = MIN_DATE
    i = 1
    while i < len(sys.argv):
        if sys.argv[i] == "--since" and i + 1 < len(sys.argv):
            explicit_since = sys.argv[i + 1]
            since_date     = explicit_since
            i += 2
        else:
            i += 1

    if not full_reload:
        try:
            conn_tmp = get_db_conn(config)
            last     = get_last_ingested_at(conn_tmp)
            conn_tmp.close()
            if last:
                candidate = (datetime.fromisoformat(str(last)) - timedelta(days=30)).strftime("%Y-%m-%d")
                if explicit_since:
                    # Honour the caller's date; auto-detection only fills in
                    # when no explicit date was given.
                    since_date = explicit_since
                else:
                    since_date = max(MIN_DATE, candidate)
                print(f"ℹ️  Incremental mode: fetching updates since {since_date}")
            else:
                print(f"ℹ️  No prior ingest found. Using: {since_date}")
        except Exception:
            pass

    instances = get_wk_instances(config)
    if not instances:
        print("❌ No Jira instances found in config [wk]. Nothing to ingest.")
        sys.exit(1)

    all_approved = [n for inst in instances for n in inst["approved"]]
    print(f"🔗 WK Jira instances  : {len(instances)}")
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
        client_id = lookup_client_id(conn, config, "WK")
        print(f"✅ WK client ID from registry: {client_id}")
    except ValueError as e:
        print(f"❌ {e}")
        conn.close()
        sys.exit(1)

    # Pre-compute per-instance since_date.
    # Instances with no prior data always start from MIN_DATE regardless of
    # the global incremental cut-off, so their full history is captured.
    def _instance_since(inst_approved_names: list) -> str:
        """
        Return the since-date for this instance.
        If --since was given explicitly on the CLI, that date is always used.
        Otherwise uses MAX(WKTickets.LastIngestedAt) minus a 30-day buffer,
        falling back to MIN_DATE when no prior data exists.
        """
        if full_reload or not inst_approved_names:
            return MIN_DATE
        if explicit_since:
            return explicit_since   # caller override wins
        cursor = conn.cursor()
        ph = ",".join(["%s"] * len(inst_approved_names))
        try:
            cursor.execute(
                f"SELECT MAX(wkt.LastIngestedAt) "
                f"FROM WKTickets wkt "
                f"JOIN WKTicketAssignments wka ON wkt.WKTicketId = wka.WKTicketId "
                f"WHERE wka.IsApprovedAssignee = 1 AND wka.Assignee IN ({ph})",
                tuple(inst_approved_names),
            )
            row = cursor.fetchone()
        except Exception:
            row = None
        finally:
            cursor.close()
        raw = next(iter(row), None) if row else None
        if raw:
            last = datetime.fromisoformat(str(raw)) - timedelta(days=30)
            return max(MIN_DATE, last.strftime("%Y-%m-%d"))
        return MIN_DATE   # no prior data → full history

    # Process each instance; full_reload clears data only before the first one
    for idx, inst in enumerate(instances):
        print(f"\n{'='*70}")
        print(f"🔄 Instance {inst['index']}: {inst['name']}  ({inst['url']})")
        if not inst["approved"]:
            print("  ⚠️  No approved assignees — skipping.")
            continue
        inst_since = _instance_since(inst["approved"])
        print(f"   Since date: {inst_since}")
        try:
            ingest(conn, client_id, inst, inst_since,
                   full_reload=(full_reload and idx == 0))
        except KeyboardInterrupt:
            print("\n⚠️  Interrupted by user")
            break
        except Exception as e:
            print(f"❌ Ingestion error for {inst['name']}: {e}")
            conn.rollback()

    # Forward-sync fresh WK data into JiraSprints/JiraIssues so the dashboard
    # sees current sprint states and ticket statuses immediately.
    try:
        sync_jira_tables(conn, client_id)
    except Exception as e:
        print(f"⚠️  JiraSprints/JiraIssues sync skipped due to error: {e}")

    try:
        print_sprint_report(conn, client_id)
    except Exception as e:
        print(f"⚠️  Sprint report skipped: {e}")

    conn.close()
