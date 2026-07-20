"""
ldi_user_ingestion.py
---------------------
User-centric ingestion of LDI (Learners Digest — Atlassian Cloud) Jira tickets.

Auth: OAuth 2.0 (3LO) — access token obtained from refresh token stored in
config.ini.  Run jira/ldi_oauth_setup.py once to populate the refresh token.

Tables written:
  LDIUsers             — approved assignees with resolved accountIds
  LDITickets           — one row per Jira issue
  LDITicketSprints     — sprint + board membership per ticket
  LDITicketAssignments — full assignment chain (seq 1=Dev, 2=QA, …)
  LDITicketWorkLogs    — raw worklog entries
  vw_LDIUserSprintMetrics — per-user sprint completion view

Usage:
  python jira/ldi_user_ingestion.py                     # incremental
  python jira/ldi_user_ingestion.py --full-reload        # wipe and re-ingest
  python jira/ldi_user_ingestion.py --since 2025-01-01  # custom start date
"""

import configparser
import json
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import mysql.connector
import requests

CONFIG_PATH = Path(__file__).parent.parent / "config" / "config.ini"
MIN_DATE    = "2024-01-01"
RATE_SLEEP  = 0.1

TOKEN_URL     = "https://auth.atlassian.com/oauth/token"
RESOURCES_URL = "https://api.atlassian.com/oauth/token/accessible-resources"

# ===========================================================================
# DDL
# ===========================================================================

_DDL_TABLES = [
    """
    CREATE TABLE IF NOT EXISTS LDIUsers (
        LDIUserId          INT          NOT NULL PRIMARY KEY AUTO_INCREMENT,
        ClientId           INT          NOT NULL,
        AccountId          VARCHAR(255) NOT NULL,
        DisplayName        VARCHAR(255),
        EmailAddress       VARCHAR(255),
        IsApprovedAssignee TINYINT(1)   NOT NULL DEFAULT 1,
        LastSyncedAt       DATETIME,
        UNIQUE KEY uq_ldiu_account (ClientId, AccountId),
        INDEX idx_ldiu_display (DisplayName)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS LDITickets (
        LDITicketId       INT            NOT NULL PRIMARY KEY AUTO_INCREMENT,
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
        UNIQUE KEY uq_ldit_key  (IssueKey),
        INDEX idx_ldit_client   (ClientId),
        INDEX idx_ldit_status   (CurrentStatus),
        INDEX idx_ldit_assignee (CurrentAssignee),
        INDEX idx_ldit_updated  (IssueUpdatedAt)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS LDITicketSprints (
        LDITicketSprintId INT          NOT NULL PRIMARY KEY AUTO_INCREMENT,
        LDITicketId       INT          NOT NULL,
        JiraSprintId      BIGINT,
        SprintName        VARCHAR(200),
        SprintState       VARCHAR(50),
        SprintStartDate   DATE,
        SprintEndDate     DATE,
        BoardId           BIGINT,
        BoardName         VARCHAR(200),
        UNIQUE KEY uq_ldits (LDITicketId, JiraSprintId),
        INDEX idx_ldits_ticket (LDITicketId),
        INDEX idx_ldits_sprint (JiraSprintId),
        INDEX idx_ldits_start  (SprintStartDate),
        CONSTRAINT fk_ldits_ticket FOREIGN KEY (LDITicketId)
            REFERENCES LDITickets(LDITicketId) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS LDITicketAssignments (
        LDIAssignmentId    INT          NOT NULL PRIMARY KEY AUTO_INCREMENT,
        LDITicketId        INT          NOT NULL,
        IssueKey           VARCHAR(50)  NOT NULL,
        Assignee           VARCHAR(255) NOT NULL,
        AssignedAt         DATETIME,
        UnassignedAt       DATETIME,
        SequenceNumber     INT          NOT NULL DEFAULT 1,
        IsApprovedAssignee TINYINT(1)   NOT NULL DEFAULT 0,
        RoleLabel          VARCHAR(20),
        INDEX idx_ldita_ticket   (LDITicketId),
        INDEX idx_ldita_assignee (Assignee),
        CONSTRAINT fk_ldita_ticket FOREIGN KEY (LDITicketId)
            REFERENCES LDITickets(LDITicketId) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS LDITicketWorkLogs (
        LDIWorkLogId        INT          NOT NULL PRIMARY KEY AUTO_INCREMENT,
        LDITicketId         INT          NOT NULL,
        IssueKey            VARCHAR(50)  NOT NULL,
        Author              VARCHAR(255) NOT NULL,
        TimeSpentSeconds    INT          DEFAULT 0,
        WorkDate            DATETIME,
        Comment             TEXT,
        JiraWorkLogId       VARCHAR(50),
        IsApprovedAssignee  TINYINT(1)   NOT NULL DEFAULT 0,
        UNIQUE KEY uq_ldiwl_jira (LDITicketId, JiraWorkLogId),
        INDEX idx_ldiwl_ticket (LDITicketId),
        INDEX idx_ldiwl_author (Author),
        INDEX idx_ldiwl_date   (WorkDate),
        CONSTRAINT fk_ldiwl_ticket FOREIGN KEY (LDITicketId)
            REFERENCES LDITickets(LDITicketId) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
]

_DDL_VIEWS = [
    """
    CREATE OR REPLACE VIEW vw_LDIUserSprintMetrics AS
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
            ldit.LDITicketId,
            ldiu.DisplayName                                         AS Assignee,
            COALESCE(ldit.StoryPoints, 0)                            AS StoryPoints,
            CASE WHEN ldit.CurrentStatus
                 IN ('Done','Closed','Resolved','Released')
                 THEN 1 ELSE 0 END                                   AS IsDone,
            ldits.SprintName,
            CASE
                WHEN ldits.SprintEndDate IS NOT NULL
                     AND ldits.SprintEndDate < CURDATE()             THEN 'CLOSED'
                WHEN ldits.SprintStartDate IS NOT NULL
                     AND ldits.SprintStartDate > CURDATE()           THEN 'FUTURE'
                ELSE 'ACTIVE'
            END                                                      AS SprintState,
            ldits.SprintStartDate,
            ldits.SprintEndDate
        FROM LDITickets ldit
        JOIN LDIUsers ldiu
          ON ldiu.ClientId           = ldit.ClientId
         AND ldiu.DisplayName        = ldit.CurrentAssignee
         AND ldiu.IsApprovedAssignee = 1
        JOIN LDITicketSprints ldits ON ldit.LDITicketId = ldits.LDITicketId
        JOIN (
            SELECT ldits2.LDITicketId, MAX(ldits2.SprintStartDate) AS max_started
            FROM LDITicketSprints ldits2
            WHERE ldits2.SprintStartDate IS NOT NULL
              AND ldits2.SprintStartDate <= CURDATE()
            GROUP BY ldits2.LDITicketId
        ) lsp ON lsp.LDITicketId      = ldit.LDITicketId
             AND ldits.SprintStartDate = lsp.max_started
        WHERE ldits.SprintStartDate IS NOT NULL
          AND ldit.IssueType != 'Sub-task'
    ) base
    GROUP BY
        base.Assignee, base.SprintName, base.SprintState,
        base.SprintStartDate, base.SprintEndDate
    ORDER BY base.SprintStartDate DESC, base.SprintName, base.Assignee
    """,
]

# ===========================================================================
# DB helpers
# ===========================================================================

def get_db_conn(cfg):
    return mysql.connector.connect(
        host     = cfg.get("db", "DB_SERVER"),
        database = cfg.get("db", "DB_DATABASE"),
        user     = cfg.get("db", "DB_USERNAME"),
        password = cfg.get("db", "DB_PASSWORD"),
        port     = cfg.getint("db", "DB_PORT", fallback=3306),
        connection_timeout = cfg.getint("db", "DB_CONNECTION_TIMEOUT", fallback=30),
    )


def lookup_client_id(conn, cfg, name):
    db    = cfg.get("client_registry", "DB_NAME")
    table = cfg.get("client_registry", "TABLE_NAME")
    ncol  = cfg.get("client_registry", "NAME_COL")
    icol  = cfg.get("client_registry", "ID_COL")
    cur   = conn.cursor()
    cur.execute(f"SELECT `{icol}` FROM `{db}`.`{table}` WHERE `{ncol}`=%s LIMIT 1", (name,))
    row = cur.fetchone()
    cur.close()
    if not row:
        raise ValueError(f"Client '{name}' not found in registry.")
    return row[0]


def _add_column_if_missing(cursor, db_name, table, column, col_def):
    cursor.execute(
        "SELECT COUNT(*) FROM information_schema.COLUMNS "
        "WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s AND COLUMN_NAME=%s",
        (db_name, table, column)
    )
    if cursor.fetchone()[0] == 0:
        cursor.execute(f"ALTER TABLE `{table}` ADD COLUMN `{column}` {col_def}")
        print(f"  ✅ Added column {table}.{column}")


def ensure_tables(conn):
    cursor = conn.cursor()
    for ddl in _DDL_TABLES:
        cursor.execute(ddl)
    for ddl in _DDL_VIEWS:
        cursor.execute(ddl)
    conn.commit()
    cursor.close()
    print("✅ LDI tables and views are ready.")


def get_last_ingested_at(conn):
    cursor = conn.cursor()
    cursor.execute("SELECT MAX(LastIngestedAt) FROM LDITickets")
    row = cursor.fetchone()
    cursor.close()
    return row[0] if row and row[0] else None


# ===========================================================================
# OAuth 2.0 client
# ===========================================================================

class LDIJiraClient:
    """
    Atlassian Cloud Jira client using OAuth 2.0 Bearer tokens.
    Refresh token is read from config; access token is fetched on init
    and refreshed automatically on 401.
    """

    def __init__(self, instance_url: str, client_id: str, client_secret: str,
                 refresh_token: str, cfg: configparser.ConfigParser, timeout=30):
        self.instance_url  = instance_url.rstrip("/")
        self.client_id     = client_id
        self.client_secret = client_secret
        self.refresh_token = refresh_token
        self.cfg           = cfg
        self.timeout       = timeout
        self._board_cache: dict = {}
        self._access_token: str = ""
        self._cloud_id: str     = ""
        self._base_url: str     = ""   # https://api.atlassian.com/ex/jira/{cloud_id}

        self._refresh_access_token()
        self._discover_cloud_id()

    # ── Token management ─────────────────────────────────────────────────────

    def _refresh_access_token(self):
        resp = requests.post(TOKEN_URL, json={
            "grant_type":    "refresh_token",
            "client_id":     self.client_id,
            "client_secret": self.client_secret,
            "refresh_token": self.refresh_token,
        }, timeout=15)
        if not resp.ok:
            raise ConnectionError(
                f"❌ OAuth token refresh failed: {resp.status_code} {resp.text[:200]}\n"
                "   Re-run jira/ldi_oauth_setup.py to re-authorize."
            )
        data = resp.json()
        self._access_token = data["access_token"]
        # Atlassian sometimes rotates refresh tokens — persist the latest
        new_refresh = data.get("refresh_token")
        if new_refresh and new_refresh != self.refresh_token:
            self.refresh_token = new_refresh
            self.cfg.set("ldi", "JIRA_OAUTH_REFRESH_TOKEN_1", new_refresh)
            with open(CONFIG_PATH, "w") as f:
                self.cfg.write(f)
        print("✅ OAuth access token obtained.")

    def _discover_cloud_id(self):
        resp = requests.get(
            RESOURCES_URL,
            headers={"Authorization": f"Bearer {self._access_token}",
                     "Accept": "application/json"},
            timeout=10,
        )
        if not resp.ok:
            raise ConnectionError(f"❌ Could not fetch accessible resources: {resp.text}")
        sites = resp.json()
        # Match by instance URL
        host = self.instance_url.replace("https://", "").replace("http://", "")
        for site in sites:
            site_url = site.get("url", "").replace("https://", "")
            if host in site_url or site_url in host:
                self._cloud_id = site["id"]
                self._base_url = f"https://api.atlassian.com/ex/jira/{self._cloud_id}"
                print(f"✅ Cloud site matched: [{self._cloud_id}] {site.get('name')} — {site.get('url')}")
                return
        # Fallback: first site
        if sites:
            self._cloud_id = sites[0]["id"]
            self._base_url = f"https://api.atlassian.com/ex/jira/{self._cloud_id}"
            print(f"⚠️  Could not match instance URL — using first site: {sites[0].get('name')}")
            return
        raise ConnectionError("❌ No accessible Jira Cloud sites found for this OAuth token.")

    def _headers(self):
        return {"Authorization": f"Bearer {self._access_token}",
                "Accept": "application/json",
                "Content-Type": "application/json"}

    def _get(self, path, params=None, retry=True):
        url  = f"{self._base_url}{path}"
        resp = requests.get(url, headers=self._headers(), params=params, timeout=self.timeout)
        if resp.status_code == 401 and retry:
            self._refresh_access_token()
            return self._get(path, params, retry=False)
        if not resp.ok:
            raise ConnectionError(f"❌ HTTP {resp.status_code} from {url}: {resp.text[:300]}")
        if "application/json" not in resp.headers.get("Content-Type", ""):
            raise ConnectionError(f"❌ Expected JSON from {url}")
        return resp.json()

    # ── User resolution ───────────────────────────────────────────────────────

    def find_user(self, display_name):
        try:
            results = self._get("/rest/api/3/user/search",
                                params={"query": display_name, "maxResults": 10})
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
        resolved = []
        for name in display_names:
            print(f"  🔍 Resolving: {name}")
            user = self.find_user(name)
            if user:
                aid = user.get("accountId", name)
                resolved.append({
                    "originalName": name,
                    "accountId":    aid,
                    "displayName":  user.get("displayName", name),
                    "emailAddress": user.get("emailAddress", ""),
                })
                print(f"     ✅ {name} → accountId: {aid}  ({user.get('displayName','')})")
            else:
                resolved.append({
                    "originalName": name,
                    "accountId":    name,
                    "displayName":  name,
                    "emailAddress": "",
                })
                print(f"     ⚠️  Not found — using display name as fallback: '{name}'")
            time.sleep(RATE_SLEEP)
        return resolved

    # ── Field discovery ───────────────────────────────────────────────────────

    def detect_custom_field(self, target_name):
        try:
            fields = self._get("/rest/api/2/field")
            exact = prefix = None
            for f in fields:
                name = (f.get("name") or "").strip()
                fid  = f.get("id", "")
                if not fid.startswith("customfield_"):
                    continue
                if name == target_name:
                    exact = fid; break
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

    # ── Board name ────────────────────────────────────────────────────────────

    def get_board_name(self, board_id):
        if board_id is None:
            return None
        if board_id in self._board_cache:
            return self._board_cache[board_id]
        try:
            data = self._get(f"/rest/agile/1.0/board/{board_id}")
            name = data.get("name") or None
        except Exception:
            name = None
        # Keep any previously inferred name from the DB rather than overwriting with "Board N"
        self._board_cache[board_id] = name or f"Board {board_id}"
        return self._board_cache[board_id]

    def register_board_name_from_sprint(self, board_id, sprint_name: str):
        """Infer board name from sprint name prefix when the API is unavailable."""
        import re as _re
        if board_id is None or board_id in self._board_cache:
            return
        m = _re.match(r'^([A-Za-z0-9&/_\- ]+?)\s*(Sprint|Scrum|\d{4})', sprint_name or "", _re.I)
        prefix = m.group(1).strip(" -_") if m else None
        if prefix:
            self._board_cache[board_id] = prefix

    # ── JQL search ────────────────────────────────────────────────────────────

    def search_all_issues(self, jql, fields, page_size=100):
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
            fetched    = len(issues)
            total      = data.get("total", fetched)
            if total and total > fetched:
                print(f"    … fetched {fetched}/{total}", end="\r", flush=True)
            else:
                print(f"    … fetched {fetched}", end="\r", flush=True)
            if not next_token or not batch:
                break
            time.sleep(RATE_SLEEP)
        print()
        return issues

    def get_worklogs(self, issue_key):
        try:
            data = self._get(f"/rest/api/3/issue/{issue_key}/worklog")
            return data.get("worklogs", [])
        except Exception:
            return []


# ===========================================================================
# Field extraction helpers (same logic as tp_user_ingestion.py)
# ===========================================================================

def _parse_dt(raw):
    if not raw:
        return None
    try:
        s = str(raw).replace("Z", "+00:00")
        return datetime.fromisoformat(s).replace(tzinfo=None)
    except Exception:
        return None


def extract_sprints(sprint_field_value, jira_client):
    result = []
    if not sprint_field_value:
        return result
    items = sprint_field_value if isinstance(sprint_field_value, list) else [sprint_field_value]
    for sp in items:
        if not isinstance(sp, dict):
            continue
        board_id    = sp.get("originBoardId") or sp.get("boardId")
        sprint_name = sp.get("name")
        if board_id:
            jira_client.register_board_name_from_sprint(board_id, sprint_name)
        result.append({
            "sprintId":   sp.get("id"),
            "sprintName": sprint_name,
            "state":      (sp.get("state") or "").lower(),
            "startDate":  _parse_dt(sp.get("startDate")),
            "endDate":    _parse_dt(sp.get("endDate")),
            "boardId":    board_id,
            "boardName":  jira_client.get_board_name(board_id) if board_id else None,
        })
    return result


def extract_issue_fields(issue, sp_field, sprint_field, jira_client):
    f        = issue.get("fields") or {}
    assignee = f.get("assignee")
    reporter = f.get("reporter")
    labels   = f.get("labels") or []
    sp_value = f.get(sp_field)
    epic_key = f.get("customfield_10014") or f.get("customfield_10008")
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


def parse_assignment_history(issue_data, approved_display_names):
    approved  = set(approved_display_names)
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
        fields   = issue_data.get("fields") or {}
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


def _extract_comment(raw):
    if not raw:
        return None
    if isinstance(raw, str):
        return raw[:1000] or None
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
        name   = (author.get("displayName") or "Unknown").strip()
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
    cursor = conn.cursor()
    now    = datetime.now(timezone.utc).replace(tzinfo=None)
    for u in resolved_users:
        cursor.execute(
            """INSERT INTO LDIUsers
               (ClientId, AccountId, DisplayName, EmailAddress, IsApprovedAssignee, LastSyncedAt)
               VALUES (%s,%s,%s,%s,1,%s)
               ON DUPLICATE KEY UPDATE
                 DisplayName=%s, EmailAddress=%s, IsApprovedAssignee=1, LastSyncedAt=%s""",
            (client_id, u["accountId"], u["displayName"], u["emailAddress"], now,
             u["displayName"], u["emailAddress"], now)
        )
    conn.commit()
    cursor.close()
    print(f"✅ LDIUsers synced ({len(resolved_users)} records)")


def upsert_ticket(cursor, client_id, key, fields):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    cursor.execute("SELECT LDITicketId FROM LDITickets WHERE IssueKey=%s LIMIT 1", (key,))
    row = cursor.fetchone()
    if row:
        cursor.execute(
            """UPDATE LDITickets SET IssueType=%s, IssueSummary=%s, CurrentStatus=%s,
               CurrentAssignee=%s, Reporter=%s, StoryPoints=%s, Priority=%s,
               Labels=%s, EpicKey=%s, Resolution=%s, IssueCreatedAt=%s,
               IssueUpdatedAt=%s, IssueResolvedAt=%s, LastIngestedAt=%s
               WHERE IssueKey=%s""",
            (fields["IssueType"], fields["IssueSummary"], fields["CurrentStatus"],
             fields["CurrentAssignee"], fields["Reporter"], fields["StoryPoints"],
             fields["Priority"], fields["Labels"], fields["EpicKey"],
             fields["Resolution"], fields["IssueCreatedAt"], fields["IssueUpdatedAt"],
             fields["IssueResolvedAt"], now, key)
        )
        return row[0]
    else:
        cursor.execute(
            """INSERT INTO LDITickets
               (ClientId, IssueKey, IssueType, IssueSummary, CurrentStatus,
                CurrentAssignee, Reporter, StoryPoints, Priority, Labels,
                EpicKey, Resolution, IssueCreatedAt, IssueUpdatedAt,
                IssueResolvedAt, LastIngestedAt)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (client_id, key, fields["IssueType"], fields["IssueSummary"],
             fields["CurrentStatus"], fields["CurrentAssignee"], fields["Reporter"],
             fields["StoryPoints"], fields["Priority"], fields["Labels"],
             fields["EpicKey"], fields["Resolution"], fields["IssueCreatedAt"],
             fields["IssueUpdatedAt"], fields["IssueResolvedAt"], now)
        )
        return cursor.lastrowid


def upsert_sprint_rows(cursor, ticket_id, sprints):
    count = 0
    for sp in sprints:
        if not sp.get("sprintId"):
            continue
        start_dt = sp["startDate"]
        end_dt   = sp["endDate"]
        cursor.execute(
            "SELECT LDITicketSprintId FROM LDITicketSprints "
            "WHERE LDITicketId=%s AND JiraSprintId=%s LIMIT 1",
            (ticket_id, sp["sprintId"])
        )
        if cursor.fetchone():
            cursor.execute(
                """UPDATE LDITicketSprints
                   SET SprintName=%s, SprintState=%s, SprintStartDate=%s,
                       SprintEndDate=%s, BoardId=%s, BoardName=%s
                   WHERE LDITicketId=%s AND JiraSprintId=%s""",
                (sp["sprintName"], sp["state"],
                 start_dt.date() if start_dt else None,
                 end_dt.date()   if end_dt   else None,
                 sp["boardId"], sp["boardName"],
                 ticket_id, sp["sprintId"])
            )
        else:
            cursor.execute(
                """INSERT INTO LDITicketSprints
                   (LDITicketId, JiraSprintId, SprintName, SprintState,
                    SprintStartDate, SprintEndDate, BoardId, BoardName)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
                (ticket_id, sp["sprintId"], sp["sprintName"], sp["state"],
                 start_dt.date() if start_dt else None,
                 end_dt.date()   if end_dt   else None,
                 sp["boardId"], sp["boardName"])
            )
        count += 1
    return count


def upsert_assignments(cursor, ticket_id, key, chain):
    cursor.execute("DELETE FROM LDITicketAssignments WHERE LDITicketId=%s", (ticket_id,))
    for a in chain:
        cursor.execute(
            """INSERT INTO LDITicketAssignments
               (LDITicketId, IssueKey, Assignee, AssignedAt, UnassignedAt,
                SequenceNumber, IsApprovedAssignee, RoleLabel)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
            (ticket_id, key, a["Assignee"], a["AssignedAt"], a["UnassignedAt"],
             a["SequenceNumber"], a["IsApprovedAssignee"], a["RoleLabel"])
        )
    return len(chain)


def upsert_worklogs(cursor, ticket_id, key, records):
    count = 0
    for wl in records:
        if not wl["JiraWorkLogId"]:
            continue
        cursor.execute(
            "SELECT LDIWorkLogId FROM LDITicketWorkLogs "
            "WHERE LDITicketId=%s AND JiraWorkLogId=%s LIMIT 1",
            (ticket_id, wl["JiraWorkLogId"])
        )
        if not cursor.fetchone():
            cursor.execute(
                """INSERT INTO LDITicketWorkLogs
                   (LDITicketId, IssueKey, Author, TimeSpentSeconds, WorkDate,
                    Comment, JiraWorkLogId, IsApprovedAssignee)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
                (ticket_id, key, wl["Author"], wl["TimeSpentSeconds"],
                 wl["WorkDate"], wl["Comment"], wl["JiraWorkLogId"],
                 wl["IsApprovedAssignee"])
            )
            count += 1
    return count


# ===========================================================================
# JiraIssues sync — forward-sync LDI data into the dashboard tables
# ===========================================================================

def sync_jira_tables(conn, client_id):
    """
    Forward-sync LDITickets/LDITicketSprints into JiraBoards/JiraSprints/JiraIssues.
    Includes Sub-task type issues so they count as tickets in the dashboard.
    Mirrors sync_jira_tables in wk_user_ingestion.py.
    """
    cursor = conn.cursor(dictionary=True)
    boards_inserted = sprints_updated = sprints_inserted = 0
    issues_updated = issues_inserted = past_sprints_closed = 0

    try:
        # 0. Ensure JiraBoards rows exist for every board seen in LDITicketSprints
        cursor.execute("""
            SELECT DISTINCT ldits.BoardId, ldits.BoardName
            FROM LDITicketSprints ldits
            JOIN LDITickets ldit ON ldits.LDITicketId = ldit.LDITicketId
            WHERE ldit.ClientId = %s AND ldits.BoardName IS NOT NULL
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
                    (client_id, "LDI", row["BoardId"], row["BoardName"])
                )
                boards_inserted += 1
        conn.commit()

        # 1. Sync JiraSprints
        cursor.execute("""
            SELECT
                CAST(ldits.JiraSprintId AS CHAR)    AS sprint_id_str,
                MAX(ldits.SprintName)               AS sprint_name,
                CASE
                    WHEN MAX(ldits.SprintEndDate) IS NOT NULL
                         AND MAX(ldits.SprintEndDate) < CURDATE()       THEN 'closed'
                    WHEN MIN(ldits.SprintStartDate) IS NOT NULL
                         AND MIN(ldits.SprintStartDate) > CURDATE()     THEN 'future'
                    WHEN SUM(ldits.SprintState = 'active') > 0         THEN 'active'
                    WHEN SUM(ldits.SprintState = 'closed') > 0         THEN 'closed'
                    ELSE 'future'
                END                                 AS sprint_state,
                MAX(ldits.SprintStartDate)           AS sprint_start,
                MAX(ldits.SprintEndDate)             AS sprint_end,
                jb.JiraBoardId                       AS jira_board_id
            FROM LDITicketSprints ldits
            JOIN LDITickets ldit ON ldits.LDITicketId = ldit.LDITicketId
            JOIN JiraBoards jb
              ON jb.ClientId = ldit.ClientId AND jb.BoardName = ldits.BoardName
            WHERE ldit.ClientId = %s
              AND ldits.JiraSprintId IS NOT NULL
              AND ldits.BoardName    IS NOT NULL
            GROUP BY CAST(ldits.JiraSprintId AS CHAR), jb.JiraBoardId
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
              JOIN LDITicketSprints ldits
                ON CAST(ldits.JiraSprintId AS CHAR) = js.SprintId
               AND ldits.BoardName = jb.BoardName
              JOIN LDITickets ldit
                ON ldits.LDITicketId = ldit.LDITicketId
               AND ldit.IssueKey     = ji.IssueKey
               SET ji.IssueStatus      = ldit.CurrentStatus,
                   ji.IssueStoryPoints = ldit.StoryPoints,
                   ji.IssueAssignee    = ldit.CurrentAssignee
             WHERE jb.ClientId = %s
        """, (client_id,))
        issues_updated = cursor.rowcount
        conn.commit()

        # 3. Insert missing (IssueKey × JiraSprintId) rows — includes Sub-tasks
        cursor.execute("""
            SELECT DISTINCT
                ldit.IssueKey,
                ldit.IssueType,
                ldit.IssueSummary,
                ldit.CurrentStatus,
                ldit.StoryPoints,
                ldit.Priority,
                ldit.CurrentAssignee,
                js.JiraSprintId AS jira_sprint_pk
            FROM LDITickets ldit
            JOIN LDITicketSprints ldits ON ldit.LDITicketId = ldits.LDITicketId
            JOIN JiraBoards jb
              ON jb.ClientId = ldit.ClientId AND jb.BoardName = ldits.BoardName
            JOIN JiraSprints js
              ON js.SprintId    = CAST(ldits.JiraSprintId AS CHAR)
             AND js.JiraBoardId = jb.JiraBoardId
            LEFT JOIN JiraIssues ji
              ON ji.IssueKey     = ldit.IssueKey
             AND ji.JiraSprintId = js.JiraSprintId
            WHERE ldit.ClientId      = %s
              AND ldits.JiraSprintId IS NOT NULL
              AND ldits.BoardName    IS NOT NULL
              AND ji.JiraIssueId     IS NULL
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
        # LDITicketWorkLogs alone is never consulted by the dashboard.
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
            SELECT ldiwl.IssueKey, ldiwl.Author, ldiwl.TimeSpentSeconds,
                   ldiwl.WorkDate, ldiwl.Comment, ldiwl.JiraWorkLogId
            FROM LDITicketWorkLogs ldiwl
            JOIN LDITickets ldit ON ldiwl.LDITicketId = ldit.LDITicketId
            WHERE ldit.ClientId = %s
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


# ===========================================================================
# Main ingestion
# ===========================================================================

def build_jql(account_ids, since_date):
    quoted = ", ".join(f'"{aid}"' for aid in sorted(account_ids))
    return (f'assignee was in ({quoted}) '
            f'AND updated >= "{since_date}" '
            f'ORDER BY updated DESC')


def ingest(conn, client_id, instance: dict, since_date, full_reload=False):
    inst_name  = instance["name"]
    approved   = instance["approved"]
    jira       = LDIJiraClient(
        instance_url   = instance["url"],
        client_id      = instance["client_id"],
        client_secret  = instance["client_secret"],
        refresh_token  = instance["refresh_token"],
        cfg            = instance["cfg"],
    )

    # Resolve display names → accountIds
    print(f"📡 {inst_name}: resolving {len(approved)} approved user(s) …")
    resolved_users = jira.resolve_approved_users(approved)
    upsert_users(conn, client_id, resolved_users)

    account_ids       = {u["accountId"]   for u in resolved_users}
    display_names_set = {u["displayName"] for u in resolved_users} | set(approved)

    # Detect custom fields
    print("\n🔍 Detecting Jira custom fields …")
    sp_field     = jira.detect_story_points_field()
    sprint_field = jira.detect_custom_field("Sprint") or "customfield_10020"

    # Full reload
    if full_reload:
        print(f"🗑️  Full reload: clearing LDITickets for ClientId={client_id} …")
        cursor = conn.cursor()
        cursor.execute("DELETE FROM LDITickets WHERE ClientId = %s", (client_id,))
        conn.commit()
        cursor.close()

    # JQL fetch
    jql = build_jql(account_ids, since_date)
    print(f"\n📋 JQL: {jql}")

    fields_to_fetch = [
        "summary", "issuetype", "assignee", "reporter", "status", "priority",
        "resolution", "resolutiondate", "created", "updated", "labels",
        "customfield_10014", "customfield_10008", sp_field, sprint_field,
    ]

    print("\n🔄 Fetching issues from Jira Cloud …")
    issues = jira.search_all_issues(jql, fields_to_fetch)
    print(f"✅ {len(issues)} issues retrieved\n")

    tickets_upserted = sprints_upserted = assignments_saved = worklogs_saved = errors = 0
    cursor = conn.cursor()

    for idx, issue in enumerate(issues, 1):
        key = issue.get("key", "")
        try:
            extracted = extract_issue_fields(issue, sp_field, sprint_field, jira)
            sprints   = extracted.pop("_sprints", [])

            for sp in sprints:
                if sp.get("boardId"):
                    pass   # board name already fetched in extract_sprints

            ticket_id = upsert_ticket(cursor, client_id, key, extracted)
            tickets_upserted += 1

            sprints_upserted  += upsert_sprint_rows(cursor, ticket_id, sprints)

            chain = parse_assignment_history(issue, list(display_names_set))
            assignments_saved += upsert_assignments(cursor, ticket_id, key, chain)

            wl_data = jira.get_worklogs(key)
            if wl_data:
                recs = parse_worklogs(wl_data, list(display_names_set))
                worklogs_saved += upsert_worklogs(cursor, ticket_id, key, recs)

            if idx % 50 == 0:
                conn.commit()
                print(f"  … {idx}/{len(issues)}  tickets={tickets_upserted}  "
                      f"worklogs={worklogs_saved}")

        except Exception as e:
            errors += 1
            print(f"  ❌ Error on {key}: {e}")
            conn.rollback()

    conn.commit()
    cursor.close()

    print(f"\n{'='*70}")
    print(f"✅ LDI Ingestion complete")
    print(f"   Issues processed : {len(issues)}")
    print(f"   Tickets upserted : {tickets_upserted}")
    print(f"   Sprint rows      : {sprints_upserted}")
    print(f"   Assignment rows  : {assignments_saved}")
    print(f"   Worklog rows     : {worklogs_saved}")
    print(f"   Errors           : {errors}")
    print(f"{'='*70}")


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
            since_date = sys.argv[i + 1]; i += 2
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

    # Parse instances from config [ldi]
    instances = []
    idx = 1
    while config.has_option("ldi", f"JIRA_URL_{idx}"):
        instances.append({
            "index":         idx,
            "name":          config.get("ldi", f"JIRA_NAME_{idx}",                fallback=f"Jira Instance {idx}"),
            "url":           config.get("ldi", f"JIRA_URL_{idx}"),
            "client_id":     config.get("ldi", f"JIRA_OAUTH_CLIENT_ID_{idx}",     fallback=""),
            "client_secret": config.get("ldi", f"JIRA_OAUTH_CLIENT_SECRET_{idx}", fallback=""),
            "refresh_token": config.get("ldi", f"JIRA_OAUTH_REFRESH_TOKEN_{idx}", fallback=""),
            "approved":      json.loads(config.get("ldi", f"APPROVED_ASSIGNEES_{idx}", fallback="[]")),
            "cfg":           config,
        })
        idx += 1

    if not instances:
        print("❌ No Jira instances found in config [ldi]. Nothing to ingest.")
        sys.exit(1)

    missing = [inst for inst in instances
               if not inst["client_id"] or not inst["client_secret"] or not inst["refresh_token"]]
    if missing:
        print("❌ OAuth credentials missing for one or more instances.")
        print("   Run: python jira/ldi_oauth_setup.py")
        sys.exit(1)

    print(f"🔗 LDI Jira instances : {len(instances)}")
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
        client_id = lookup_client_id(conn, config, "LDI")
        print(f"✅ LDI client ID from registry: {client_id}")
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

    # Forward-sync fresh LDI data into JiraSprints/JiraIssues so the dashboard
    # reads the latest data including Sub-tasks.
    try:
        sync_jira_tables(conn, client_id)
    except Exception as e:
        print(f"⚠️  JiraBoards/JiraSprints/JiraIssues sync skipped due to error: {e}")

    conn.close()
