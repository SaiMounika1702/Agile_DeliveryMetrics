"""
adroitent_user_ingestion.py
--------------------------
User-centric ingestion of Adroitent (Atlassian Cloud) Jira tickets.

Auth: HTTP Basic (email + API token) for Atlassian Cloud.

Tables written:
  ADUsers            — approved assignees with resolved accountIds
  ADTickets          — one row per Jira issue
  ADTicketSprints    — sprint + board membership per ticket
  ADTicketAssignments — full assignment chain (seq 1=Dev, 2=QA, …)
  ADTicketWorkLogs   — raw worklog entries

Usage:
  python jira/adroitent_user_ingestion.py                     # incremental
  python jira/adroitent_user_ingestion.py --full-reload       # wipe and re-ingest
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

from tp_user_ingestion import TPJiraClient, get_db_conn, lookup_client_id

CONFIG_PATH = Path(__file__).parent.parent / "config" / "config.ini"
MIN_DATE    = "2024-01-01"
RATE_SLEEP  = 0.1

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
        UNIQUE KEY uq_adt_key  (IssueKey),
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
        COUNT(DISTINCT adt.ADTicketId) AS TicketsAssigned,
        SUM(CASE WHEN adt.CurrentStatus IN ('Done','Closed','Resolved','Released') THEN 1 ELSE 0 END)
            AS TicketsCompleted,
        COALESCE(SUM(adt.StoryPoints), 0) AS StoryPointsAssigned,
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
        DATE_FORMAT(adwl.WorkDate, '%Y-%m') AS WorkMonth,
        ROUND(SUM(adwl.TimeSpentSeconds) / 3600, 2) AS HoursLogged,
        COUNT(DISTINCT adwl.ADTicketId) AS DistinctTickets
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
        COUNT(DISTINCT adt.ADTicketId) AS TicketCount,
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

_DDL_MIGRATIONS = [
    ("ADTicketSprints", "BoardId", "BIGINT"),
    ("ADTicketSprints", "BoardName", "VARCHAR(200)"),
]


def normalize_base_url(raw_url: str) -> str:
    parsed = urlparse(str(raw_url).strip())
    if parsed.scheme and parsed.netloc:
        return f"{parsed.scheme}://{parsed.netloc}"
    return raw_url.rstrip("/")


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
    if not sprint_field_value:
        return []
    items = sprint_field_value if isinstance(sprint_field_value, list) else [sprint_field_value]
    result = []
    for item in items:
        if isinstance(item, dict):
            board_id = item.get("originBoardId") or item.get("rapidViewId") or item.get("boardId")
            result.append({
                "id":        item.get("id"),
                "name":      item.get("name"),
                "state":     item.get("state"),
                "startDate": _parse_date_str(item.get("startDate")),
                "endDate":   _parse_date_str(item.get("endDate")),
                "boardId":   board_id,
                "boardName": jira_client.get_board_name(board_id) if board_id else None,
            })
        elif isinstance(item, str):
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


def get_last_ingested_at(conn):
    cursor = conn.cursor()
    cursor.execute("SELECT MAX(LastIngestedAt) FROM ADTickets")
    row = cursor.fetchone()
    cursor.close()
    return row[0] if row and row[0] else None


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
    print("✅ AD tables and views are ready.")


def upsert_users(conn, client_id, resolved_users):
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


def upsert_ticket(cursor, client_id, issue_key, fields_dict):
    cursor.execute(
        "SELECT ADTicketId FROM ADTickets WHERE IssueKey = %s LIMIT 1",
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
            """UPDATE ADTickets SET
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
        """INSERT INTO ADTickets
           (ClientId, IssueKey, IssueType, IssueSummary, CurrentStatus,
            CurrentAssignee, Reporter, StoryPoints, Priority, Labels,
            EpicKey, Resolution, IssueCreatedAt, IssueUpdatedAt, IssueResolvedAt,
            LastIngestedAt)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        common[:1] + (issue_key,) + common[1:],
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
                 ad_ticket_id, sprint_id))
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


def extract_issue_fields(issue, sp_field, sprint_field, jira_client):
    f          = issue.get("fields") or {}
    assignee   = f.get("assignee")
    reporter   = f.get("reporter")
    labels     = f.get("labels") or []
    sp_value   = f.get(sp_field)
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


def build_jql(account_ids, since_date):
    if account_ids:
        quoted = ", ".join(f'"{aid}"' for aid in sorted(account_ids))
        return (
            f'assignee was in ({quoted}) '
            f'AND updated >= "{since_date}" '
            f'ORDER BY updated DESC'
        )
    return f'updated >= "{since_date}" ORDER BY updated DESC'


def ingest(conn, client_id, instance: dict, since_date, full_reload=False):
    inst_name              = instance["name"]
    approved_display_names = instance["approved"]
    base_url               = normalize_base_url(instance["url"])
    jira                   = TPJiraClient(base_url, instance["email"], instance["token"])

    print(f"📡 {inst_name}: resolving {len(approved_display_names)} approved user(s) …")
    resolved_users = jira.resolve_approved_users(approved_display_names)
    upsert_users(conn, client_id, resolved_users)

    account_ids       = {u["accountId"] for u in resolved_users}
    display_names_set = {u["displayName"] for u in resolved_users} | set(approved_display_names)

    print("\n🔍 Detecting Jira custom fields …")
    sp_field     = jira.detect_story_points_field()
    sprint_field = jira.detect_custom_field("Sprint") or "customfield_10020"

    if full_reload:
        print(f"🗑️  Full reload: clearing ADTickets for ClientId={client_id} …")
        cursor = conn.cursor()
        cursor.execute("DELETE FROM ADTickets WHERE ClientId = %s", (client_id,))
        conn.commit()
        cursor.close()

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

    tickets_upserted  = 0
    sprints_upserted  = 0
    assignments_saved = 0
    worklogs_saved    = 0
    errors            = 0

    cursor = conn.cursor()
    for idx, issue in enumerate(issues, 1):
        key = issue.get("key", "")
        try:
            extracted = extract_issue_fields(issue, sp_field, sprint_field, jira)
            sprints   = extracted.pop("_sprints", [])
            ad_ticket_id = upsert_ticket(cursor, client_id, key, extracted)
            tickets_upserted += 1

            upsert_sprints(cursor, ad_ticket_id, sprints)
            sprints_upserted += len(sprints)

            assignments = parse_assignment_history(issue, display_names_set)
            replace_assignments(cursor, ad_ticket_id, key, assignments)
            assignments_saved += len(assignments)

            wl_raw   = jira.get_worklogs(key)
            worklogs = parse_worklogs(wl_raw, display_names_set)
            replace_worklogs(cursor, ad_ticket_id, key, worklogs)
            worklogs_saved += len(worklogs)

            if idx % 50 == 0:
                conn.commit()
                print(f"  … {idx}/{len(issues)}  tickets={tickets_upserted}  worklogs={worklogs_saved}")

            time.sleep(RATE_SLEEP)
        except Exception as e:
            print(f"  ⚠️  {key}: {e}")
            errors += 1

    conn.commit()
    cursor.close()

    print("\n" + "=" * 70)
    print("✅ AD Ingestion complete")
    print(f"   Issues processed : {len(issues)}")
    print(f"   Tickets upserted : {tickets_upserted}")
    print(f"   Sprint rows      : {sprints_upserted}")
    print(f"   Assignment rows  : {assignments_saved}")
    print(f"   Worklog rows     : {worklogs_saved}")
    print(f"   Errors           : {errors}")
    print("=" * 70)


def ensure_jira_boards(cursor, client_id):
    """Create or update JiraBoards rows for AD ticket board names."""
    inserted = 0
    updated  = 0
    cursor.execute(
        "SELECT DISTINCT BoardId, BoardName FROM ADTicketSprints "
        "WHERE BoardName IS NOT NULL"
    )
    for board_id, board_name in cursor.fetchall():
        if not board_name:
            continue
        cursor.execute(
            "SELECT JiraBoardId, BoardId FROM JiraBoards "
            "WHERE ClientId=%s AND BoardName=%s LIMIT 1",
            (client_id, board_name),
        )
        row = cursor.fetchone()
        if row:
            existing_board_id = row[1]
            if existing_board_id is None and board_id is not None:
                cursor.execute(
                    "UPDATE JiraBoards SET BoardId=%s WHERE JiraBoardId=%s",
                    (board_id, row[0]),
                )
                updated += 1
            continue
        cursor.execute(
            "INSERT INTO JiraBoards (ClientId, BoardId, BoardName) VALUES (%s,%s,%s)",
            (client_id, board_id, board_name),
        )
        inserted += 1
    return inserted, updated


def sync_jira_tables(conn, client_id):
    """Synchronise AD ticket data into JiraSprints and JiraIssues for dashboard use."""
    cursor = conn.cursor(dictionary=True)
    sprints_updated = sprints_inserted = issues_updated = issues_inserted = past_sprints_closed = 0

    try:
        cursor2 = conn.cursor()
        added, updated = ensure_jira_boards(cursor2, client_id)
        if added or updated:
            conn.commit()
            print(f"✅ JiraBoards synced: added={added} updated={updated}")
        cursor2.close()

        cursor.execute("""
            SELECT
                CAST(adts.JiraSprintId AS CHAR)         AS sprint_id_str,
                MAX(adts.SprintName)                    AS sprint_name,
                CASE
                    WHEN MAX(adts.SprintEndDate) IS NOT NULL
                         AND MAX(adts.SprintEndDate) < CURDATE()          THEN 'closed'
                    WHEN MIN(adts.SprintStartDate) IS NOT NULL
                         AND MIN(adts.SprintStartDate) > CURDATE()        THEN 'future'
                    WHEN SUM(UPPER(adts.SprintState) = 'ACTIVE') > 0     THEN 'active'
                    WHEN SUM(UPPER(adts.SprintState) = 'CLOSED') > 0     THEN 'closed'
                    ELSE 'future'
                END                                      AS sprint_state,
                MAX(adts.SprintStartDate)                 AS sprint_start,
                MAX(adts.SprintEndDate)                   AS sprint_end,
                jb.JiraBoardId                            AS jira_board_id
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
                cursor.execute(
                    """
                    UPDATE JiraSprints
                       SET SprintName=%s, SprintState=%s,
                           SprintStart=%s, SprintEnd=%s
                     WHERE SprintId=%s AND JiraBoardId=%s
                    """,
                    (sp["sprint_name"], sp["sprint_state"],
                     start_str, end_str,
                     sp["sprint_id_str"], sp["jira_board_id"])
                )
                sprints_updated += 1
            else:
                cursor.execute(
                    """
                    INSERT INTO JiraSprints
                        (JiraBoardId, SprintId, SprintName, SprintState,
                         SprintStart, SprintEnd)
                    VALUES (%s, %s, %s, %s, %s, %s)
                    """,
                    (sp["jira_board_id"], sp["sprint_id_str"],
                     sp["sprint_name"],   sp["sprint_state"],
                     start_str, end_str)
                )
                sprints_inserted += 1

        conn.commit()

        cursor.execute(
            """
            UPDATE JiraIssues ji
              JOIN ADTickets adt ON ji.IssueKey = adt.IssueKey
               SET ji.IssueStatus      = adt.CurrentStatus,
                   ji.IssueStoryPoints = adt.StoryPoints,
                   ji.IssueAssignee    = adt.CurrentAssignee
             WHERE adt.ClientId = %s
            """, (client_id,))
        issues_updated = cursor.rowcount
        conn.commit()

        cursor.execute(
            """
            SELECT DISTINCT
                adt.IssueKey,
                adt.IssueType,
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
            cursor.execute(
                """
                INSERT INTO JiraIssues
                    (JiraSprintId, IssueKey, IssueType, IssueStatus,
                     IssueStoryPoints, IssuePriority, IssueAssignee)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                """,
                (row["jira_sprint_pk"], row["IssueKey"],
                 row["IssueType"],      row["CurrentStatus"],
                 row["StoryPoints"],    row["Priority"],
                 row["CurrentAssignee"])
            )
            issues_inserted += 1

        conn.commit()

        cursor.execute(
            """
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
    print(f"{'='*70}")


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

    instances = []
    idx = 1
    while config.has_option("adroitent", f"JIRA_URL_{idx}"):
        instances.append({
            "index":    idx,
            "name":     config.get("adroitent", f"JIRA_NAME_{idx}",      fallback=f"Jira Instance {idx}"),
            "url":      config.get("adroitent", f"JIRA_URL_{idx}"),
            "email":    config.get("adroitent", f"JIRA_EMAIL_{idx}",    fallback=""),
            "token":    config.get("adroitent", f"JIRA_API_TOKEN_{idx}",fallback=""),
            "approved": json.loads(config.get("adroitent", f"APPROVED_ASSIGNEES_{idx}", fallback="[]")),
        })
        idx += 1
    if not instances and config.has_option("adroitent", "JIRA_URL"):
        instances.append({
            "index":    1,
            "name":     config.get("adroitent", "JIRA_NAME",          fallback="Jira Instance 1"),
            "url":      config.get("adroitent", "JIRA_URL"),
            "email":    config.get("adroitent", "JIRA_EMAIL",         fallback=""),
            "token":    config.get("adroitent", "JIRA_API_TOKEN",     fallback=""),
            "approved": json.loads(config.get("adroitent", "APPROVED_ASSIGNEES", fallback="[]")),
        })

    if not instances:
        print("❌ No Jira instances found in config [adroitent]. Nothing to ingest.")
        sys.exit(1)

    print(f"🔗 Adroitent Jira instances  : {len(instances)}")
    for inst in instances:
        print(f"   {inst['name']} → {inst['url']}  ({len(inst['approved'])} approved assignees)")

    try:
        conn = get_db_conn(config)
    except Exception as e:
        print(f"❌ DB connection failed: {e}")
        sys.exit(1)

    ensure_tables(conn)

    try:
        client_id = None
        for registry_name in ("Adroitent", "ADROITENT", "AD"):
            try:
                client_id = lookup_client_id(conn, config, registry_name)
                print(f"✅ Adroitent client ID from registry ('{registry_name}'): {client_id}")
                break
            except ValueError:
                continue
        if client_id is None:
            raise ValueError("Adroitent client not found in registry under Adroitent / ADROITENT / AD.")
    except ValueError as e:
        print(f"❌ {e}")
        conn.close()
        sys.exit(1)

    for i, inst in enumerate(instances):
        print(f"\n{'='*70}")
        print(f"🔄 Instance {inst['index']}: {inst['name']}  ({inst['url']})")
        if not inst["approved"]:
            print("  ⚠️  No approved assignees configured — ingesting all updated issues.")
        try:
            ingest(conn, client_id, inst, since_date,
                   full_reload=(full_reload and i == 0))
        except KeyboardInterrupt:
            print("\n⚠️  Interrupted by user")
            break
        except Exception as e:
            print(f"❌ Ingestion error for {inst['name']}: {e}")
            conn.rollback()

    try:
        sync_jira_tables(conn, client_id)
    except Exception as e:
        print(f"⚠️  Jira sync failed: {e}")

    conn.close()
