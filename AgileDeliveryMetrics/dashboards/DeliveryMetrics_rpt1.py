"""
DeliveryMetrics_rpt1.py
-----------------------
Two-screen Delivery Metrics Dashboard (Requirements Spec v1.0).

Screen 1 — Customer Summary
    Default landing page.  One row per customer with RAG badges for Sprint,
    Team, Process, CSAT, Billability, Growth & Relationship, and Overall.
    Click a customer name or "View Details" to drill into Screen 2.

Screen 2 — Customer Detail
    Per-customer breakdown of all KPI parameters with thresholds, actual
    values, RAG status, weights, and weighted scores (§6 / §9 of spec).

Customers come from config.ini [client sections].
Multi-Jira-instance support: a client may have JIRA_URL_1, JIRA_URL_2 …,
each with its own APPROVED_ASSIGNEES_N list.

Data today
----------
  Sprint metrics   : computed from JiraIssues / JiraSprints / JiraBoards
  All other metrics: N/A until external data sources (AARAM, ACARSH, …)
                     are connected.

Run:
    python dashboards/DeliveryMetrics_rpt1.py
    Open http://127.0.0.1:8052
"""

import configparser
import subprocess
import threading
import sys
from pathlib import Path
import mysql.connector
import pandas as pd
from dash import Dash, dcc, html, Input, Output, State, ctx, ALL, no_update
import plotly.graph_objects as go

# Local KPI engine
sys.path.insert(0, str(Path(__file__).parent))
from kpi_engine import (
    KPI_CATALOG, CATEGORY_ORDER,
    RAG_COLOR, RAG_BG,
    RAG_SCORE,
    get_client_jira_instances, get_all_approved_assignees,
    score_parameter, score_category, score_customer,
    compute_billability_actuals, compute_team_actuals,
    get_monthly_resource_breakdown,
)

# ─── Config ──────────────────────────────────────────────────────────────────

CONFIG_PATH = Path(__file__).parent.parent / "config" / "config.ini"
config = configparser.ConfigParser()
config.read(CONFIG_PATH)

# Statuses treated as "Done"
_DEFAULT_START = "2026-01-01"
_TODAY         = __import__("datetime").date.today().strftime("%Y-%m-%d")

DONE_STATUSES = {
    "Done", "Closed", "Released", "Resolved", "Validated",
    "Accepted", "Approved", "Completed", "DONE",
}

# ─── DB helpers ──────────────────────────────────────────────────────────────

def get_conn():
    return mysql.connector.connect(
        host=config.get("db", "DB_SERVER"),
        database=config.get("db", "DB_DATABASE"),
        user=config.get("db", "DB_USERNAME"),
        password=config.get("db", "DB_PASSWORD"),
        port=config.getint("db", "DB_PORT", fallback=3306),
    )


def query_df(sql, params=None):
    conn = get_conn()
    cur  = conn.cursor()
    cur.execute(sql, params or ())
    rows = cur.fetchall()
    cols = [d[0] for d in cur.description]
    cur.close(); conn.close()
    return pd.DataFrame(rows, columns=cols)


def _lookup_client_id(name: str):
    db   = config.get("client_registry", "DB_NAME",    fallback="aaram_db")
    tbl  = config.get("client_registry", "TABLE_NAME", fallback="client")
    ncol = config.get("client_registry", "NAME_COL",   fallback="name")
    icol = config.get("client_registry", "ID_COL",     fallback="id")
    try:
        df = query_df(f"SELECT {icol} FROM {db}.{tbl} WHERE {ncol}=%s LIMIT 1", (name,))
        return int(float(str(df.iloc[0, 0]))) if not df.empty else None
    except Exception:
        return None


# ─── Customer list — loaded from config.ini ───────────────────────────────────

# Registry name per config section (maps to aaram_db.client.name)
_SECTION_REGISTRY = {"wk": "WK", "tp": "TradePending", "ldi": "LDI", "adroitent": "Adroitent"}
_CUSTOMER_SECTIONS = [s for s in ["wk", "tp", "ldi", "adroitent"] if config.has_section(s)]

# Map config section → the *Users table that holds resolved Jira display names
_USERS_TABLE = {"wk": "WKUsers", "tp": "TPUsers"}


def _db_approved_display_names(client_id: int | None, sec: str) -> set[str]:
    """
    Return approved assignee display names from the *Users DB table.
    These are the exact strings Jira returns and what JiraIssues.IssueAssignee
    stores — they may differ from the human-readable names in config.ini
    (e.g. config 'Sandeep Dakoju' vs Jira API 'Dakoju,Sandeep').
    Falls back to an empty set if the table doesn't exist or client_id is None.
    """
    table = _USERS_TABLE.get(sec)
    if not table or not client_id:
        return set()
    try:
        df = query_df(
            f"SELECT DisplayName FROM {table} "
            "WHERE ClientId=%s AND IsApprovedAssignee=1 AND DisplayName IS NOT NULL",
            (client_id,),
        )
        return set(df["DisplayName"].tolist()) if not df.empty else set()
    except Exception:
        return set()


def _load_customers() -> list[dict]:
    customers = []
    for sec in _CUSTOMER_SECTIONS:
        reg_name    = _SECTION_REGISTRY.get(sec, sec.upper())
        client_id   = _lookup_client_id(reg_name)
        display     = config.get(sec, "DISPLAY_NAME", fallback=sec.upper())
        instances   = get_client_jira_instances(config, sec)
        # Prefer DB display names (exact Jira format) over config names so the
        # assignee filter in every query matches what JiraIssues.IssueAssignee stores.
        db_approved  = _db_approved_display_names(client_id, sec)
        cfg_approved = get_all_approved_assignees(config, sec)
        approved     = db_approved if db_approved else cfg_approved
        customers.append({
            "key":        sec,
            "name":       display,
            "client_id":  client_id,
            "instances":  instances,
            "approved":   approved,
        })
    return customers


CUSTOMERS = _load_customers()
CUSTOMER_MAP = {c["key"]: c for c in CUSTOMERS}

# ─── Jira data loaders (Sprint metrics computable from DB) ────────────────────

def _approved_set(customer_key: str) -> set[str]:
    return CUSTOMER_MAP[customer_key]["approved"] if customer_key in CUSTOMER_MAP else set()


def _approved_filter(customer_key: str, alias="IssueAssignee") -> tuple[str, list]:
    approved = _approved_set(customer_key)
    if not approved:
        return "", []
    ph = ",".join(["%s"] * len(approved))
    return f"AND {alias} IN ({ph})", sorted(approved)


def load_boards(client_id: int) -> list[tuple]:
    # Sort by most recent sprint start so actively used boards appear first.
    df = query_df(
        """SELECT jb.JiraBoardId, jb.BoardName,
                  MAX(CAST(REPLACE(LEFT(js.SprintStart,19),'T',' ') AS DATETIME)) AS LastActive
           FROM JiraBoards jb
           LEFT JOIN JiraSprints js ON jb.JiraBoardId = js.JiraBoardId
           WHERE jb.ClientId=%s
           GROUP BY jb.JiraBoardId, jb.BoardName
           ORDER BY (LastActive IS NULL), LastActive DESC""",
        (client_id,))
    return list(zip(df["JiraBoardId"].tolist(), df["BoardName"].tolist()))


_ACTIVE_STATES  = ("'active'", "'in progress'", "'in-progress'", "'open'")
_CLOSED_STATES  = ("'closed'", "'done'", "'complete'", "'completed'")
_CLOSED_IN      = ",".join(_CLOSED_STATES)   # reusable value list (no alias prefix)
_ACTIVE_FILTER  = f"AND LOWER(js.SprintState) NOT IN ({','.join(_ACTIVE_STATES)})"


def load_sprints(client_id: int, board_ids: list | None = None) -> list[tuple]:
    # Show only non-future, non-active sprints so active sprints never appear
    # as selectable options in the dropdown.
    if board_ids:
        ph = ",".join(["%s"] * len(board_ids))
        df = query_df(
            f"""SELECT js.SprintName,
                       MAX(CAST(REPLACE(LEFT(js.SprintStart,19),'T',' ') AS DATETIME)) AS SprintDate
                FROM JiraSprints js JOIN JiraBoards jb ON js.JiraBoardId=jb.JiraBoardId
                WHERE jb.ClientId=%s AND jb.JiraBoardId IN ({ph})
                  AND js.SprintStart IS NOT NULL AND js.SprintStart!='N/A'
                  AND js.SprintState!='future'
                  {_ACTIVE_FILTER}
                GROUP BY js.SprintName
                ORDER BY SprintDate DESC""",
            (client_id, *board_ids))
    else:
        df = query_df(
            f"""SELECT js.SprintName,
                      MAX(CAST(REPLACE(LEFT(js.SprintStart,19),'T',' ') AS DATETIME)) AS SprintDate
               FROM JiraSprints js JOIN JiraBoards jb ON js.JiraBoardId=jb.JiraBoardId
               WHERE jb.ClientId=%s
                 AND js.SprintStart IS NOT NULL AND js.SprintStart!='N/A'
                 AND js.SprintState!='future'
                 {_ACTIVE_FILTER}
               GROUP BY js.SprintName
               ORDER BY SprintDate DESC""",
            (client_id,))
    names = df["SprintName"].tolist()
    return list(zip(names, names))


_SPRINT_LOOKBACK_DAYS = 70   # closed sprints started within this window are pre-selected


def _default_sprint_names(client_id: int, board_ids: list | None = None) -> list[str]:
    """
    Return closed sprint names whose SprintStart falls within the last
    SPRINT_LOOKBACK_DAYS days.  Simple date filter — no per-board cap.
    """
    from datetime import date, timedelta
    cutoff = (date.today() - timedelta(days=_SPRINT_LOOKBACK_DAYS)).isoformat()

    board_filter = ""
    params: list = [client_id, cutoff]
    if board_ids:
        ph = ",".join(["%s"] * len(board_ids))
        board_filter = f"AND jb.JiraBoardId IN ({ph})"
        params.extend(board_ids)

    df = query_df(
        f"""SELECT DISTINCT js.SprintName,
                   MAX(CAST(REPLACE(LEFT(js.SprintEnd,19),'T',' ') AS DATETIME)) AS SprintEnd
            FROM JiraSprints js
            JOIN JiraBoards jb ON js.JiraBoardId = jb.JiraBoardId
            WHERE jb.ClientId = %s
              AND LOWER(js.SprintState) IN ({_CLOSED_IN})
              AND js.SprintStart IS NOT NULL AND js.SprintStart != 'N/A'
              AND CAST(REPLACE(LEFT(js.SprintStart,19),'T',' ') AS DATE) >= %s
              {board_filter}
            GROUP BY js.SprintName
            ORDER BY SprintEnd DESC""",
        params)
    return df["SprintName"].tolist() if not df.empty else []


def _default_date_range(_client_id=None) -> tuple[str, str]:
    """
    Full-year date range: Jan 1 of the current year → today.
    Used to give Team and Billability context across the whole year;
    the Sprint tab is governed by the sprint_names filter, not dates.
    """
    from datetime import date
    year_start = date(date.today().year, 1, 1).isoformat()
    return year_start, _TODAY


def load_assignees(client_id: int, customer_key: str) -> list[str]:
    approved = _approved_set(customer_key)
    if approved:
        # Only return approved assignees who have actual data in JiraIssues;
        # this prevents names with no sprint-based tickets (e.g. service-request
        # assignees) from appearing in the dropdown with empty results.
        ph = ",".join(["%s"] * len(approved))
        df = query_df(
            f"""SELECT DISTINCT ji.IssueAssignee FROM JiraIssues ji
               JOIN JiraSprints js ON ji.JiraSprintId=js.JiraSprintId
               JOIN JiraBoards  jb ON js.JiraBoardId=jb.JiraBoardId
               WHERE jb.ClientId=%s AND ji.IssueAssignee IN ({ph})
                 AND ji.IssueAssignee IS NOT NULL
                 AND ji.IssueAssignee!='Unassigned'
               ORDER BY ji.IssueAssignee""",
            (client_id, *sorted(approved)))
        if not df.empty:
            return df["IssueAssignee"].tolist()
        return sorted(approved)
    df = query_df(
        """SELECT DISTINCT ji.IssueAssignee FROM JiraIssues ji
           JOIN JiraSprints js ON ji.JiraSprintId=js.JiraSprintId
           JOIN JiraBoards  jb ON js.JiraBoardId=jb.JiraBoardId
           WHERE jb.ClientId=%s AND ji.IssueAssignee IS NOT NULL
             AND ji.IssueAssignee!='Unassigned'
           ORDER BY ji.IssueAssignee""", (client_id,))
    return df["IssueAssignee"].tolist()


def load_issue_data(client_id: int, customer_key: str,
                    sprint_ids: list | None = None,
                    board_ids:  list | None = None,
                    assignee:   str  | None = None,
                    priorities: list | None = None,
                    start_date=None, end_date=None) -> pd.DataFrame:
    """Load per-ticket rows via JiraIssues→JiraSprints→JiraBoards chain."""
    params: list = [client_id]

    sprint_filter = board_filter = assignee_filter = prio_filter = date_filter = ""

    if sprint_ids:
        ph = ",".join(["%s"] * len(sprint_ids))
        sprint_filter = f"AND js.SprintName IN ({ph})"
        params.extend(sprint_ids)
    elif board_ids:
        ph = ",".join(["%s"] * len(board_ids))
        board_filter  = f"AND jb.JiraBoardId IN ({ph})"
        params.extend(board_ids)

    if assignee:
        assignee_filter = "AND COALESCE(NULLIF(jwl.Author, 'Timesheets by Tempo - Jira Time Tracking'), ji.IssueAssignee) = %s"
        params.append(assignee)
    else:
        approved = _approved_set(customer_key)
        if approved:
            ph_a = ",".join(["%s"] * len(approved))
            assignee_filter = f"AND COALESCE(NULLIF(jwl.Author, 'Timesheets by Tempo - Jira Time Tracking'), ji.IssueAssignee) IN ({ph_a})"
            params.extend(sorted(approved))

    if priorities:
        pp = ",".join(["%s"] * len(priorities))
        prio_filter = f"AND ji.IssuePriority IN ({pp})"
        params.extend(priorities)

    if start_date or end_date:
        date_conditions = []
        if start_date:
            date_conditions.append("CAST(REPLACE(LEFT(js.SprintStart,19),'T',' ') AS DATETIME) >= %s")
            params.append(start_date)
        if end_date:
            date_conditions.append("CAST(REPLACE(LEFT(js.SprintStart,19),'T',' ') AS DATETIME) <= %s")
            params.append(end_date)
        date_filter = "AND " + " AND ".join(date_conditions)

    # Pre-compute the latest non-future SprintStart per (IssueKey, ClientId).
    #
    # When sprint_ids ARE provided: restrict the subquery to those sprint names.
    # This prevents tickets moved to newer, unselected sprints (e.g. an active
    # sprint not in the filter) from disappearing — their max_nf_start within
    # the requested set will correctly point to the last selected sprint they
    # lived in, not the global latest.
    #
    # When no sprint_ids: global latest-sprint logic (avoids double-counting).
    # Build the final params list.
    # SQL param order:
    #   1. client_id           → lsp subquery WHERE jb2.ClientId = %s
    #   2. sprint_ids (opt)    → lsp subquery lsp_sprint_clause IN (...)
    #   3. client_id           → main WHERE jb.ClientId = %s
    #   4. sprint_ids / boards → sprint_filter / board_filter
    #   5. assignee / priorities / dates
    # params currently = [client_id, sprint_ids?, board_ids?, assignee?, prio?, dates?]
    if sprint_ids:
        ph_lsp = ",".join(["%s"] * len(sprint_ids))
        lsp_sprint_clause = f"AND js2.SprintName IN ({ph_lsp})"
        # Prepend: lsp client_id, then lsp sprint_ids, before the existing params
        params = [client_id] + list(sprint_ids) + params
    else:
        lsp_sprint_clause = ""
        params.insert(0, client_id)   # just lsp client_id at front

    sql = f"""
        SELECT
            ji.JiraIssueId,
            ji.IssueKey,
            ji.IssueType,
            ji.IssueStatus                                              AS CurrentStatus,
            COALESCE(ji.IssueStoryPoints, 0)                            AS StoryPoints,
            ji.IssuePriority                                            AS Priority,
            js.JiraSprintId,
            js.SprintName,
            CAST(REPLACE(LEFT(js.SprintStart,19),'T',' ') AS DATETIME) AS SprintStart,
            CAST(REPLACE(LEFT(js.SprintEnd,19),'T',' ') AS DATETIME)   AS SprintEnd,
            js.SprintState,
            jb.BoardName,
            COALESCE(NULLIF(jwl.Author, 'Timesheets by Tempo - Jira Time Tracking'), ji.IssueAssignee)                     AS IssueAssignee,
            COALESCE(SUM(jwl.TimeSpentSeconds), 0) / 3600.0            AS HoursLogged
        FROM JiraIssues ji
        JOIN JiraSprints js ON ji.JiraSprintId = js.JiraSprintId
        JOIN JiraBoards  jb ON js.JiraBoardId  = jb.JiraBoardId
        LEFT JOIN JiraIssueWorkLog jwl ON ji.JiraIssueId = jwl.JiraIssueId
        JOIN (
            SELECT ji2.IssueKey,
                   jb2.ClientId,
                   MAX(
                       CASE WHEN js2.SprintState != 'future'
                                 AND js2.SprintStart IS NOT NULL
                                 AND js2.SprintStart != 'N/A'
                            THEN js2.SprintStart END
                   ) AS max_nf_start
            FROM JiraIssues  ji2
            JOIN JiraSprints js2 ON ji2.JiraSprintId = js2.JiraSprintId
            JOIN JiraBoards  jb2 ON js2.JiraBoardId  = jb2.JiraBoardId
            WHERE jb2.ClientId = %s
              {lsp_sprint_clause}
            GROUP BY ji2.IssueKey, jb2.ClientId
        ) lsp ON lsp.IssueKey = ji.IssueKey AND lsp.ClientId = jb.ClientId
        WHERE jb.ClientId = %s
          AND (
              lsp.max_nf_start IS NULL
              OR (js.SprintState != 'future' AND js.SprintStart = lsp.max_nf_start)
          )
          {sprint_filter}
          {board_filter}
          {assignee_filter}
          {prio_filter}
          {date_filter}
        GROUP BY
            ji.JiraIssueId, ji.IssueKey, ji.IssueType, ji.IssueStatus,
            ji.IssueStoryPoints, ji.IssuePriority,
            js.JiraSprintId, js.SprintName, js.SprintStart, js.SprintEnd,
            js.SprintState, jb.BoardName,
            COALESCE(NULLIF(jwl.Author, 'Timesheets by Tempo - Jira Time Tracking'), ji.IssueAssignee)
        ORDER BY SprintStart DESC, IssueAssignee
    """
    df = query_df(sql, params)
    if not df.empty:
        df["StoryPoints"]  = pd.to_numeric(df["StoryPoints"],  errors="coerce").fillna(0)
        df["HoursLogged"]  = pd.to_numeric(df["HoursLogged"],  errors="coerce").fillna(0)
        df["SprintStart"]  = pd.to_datetime(df["SprintStart"],  errors="coerce")
        df["SprintEnd"]    = pd.to_datetime(df["SprintEnd"],    errors="coerce")
        df["IsCompleted"]  = df["CurrentStatus"].isin(DONE_STATUSES)
        df["JiraSprintId"] = df["JiraSprintId"].astype("Int64")
        # A sprint can run on multiple Jira boards simultaneously, producing one
        # JiraIssues row per board for the same ticket.  Collapse duplicates so
        # each (ticket × sprint × assignee) is counted exactly once.
        df = df.drop_duplicates(subset=["IssueKey", "SprintName", "IssueAssignee"])
    return df


# ─── Sprint KPI computation ───────────────────────────────────────────────────

def compute_sprint_actuals(client_id: int, customer_key: str,
                            sprint_ids=None, board_ids=None,
                            assignee=None, priorities=None,
                            start_date=None, end_date=None) -> dict:
    """Derive computable Sprint sub-metrics from issue data."""
    df = load_issue_data(client_id, customer_key,
                         sprint_ids, board_ids, assignee, priorities,
                         start_date, end_date)
    if df.empty:
        return {}

    total  = len(df)
    done   = int(df["IsCompleted"].sum())
    sp_a   = float(df["StoryPoints"].sum())
    sp_c   = float(df.loc[df["IsCompleted"], "StoryPoints"].sum())

    # Velocity variance
    vv = round(abs(sp_c - sp_a) / sp_a * 100, 1) if sp_a > 0 else 0.0

    # Planned vs completed (ticket count basis)
    pvc = round(done / total * 100, 1) if total > 0 else 0.0

    # Milestone slippage: tickets appearing in > 1 sprint
    slip = 0.0
    try:
        params_slip: list = [client_id]
        approved    = _approved_set(customer_key)
        having      = ""
        if approved:
            ph = ",".join(["%s"] * len(approved))
            having  = f"HAVING Assignee IN ({ph})"
            params_slip.extend(sorted(approved))

        slip_df = query_df(
            f"""SELECT
                    COUNT(*) AS Total,
                    SUM(CASE WHEN sprint_count > 1 THEN 1 ELSE 0 END) AS Moved
                FROM (
                    SELECT ji.IssueKey,
                           COALESCE(NULLIF(jwl.Author, 'Timesheets by Tempo - Jira Time Tracking'), ji.IssueAssignee) AS Assignee,
                           COUNT(DISTINCT ji.JiraSprintId) AS sprint_count
                    FROM JiraIssues ji
                    JOIN JiraSprints js ON ji.JiraSprintId=js.JiraSprintId
                    JOIN JiraBoards  jb ON js.JiraBoardId=jb.JiraBoardId
                    LEFT JOIN JiraIssueWorkLog jwl ON ji.JiraIssueId=jwl.JiraIssueId
                    WHERE jb.ClientId=%s
                    GROUP BY ji.IssueKey, COALESCE(NULLIF(jwl.Author, 'Timesheets by Tempo - Jira Time Tracking'), ji.IssueAssignee)
                ) sub
                {having}""",
            params_slip)
        if not slip_df.empty and slip_df["Total"].iloc[0]:
            t = float(slip_df["Total"].iloc[0])
            m = float(slip_df["Moved"].iloc[0] or 0)
            slip = round(m / t * 100, 1)
    except Exception:
        pass

    # Process metrics computable from Jira
    sp_est_cov = eff_log_rate = unest_backlog = None
    try:
        # sp_estimation_coverage: ALL stories in scope, no assignee filter.
        # Stories without SPs are often unassigned/unapproved-assignee tickets
        # that drop out of the main df — computing from df gives a falsely high %.
        _sp_params: list = [client_id]
        _sp_sprint  = ""
        _sp_board   = ""
        _sp_date    = ""
        if sprint_ids:
            ph = ",".join(["%s"] * len(sprint_ids))
            _sp_sprint = f"AND js.SprintName IN ({ph})"
            _sp_params.extend(sprint_ids)
        elif board_ids:
            ph = ",".join(["%s"] * len(board_ids))
            _sp_board = f"AND jb.JiraBoardId IN ({ph})"
            _sp_params.extend(board_ids)
        if start_date or end_date:
            _conds = []
            if start_date:
                _conds.append("CAST(REPLACE(LEFT(js.SprintStart,19),'T',' ') AS DATETIME) >= %s")
                _sp_params.append(start_date)
            if end_date:
                _conds.append("CAST(REPLACE(LEFT(js.SprintStart,19),'T',' ') AS DATETIME) <= %s")
                _sp_params.append(end_date)
            _sp_date = "AND " + " AND ".join(_conds)
        _sp_df = query_df(f"""
            SELECT COUNT(*) AS total_stories,
                   SUM(CASE WHEN ji.IssueStoryPoints > 0 THEN 1 ELSE 0 END) AS stories_with_sp
            FROM JiraIssues ji
            JOIN JiraSprints js ON ji.JiraSprintId = js.JiraSprintId
            JOIN JiraBoards  jb ON js.JiraBoardId  = jb.JiraBoardId
            WHERE jb.ClientId = %s
              AND ji.IssueType = 'Story'
              {_sp_sprint} {_sp_board} {_sp_date}
        """, _sp_params)
        if not _sp_df.empty and _sp_df["total_stories"].iloc[0]:
            _total_s = float(_sp_df["total_stories"].iloc[0])
            _with_sp = float(_sp_df["stories_with_sp"].iloc[0] or 0)
            sp_est_cov = round(_with_sp / _total_s * 100, 1)

        closed = df[df["IsCompleted"]]
        if not closed.empty:
            eff_log_rate = round((closed["HoursLogged"] > 0).mean() * 100, 1)

        backlog = df[~df["IsCompleted"]]
        if not backlog.empty:
            unest_backlog = round((backlog["StoryPoints"] <= 0).mean() * 100, 1)
    except Exception:
        pass

    return {
        "velocity_variance":    vv,
        "planned_vs_completed": pvc,
        "milestone_slippage":   slip,
        # process metrics
        "sp_estimation_coverage": sp_est_cov,
        "effort_logging_rate":    eff_log_rate,
        "unestimated_backlog":    unest_backlog,
    }


def compute_process_actuals(sprint_actuals: dict) -> dict:
    """
    Process metrics computable from Jira: sp_estimation_coverage,
    effort_logging_rate, unestimated_backlog — already derived inside
    compute_sprint_actuals() from the same filtered issue set.
    timesheet_submission / leave_logging still require AARAM data → N/A.
    """
    return {
        "sp_estimation_coverage": sprint_actuals.get("sp_estimation_coverage"),
        "effort_logging_rate":    sprint_actuals.get("effort_logging_rate"),
        "unestimated_backlog":    sprint_actuals.get("unestimated_backlog"),
    }


# ─── Full customer scoring ────────────────────────────────────────────────────

def compute_customer_scores(customer_key: str,
                             sprint_ids=None, board_ids=None,
                             assignee=None, priorities=None,
                             start_date=None, end_date=None) -> dict | None:
    c = CUSTOMER_MAP.get(customer_key)
    if not c or not c["client_id"]:
        return None

    conn = get_conn()

    sprint_actuals = compute_sprint_actuals(
        c["client_id"], customer_key,
        sprint_ids, board_ids, assignee, priorities, start_date, end_date)

    # Team and Billability are always full-year — date filter is intentionally
    # NOT passed so the scorecard reflects the entire year regardless of what
    # the user has selected in the date pickers.
    try:
        bill_actuals = compute_billability_actuals(conn, customer_key)
    except Exception:
        bill_actuals = {}

    try:
        team_actuals = compute_team_actuals(conn, customer_key)
    except Exception:
        team_actuals = {}

    conn.close()

    category_actuals = {
        "sprint":      sprint_actuals,
        "team":        team_actuals,
        "process":     compute_process_actuals(sprint_actuals),
        "csat":        {},
        "billability": bill_actuals,
        "growth":      {},
    }
    return score_customer(category_actuals)


# ─── UI helpers ──────────────────────────────────────────────────────────────

def rag_badge(rag: str | None, score: str = "") -> html.Span:
    if not rag:
        return html.Span("N/A", style={"color": "#aaa", "fontSize": 12})
    color = RAG_COLOR.get(rag, "#aaa")
    bg    = RAG_BG.get(rag, "#f0f0f0")
    return html.Span(
        [html.Span("●", style={"color": color, "marginRight": 4}),
         html.Span(score or rag, style={"fontWeight": "bold", "color": color})],
        style={"background": bg, "padding": "3px 10px", "borderRadius": 12,
               "fontSize": 12, "display": "inline-flex", "alignItems": "center",
               "whiteSpace": "nowrap"},
    )


def fmt_date(val) -> str:
    try:
        return pd.to_datetime(val).strftime("%d %b %Y") if pd.notna(val) else "—"
    except Exception:
        return "—"


# ─── Screen 1: Customer Summary ───────────────────────────────────────────────

def render_summary(filter_state: dict) -> html.Div:
    th = {"padding": "10px 14px", "background": "#2c3e50", "color": "#fff",
          "fontFamily": "Arial", "fontSize": 12, "whiteSpace": "nowrap",
          "textAlign": "center", "borderBottom": "2px solid #1a252f",
          "cursor": "pointer"}
    td_c = {"textAlign": "center", "padding": "10px 12px", "fontSize": 12}
    td_l = {"padding": "10px 14px", "fontFamily": "Arial", "fontSize": 13,
            "fontWeight": "bold", "whiteSpace": "nowrap"}

    rows = []
    for c in CUSTOMERS:
        try:
            scores = compute_customer_scores(
                c["key"],
                sprint_ids = filter_state.get("sprint_ids"),
                board_ids  = filter_state.get("board_ids"),
                assignee   = filter_state.get("assignee"),
                priorities = filter_state.get("priorities"),
                start_date = filter_state.get("start_date"),
                end_date   = filter_state.get("end_date"),
            )
        except Exception:
            scores = None

        def _cat_cell(cat_key):
            if not scores:
                return html.Td("N/A", style={**td_c, "color": "#aaa"})
            cs  = scores["category_scores"].get(cat_key, {})
            rag = cs.get("rag")
            pct = cs.get("pct_score")
            return html.Td(
                rag_badge(rag, f"{pct:.0f}%" if pct is not None else "—"),
                style=td_c)

        overall_rag = scores["overall_rag"]     if scores else None
        overall_pct = scores["overall_pct"]     if scores else None

        rows.append(html.Tr([
            html.Td(
                html.A(c["name"], href="#", id={"type": "customer-link", "key": c["key"]},
                       style={"color": "#2c7be5", "textDecoration": "none",
                              "fontWeight": "bold"}),
                style=td_l),
            _cat_cell("sprint"),
            _cat_cell("team"),
            _cat_cell("process"),
            _cat_cell("csat"),
            _cat_cell("billability"),
            _cat_cell("growth"),
            html.Td(rag_badge(overall_rag,
                              f"{overall_pct:.0f}%" if overall_pct is not None else "—"),
                    style=td_c),
            html.Td(
                html.Button("Details →",
                            id={"type": "details-btn", "key": c["key"]},
                            n_clicks=0,
                            style={"fontSize": 11, "padding": "4px 10px", "borderRadius": 3,
                                   "border": "1px solid #2c7be5", "color": "#2c7be5",
                                   "background": "none", "cursor": "pointer"}),
                style=td_c),
        ], style={"borderBottom": "1px solid #f0f0f0"}))

    cat_headers = [
        ("Sprint",               "#1a6da3"),
        ("Team",                 "#1e8449"),
        ("Process",              "#7d6608"),
        ("CSAT",                 "#6c3483"),
        ("Billability",          "#1a5276"),
        ("Growth & Relationship","#784212"),
    ]

    table = html.Table(
        [html.Thead(html.Tr(
            [html.Th("Customer", style=th)] +
            [html.Th(lbl, style={**th, "background": col}) for lbl, col in cat_headers] +
            [html.Th("Overall RAG", style={**th, "background": "#8e44ad"}),
             html.Th("Actions",     style=th)]
        ))] + [html.Tbody(rows)],
        style={"borderCollapse": "collapse", "width": "100%", "fontFamily": "Arial",
               "border": "1px solid #e0e0e0", "borderRadius": 6,
               "boxShadow": "0 2px 6px rgba(0,0,0,0.06)"})

    note = html.Div(
        "⚠  Team, Process (partial), CSAT, Billability and Growth & Relationship "
        "require AARAM / ACARSH / Manual data sources — shown as N/A until connected. "
        "Sprint metrics and partial Process metrics are computed from Jira data.",
        style={"fontSize": 11, "color": "#888", "marginTop": 10, "fontStyle": "italic"})

    return html.Div([
        html.H4("Customer Summary — RAG Scorecard",
                style={"fontFamily": "Arial", "color": "#2c3e50", "marginBottom": 16}),
        table, note,
    ])


# ─── Screen 2: Customer Detail ────────────────────────────────────────────────

def render_customer_detail(customer_key: str, filter_state: dict) -> html.Div:
    c = CUSTOMER_MAP.get(customer_key)
    if not c:
        return html.Div("Customer not found.", style={"color": "#888", "padding": 40})

    scores = compute_customer_scores(
        customer_key,
        sprint_ids = filter_state.get("sprint_ids"),
        board_ids  = filter_state.get("board_ids"),
        assignee   = filter_state.get("assignee"),
        priorities = filter_state.get("priorities"),
        start_date = filter_state.get("start_date"),
        end_date   = filter_state.get("end_date"),
    )

    overall_rag = scores["overall_rag"] if scores else None
    overall_pct = scores["overall_pct"] if scores else None

    # ── Header card (Back button lives in the static nav bar, not here) ─────────
    header = html.Div([
        html.H3(c["name"], style={"margin": 0, "color": "#2c3e50", "fontFamily": "Arial"}),
        html.Div([
            rag_badge(overall_rag, f"{overall_pct:.0f}%" if overall_pct else "—"),
            html.Span("Overall RAG",
                      style={"fontSize": 12, "color": "#888", "marginLeft": 8}),
        ], style={"marginTop": 6}),
    ], style={"background": "#f8f9fa", "border": "1px solid #e0e0e0", "borderRadius": 8,
              "padding": "16px 20px", "marginBottom": 20})

    # ── Jira instances info ───────────────────────────────────────────────────
    if c["instances"]:
        inst_chips = html.Div(
            [html.Span(inst["name"],
                       style={"background": "#eaf4ff", "border": "1px solid #aed6f1",
                              "borderRadius": 12, "padding": "2px 10px",
                              "fontSize": 11, "marginRight": 6, "color": "#1a6da3"})
             for inst in c["instances"]],
            style={"marginBottom": 12})
    else:
        inst_chips = html.Div()

    # ── Category sections ─────────────────────────────────────────────────────
    sections = []
    for cat_key in CATEGORY_ORDER:
        cat_def = KPI_CATALOG[cat_key]
        cs      = (scores or {}).get("category_scores", {}).get(cat_key, {})
        sections.append(_render_category_section(cat_key, cat_def, cs))

    return html.Div([header, inst_chips] + sections)


def _render_category_section(cat_key: str, cat_def: dict, cat_score: dict) -> html.Div:
    """Render one collapsible metric category section."""
    color      = cat_def["color"]
    label      = cat_def["label"]
    rag        = cat_score.get("rag")
    pct        = cat_score.get("pct_score")
    param_rows = cat_score.get("param_scores", [])

    # Build detail table
    th = {"padding": "8px 12px", "background": "#f0f4f8", "fontSize": 11,
          "borderBottom": "1px solid #ccc", "whiteSpace": "nowrap", "fontWeight": "bold"}
    tdc = {"textAlign": "center", "padding": "8px 10px", "fontSize": 11}
    tdl = {"padding": "8px 12px", "fontSize": 11}

    # Use param_rows if available, else build from catalog (all N/A)
    if not param_rows:
        param_rows = [
            {"key": p["key"], "label": p["label"], "actual": None,
             "actual_display": "N/A", "rag": None, "rag_score": None,
             "weight": p["weight"], "weighted_score": None}
            for p in cat_def["parameters"]
        ]

    t_rows = []
    for p_def, p_score in zip(cat_def["parameters"],
                               param_rows if param_rows else [{}] * len(cat_def["parameters"])):
        rag_s   = p_score.get("rag")
        ws      = p_score.get("weighted_score")
        rs      = p_score.get("rag_score")
        t_rows.append(html.Tr([
            html.Td(p_def["label"],  style=tdl),
            html.Td(p_def["green"],  style={**tdc, "color": "#27AE60", "fontWeight": "bold"}),
            html.Td(p_def["amber"],  style={**tdc, "color": "#F39C12", "fontWeight": "bold"}),
            html.Td(p_def["red"],    style={**tdc, "color": "#E74C3C", "fontWeight": "bold"}),
            html.Td(p_def["formula"],style={**tdl, "color": "#555", "fontSize": 10}),
            html.Td(p_def["source"], style=tdc),
            html.Td(p_score.get("actual_display", "N/A"), style={**tdc, "fontWeight": "bold"}),
            html.Td(rag_badge(rag_s) if rag_s else html.Span("N/A", style={"color":"#aaa","fontSize":11})),
            html.Td(str(p_def["weight"]),            style=tdc),
            html.Td(str(rs)  if rs  is not None else "—", style={**tdc, "fontWeight":"bold"}),
            html.Td(str(ws)  if ws  is not None else "—", style={**tdc, "fontWeight":"bold"}),
        ], style={"borderBottom": "1px solid #f5f5f5"}))

    # Summary row
    total_w  = cat_score.get("max_possible", 0) // 3  if cat_score.get("max_possible") else 0
    total_ws = cat_score.get("total_weighted", 0)
    max_p    = cat_score.get("max_possible", 0)
    t_rows.append(html.Tr([
        html.Td("Category Total", style={**tdl, "fontWeight": "bold", "color": color}),
        html.Td(""), html.Td(""), html.Td(""), html.Td(""), html.Td(""),
        html.Td(""),
        html.Td(rag_badge(rag, f"{pct:.0f}%" if pct is not None else "—")
                if rag else html.Span("N/A", style={"color":"#aaa","fontSize":11})),
        html.Td(str(total_w)  or "—", style={**tdc, "fontWeight":"bold"}),
        html.Td(str(total_ws) or "—", style={**tdc, "fontWeight":"bold"}),
        html.Td(str(max_p)    or "—", style={**tdc, "fontWeight":"bold"}),
    ], style={"background": "#f8f9fa", "borderTop": "2px solid #ccc"}))

    table = html.Table(
        [html.Thead(html.Tr([
            html.Th("Parameter",      style=th),
            html.Th("Green",          style={**th, "color": "#27AE60"}),
            html.Th("Amber",          style={**th, "color": "#F39C12"}),
            html.Th("Red",            style={**th, "color": "#E74C3C"}),
            html.Th("Formula",        style=th),
            html.Th("Source",         style=th),
            html.Th("Actual",         style=th),
            html.Th("RAG",            style=th),
            html.Th("Weight",         style=th),
            html.Th("RAG Score",      style=th),
            html.Th("Weighted Score", style=th),
        ]))] + [html.Tbody(t_rows)],
        style={"borderCollapse": "collapse", "width": "100%", "fontFamily": "Arial"})

    return html.Div([
        html.Div([
            html.Span("▶", id={"type": "cat-toggle", "cat": cat_key},
                      style={"cursor": "pointer", "marginRight": 8, "fontSize": 14}),
            html.Span(label, style={"fontWeight": "bold", "fontSize": 14,
                                    "color": color, "fontFamily": "Arial"}),
            html.Span(" ", style={"flex": 1}),
            rag_badge(rag, f"{pct:.0f}%" if pct is not None else "N/A"),
        ], style={"display": "flex", "alignItems": "center", "cursor": "pointer",
                  "padding": "10px 14px", "background": "#f8f9fa",
                  "borderLeft": f"4px solid {color}",
                  "borderBottom": "1px solid #e0e0e0"}),
        html.Div(
            html.Div(table, style={"overflowX": "auto"}),
            id={"type": "cat-body", "cat": cat_key},
        ),
    ], style={"border": "1px solid #e0e0e0", "borderRadius": 6,
              "marginBottom": 12, "overflow": "hidden"})


# ─── Sprint series: per-sprint metrics for charts ────────────────────────────

def compute_sprint_series(client_id: int, customer_key: str,
                           sprint_ids=None, board_ids=None,
                           assignee=None, priorities=None,
                           start_date=None, end_date=None) -> pd.DataFrame:
    df = load_issue_data(client_id, customer_key,
                         sprint_ids, board_ids, assignee, priorities,
                         start_date, end_date)
    if df.empty:
        return pd.DataFrame()
    rows = []
    for sprint_name, grp in (df.sort_values("SprintStart")
                                .groupby("SprintName", sort=False)):
        total  = len(grp)
        done   = int(grp["IsCompleted"].sum())
        sp_a   = float(grp["StoryPoints"].sum())
        sp_c   = float(grp.loc[grp["IsCompleted"], "StoryPoints"].sum())
        hrs    = float(grp["HoursLogged"].sum())
        boards = ", ".join(sorted(grp["BoardName"].dropna().unique())) if "BoardName" in grp.columns else ""
        rows.append({
            "Sprint":       sprint_name,
            "Board":        boards,
            "SprintStart":  grp["SprintStart"].iloc[0],
            "SprintEnd":    grp["SprintEnd"].iloc[0] if "SprintEnd" in grp.columns else None,
            "Assigned":     total,
            "Completed":    done,
            "Completion %": round(done / total * 100, 1) if total else 0.0,
            "SP Assigned":  round(sp_a, 1),
            "SP Completed": round(sp_c, 1),
            "VV %":         round(abs(sp_c - sp_a) / sp_a * 100, 1) if sp_a else 0.0,
            "Hours Logged": round(hrs, 1),
        })
    return pd.DataFrame(rows).sort_values("SprintStart").reset_index(drop=True)


# ─── Chart builders ───────────────────────────────────────────────────────────

_RAG_C = {"Green": "#27AE60", "Amber": "#F39C12", "Red": "#E74C3C"}
_LAYOUT = dict(plot_bgcolor="#fff", paper_bgcolor="#fff",
               font=dict(family="Arial", size=12),
               height=320, margin=dict(t=45, b=70, l=50, r=20))


def _chart_assigned_completed(sm: pd.DataFrame) -> go.Figure:
    fig = go.Figure()
    fig.add_bar(x=sm["Sprint"], y=sm["Assigned"],   name="Assigned",   marker_color="#4e79a7")
    fig.add_bar(x=sm["Sprint"], y=sm["Completed"],  name="Completed",  marker_color="#59a14f")
    fig.update_layout(_LAYOUT, barmode="group", title="Tickets per Sprint",
                      xaxis_title="Sprint", yaxis_title="Count")
    fig.update_xaxes(tickangle=-35)
    return fig


def _chart_completion_rate(sm: pd.DataFrame) -> go.Figure:
    fig = go.Figure()
    fig.add_hrect(y0=95, y1=105, fillcolor="#d5f5e3", opacity=0.4, line_width=0)
    fig.add_hrect(y0=85, y1=95,  fillcolor="#fdebd0", opacity=0.4, line_width=0)
    fig.add_hrect(y0=0,  y1=85,  fillcolor="#fadbd8", opacity=0.4, line_width=0)
    colors = [_RAG_C["Green"] if v >= 95 else (_RAG_C["Amber"] if v >= 85 else _RAG_C["Red"])
              for v in sm["Completion %"]]
    fig.add_scatter(x=sm["Sprint"], y=sm["Completion %"],
                    mode="lines+markers+text",
                    text=[f"{v}%" for v in sm["Completion %"]],
                    textposition="top center",
                    marker=dict(color=colors, size=9),
                    line=dict(color="#4e79a7", width=2), name="Completion %")
    fig.update_layout(_LAYOUT, title="Completion Rate per Sprint",
                      xaxis_title="Sprint", yaxis_title="%",
                      yaxis=dict(range=[0, 115]))
    fig.update_xaxes(tickangle=-35)
    return fig


def _chart_sp_trend(sm: pd.DataFrame) -> go.Figure:
    fig = go.Figure()
    fig.add_scatter(x=sm["Sprint"], y=sm["SP Assigned"],
                    mode="lines+markers", name="SP Assigned",  marker_color="#4e79a7")
    fig.add_scatter(x=sm["Sprint"], y=sm["SP Completed"],
                    mode="lines+markers", name="SP Completed", marker_color="#59a14f")
    fig.update_layout(_LAYOUT, title="Story Points: Assigned vs Completed",
                      xaxis_title="Sprint", yaxis_title="Story Points")
    fig.update_xaxes(tickangle=-35)
    return fig


def _chart_velocity_variance(sm: pd.DataFrame) -> go.Figure:
    fig = go.Figure()
    fig.add_hrect(y0=0,  y1=10,  fillcolor="#d5f5e3", opacity=0.4, line_width=0)
    fig.add_hrect(y0=10, y1=20,  fillcolor="#fdebd0", opacity=0.4, line_width=0)
    fig.add_hrect(y0=20, y1=max(sm["VV %"].max() + 5, 25),
                  fillcolor="#fadbd8", opacity=0.4, line_width=0)
    colors = [_RAG_C["Green"] if v <= 10 else (_RAG_C["Amber"] if v <= 20 else _RAG_C["Red"])
              for v in sm["VV %"]]
    fig.add_bar(x=sm["Sprint"], y=sm["VV %"], marker_color=colors, name="Velocity Variance %")
    fig.update_layout(_LAYOUT, title="Velocity Variance % per Sprint  (lower = better)",
                      xaxis_title="Sprint", yaxis_title="%")
    fig.update_xaxes(tickangle=-35)
    return fig


def _chart_hours(sm: pd.DataFrame) -> go.Figure | None:
    if sm["Hours Logged"].sum() == 0:
        return None
    fig = go.Figure()
    fig.add_bar(x=sm["Sprint"], y=sm["Hours Logged"],
                name="Hours Logged", marker_color="#f28e2b")
    fig.update_layout(_LAYOUT, title="Hours Logged per Sprint",
                      xaxis_title="Sprint", yaxis_title="Hours")
    fig.update_xaxes(tickangle=-35)
    return fig


def _chart_individual_sprint(df: pd.DataFrame, sprint_name: str) -> go.Figure | None:
    """Per-assignee Assigned vs Completed bar chart for one sprint."""
    grp_df = df[df["SprintName"] == sprint_name]
    if grp_df.empty:
        return None
    agg = (grp_df.groupby("IssueAssignee", sort=False)
           .agg(Assigned=("IssueKey", "count"),
                Completed=("IsCompleted", "sum"))
           .reset_index()
           .sort_values("Assigned", ascending=False))
    # Shorten long names so they fit on the axis
    agg["Label"] = agg["IssueAssignee"].apply(
        lambda n: n.split(",")[0].strip() if "," in str(n) else str(n).split()[0])
    fig = go.Figure()
    fig.add_bar(x=agg["Label"], y=agg["Assigned"],
                name="Assigned",  marker_color="#4e79a7",
                text=agg["Assigned"], textposition="outside")
    fig.add_bar(x=agg["Label"], y=agg["Completed"].astype(int),
                name="Completed", marker_color="#59a14f",
                text=agg["Completed"].astype(int), textposition="outside")
    short = sprint_name if len(sprint_name) <= 30 else sprint_name[-30:]
    fig.update_layout(
        dict(plot_bgcolor="#fff", paper_bgcolor="#fff",
             font=dict(family="Arial", size=11),
             height=300, margin=dict(t=50, b=70, l=35, r=10)),
        barmode="group",
        title=dict(text=short, font=dict(size=12)),
        xaxis_title="", yaxis_title="Tickets",
        legend=dict(orientation="h", yanchor="bottom", y=1.02,
                    xanchor="right", x=1, font=dict(size=10)),
    )
    fig.update_xaxes(tickangle=-30)
    return fig


def _chart_individuals_by_sprint(df: pd.DataFrame, sprint_names: list[str]) -> go.Figure | None:
    """
    Grouped bar chart — x-axis = individual (A→Z), one bar colour per sprint.
    Uses a pivot table so each (assignee, sprint) cell is a single scalar.
    """
    if df.empty or not sprint_names:
        return None

    def _label(n: str) -> str:
        return n.split(",")[0].strip() if "," in str(n) else str(n).split()[0]

    agg = (df[df["SprintName"].isin(sprint_names)]
           .groupby(["IssueAssignee", "SprintName"])
           .agg(Completed=("IsCompleted", "sum"))
           .reset_index())

    if agg.empty:
        return None

    pivot = (agg.pivot_table(index="IssueAssignee", columns="SprintName",
                              values="Completed", aggfunc="sum", fill_value=0)
               .reindex(sorted(agg["IssueAssignee"].unique(), key=_label)))

    labels  = [_label(a) for a in pivot.index]
    palette = ["#4e79a7", "#f28e2b", "#59a14f", "#e15759",
               "#76b7b2", "#edc948", "#b07aa1", "#ff9da7"]

    fig = go.Figure()
    for i, sname in enumerate(sprint_names):
        if sname not in pivot.columns:
            continue
        y_vals = [int(v) for v in pivot[sname].tolist()]
        short  = sname if len(sname) <= 28 else "…" + sname[-27:]
        fig.add_bar(x=labels, y=y_vals, name=short,
                    marker_color=palette[i % len(palette)],
                    text=y_vals, textposition="outside")

    fig.update_layout(
        plot_bgcolor="#fff", paper_bgcolor="#fff",
        font=dict(family="Arial", size=11),
        height=380,
        margin=dict(t=55, b=80, l=40, r=20),
        barmode="group",
        title=dict(text="Individual Performance — Completed Tickets by Sprint",
                   font=dict(size=13, color="#2c3e50")),
        xaxis_title="", yaxis_title="Tickets Completed",
        legend=dict(orientation="h", yanchor="bottom", y=1.02,
                    xanchor="right", x=1, font=dict(size=10)),
    )
    fig.update_xaxes(tickangle=-30)
    return fig


# ─── Screen 2: Customer overview — 6 metric tiles ────────────────────────────

def render_customer_overview(customer_key: str, filter_state: dict) -> html.Div:
    c = CUSTOMER_MAP.get(customer_key)
    if not c:
        return html.Div("Customer not found.", style={"color": "#888", "padding": 40})

    scores = compute_customer_scores(
        customer_key,
        sprint_ids = filter_state.get("sprint_ids"),
        board_ids  = filter_state.get("board_ids"),
        assignee   = filter_state.get("assignee"),
        priorities = filter_state.get("priorities"),
        start_date = filter_state.get("start_date"),
        end_date   = filter_state.get("end_date"),
    )

    overall_rag = scores["overall_rag"] if scores else None
    overall_pct = scores["overall_pct"] if scores else None

    # ── Customer header ───────────────────────────────────────────────────────
    header = html.Div([
        html.H3(c["name"],
                style={"margin": 0, "fontFamily": "Arial", "color": "#2c3e50"}),
        html.Div([
            rag_badge(overall_rag, f"{overall_pct:.0f}%" if overall_pct else "—"),
            html.Span("Overall RAG",
                      style={"fontSize": 11, "color": "#888", "marginLeft": 8}),
        ], style={"marginTop": 6}),
    ], style={"background": "#f8f9fa", "border": "1px solid #e0e0e0",
              "borderRadius": 8, "padding": "16px 20px", "marginBottom": 24})

    # ── 6 metric tiles ────────────────────────────────────────────────────────
    tiles = []
    for cat_key in CATEGORY_ORDER:
        cat_def = KPI_CATALOG[cat_key]
        cs      = (scores or {}).get("category_scores", {}).get(cat_key, {})
        rag     = cs.get("rag")
        pct     = cs.get("pct_score")
        color   = cat_def["color"]

        # Key stats for this tile
        kpi_lines = []
        if cat_key == "sprint" and scores:
            sa = compute_sprint_actuals(
                c["client_id"], customer_key,
                filter_state.get("sprint_ids"), filter_state.get("board_ids"),
                filter_state.get("assignee"),   filter_state.get("priorities"),
                filter_state.get("start_date"), filter_state.get("end_date"),
            )
            pvc  = sa.get("planned_vs_completed", 0)
            vv   = sa.get("velocity_variance", 0)
            slip = sa.get("milestone_slippage", 0)
            kpi_lines = [
                ("Planned vs Completed", f"{pvc:.1f}%",
                 _RAG_C["Green"] if pvc >= 95 else (_RAG_C["Amber"] if pvc >= 85 else _RAG_C["Red"])),
                ("Velocity Variance",    f"{vv:.1f}%",
                 _RAG_C["Green"] if vv <= 10 else (_RAG_C["Amber"] if vv <= 20 else _RAG_C["Red"])),
                ("Milestone Slippage",   f"{slip:.1f}%",
                 _RAG_C["Green"] if slip == 0 else (_RAG_C["Amber"] if slip <= 5 else _RAG_C["Red"])),
            ]
        else:
            kpi_lines = [("Data source not connected", "—", "#aaa")]

        kpi_rows = [
            html.Div([
                html.Span(label, style={"color": "#666", "fontSize": 11, "flex": 1}),
                html.Span(val,   style={"fontWeight": "bold", "fontSize": 12, "color": val_color}),
            ], style={"display": "flex", "justifyContent": "space-between",
                      "marginBottom": 4})
            for label, val, val_color in kpi_lines
        ]

        tile = html.Div([
            # Clickable category header
            html.Button(
                cat_def["label"],
                id={"type": "cat-link", "cat": cat_key, "cust": customer_key},
                n_clicks=0,
                style={"background": "none", "border": "none", "padding": 0,
                       "fontSize": 16, "fontWeight": "bold", "color": color,
                       "cursor": "pointer", "fontFamily": "Arial",
                       "textDecoration": "underline", "marginBottom": 10,
                       "display": "block"},
            ),
            # RAG badge + score
            html.Div([
                rag_badge(rag, f"{pct:.0f}%" if pct is not None else "N/A"),
            ], style={"marginBottom": 12}),
            # KPI lines
            html.Div(kpi_rows,
                     style={"borderTop": "1px solid #eee", "paddingTop": 8}),
        ], style={
            "background": "#fff", "borderRadius": 10, "padding": "18px 20px",
            "border": f"2px solid {color}",
            "boxShadow": "0 2px 8px rgba(0,0,0,0.06)",
        })
        tiles.append(tile)

    grid = html.Div(tiles,
                    style={"display": "grid",
                           "gridTemplateColumns": "repeat(6, 1fr)",
                           "gap": 16, "marginBottom": 8})

    # ── Sprint detail below the tiles ─────────────────────────────────────────
    sprint_section = html.Div([
        html.Hr(style={"border": "none", "borderTop": "2px solid #1a6da3",
                        "margin": "20px 0 16px"}),
        html.Div([
            html.Span("Sprint Details",
                      style={"fontSize": 16, "fontWeight": "bold",
                             "color": "#1a6da3", "fontFamily": "Arial"}),
            html.Span("  — click Sprint above to drill into individual metrics",
                      style={"fontSize": 11, "color": "#888",
                             "fontStyle": "italic"}),
        ], style={"marginBottom": 16}),
        render_sprint_detail(customer_key, filter_state),
    ])

    return html.Div([header, grid, sprint_section])


# ─── Screen 3: Category detail with charts (Sprint) ──────────────────────────

def render_sprint_detail(customer_key: str, filter_state: dict) -> html.Div:
    c = CUSTOMER_MAP.get(customer_key)
    if not c or not c["client_id"]:
        return html.Div("No data.", style={"color": "#888"})

    fs_args = dict(
        sprint_ids = filter_state.get("sprint_ids"),
        board_ids  = filter_state.get("board_ids"),
        assignee   = filter_state.get("assignee"),
        priorities = filter_state.get("priorities"),
        start_date = filter_state.get("start_date"),
        end_date   = filter_state.get("end_date"),
    )

    sm = compute_sprint_series(c["client_id"], customer_key, **fs_args)

    if sm.empty:
        return html.Div("No sprint data for the selected filters.",
                        style={"color": "#888", "padding": 40})

    # Raw issue rows — used for individual ticket table
    df = load_issue_data(c["client_id"], customer_key, **fs_args)

    # Compute sprint actuals here (aggregate, date-filtered) so KPI boxes,
    # tiles, and weighted scorecard all use the SAME formula and date range.
    sprint_actuals = compute_sprint_actuals(c["client_id"], customer_key, **fs_args)

    # ── Summary KPIs ──────────────────────────────────────────────────────────
    tot_a   = int(sm["Assigned"].sum())
    tot_c   = int(sm["Completed"].sum())
    tot_sp  = round(float(sm["SP Assigned"].sum()), 1)
    tot_spc = round(float(sm["SP Completed"].sum()), 1)
    tot_h   = round(float(sm["Hours Logged"].sum()), 1)
    avg_pvc = round(tot_c / tot_a * 100, 1) if tot_a else 0.0
    # Use aggregate VV from sprint_actuals (same formula as tile and scorecard)
    avg_vv  = round(sprint_actuals.get("velocity_variance", 0.0), 1)

    def _kpi(lbl, val, color="#2c3e50"):
        return html.Div([
            html.Div(str(val), style={"fontSize": 24, "fontWeight": "bold",
                                      "color": color, "lineHeight": "1.1"}),
            html.Div(lbl,      style={"fontSize": 11, "color": "#888", "marginTop": 3}),
        ], style={"background": "#f8f9fa", "borderRadius": 8, "padding": "12px 16px",
                  "textAlign": "center", "flex": 1, "minWidth": 100,
                  "border": "1px solid #e0e0e0"})

    kpi_row = html.Div([
        _kpi("Tickets Assigned", tot_a),
        _kpi("Completed",        tot_c,   "#27AE60"),
        _kpi("Completion %",     f"{avg_pvc}%",
             _RAG_C["Green"] if avg_pvc >= 95 else (_RAG_C["Amber"] if avg_pvc >= 85 else _RAG_C["Red"])),
        _kpi("SP Assigned",      tot_sp),
        _kpi("SP Completed",     tot_spc, "#27AE60"),
        _kpi("Velocity Var %",   f"{avg_vv}%",
             _RAG_C["Green"] if avg_vv <= 10 else (_RAG_C["Amber"] if avg_vv <= 20 else _RAG_C["Red"])),
        _kpi("Hours Logged",     f"{tot_h}h", "#F39C12"),
    ], style={"display": "flex", "gap": 10, "marginBottom": 20, "flexWrap": "wrap"})

    # ── Charts ────────────────────────────────────────────────────────────────
    charts_row1 = html.Div([
        html.Div(dcc.Graph(figure=_chart_assigned_completed(sm),
                           config={"displayModeBar": False}),
                 style={"flex": 1, "minWidth": 0}),
        html.Div(dcc.Graph(figure=_chart_completion_rate(sm),
                           config={"displayModeBar": False}),
                 style={"flex": 1, "minWidth": 0}),
    ], style={"display": "flex", "gap": 12, "marginBottom": 12})

    charts_row2 = html.Div([
        html.Div(dcc.Graph(figure=_chart_sp_trend(sm),
                           config={"displayModeBar": False}),
                 style={"flex": 1, "minWidth": 0}),
        html.Div(dcc.Graph(figure=_chart_velocity_variance(sm),
                           config={"displayModeBar": False}),
                 style={"flex": 1, "minWidth": 0}),
    ], style={"display": "flex", "gap": 12, "marginBottom": 12})

    hours_fig = _chart_hours(sm)
    charts_row3 = html.Div(
        dcc.Graph(figure=hours_fig, config={"displayModeBar": False})
        if hours_fig else html.Div(),
        style={"marginBottom": 12}
    )

    # ── Sprint parameter weighted scorecard ──────────────────────────────────
    # sprint_actuals already computed above with the same date-filtered fs_args
    cat_score  = score_category("sprint", sprint_actuals)
    param_defs = KPI_CATALOG["sprint"]["parameters"]

    th_sc = {"padding": "8px 12px", "background": "#1a6da3", "color": "#fff",
             "fontSize": 11, "borderBottom": "2px solid #145a86",
             "fontWeight": "bold", "whiteSpace": "nowrap", "textAlign": "center"}
    tdc_sc = {"textAlign": "center", "padding": "7px 10px", "fontSize": 11}
    tdl_sc = {"padding": "7px 12px", "fontSize": 11}

    sc_rows = []
    for p_def, p_score in zip(param_defs, cat_score.get("param_scores", [])):
        rag     = p_score.get("rag")
        rs      = p_score.get("rag_score")
        ws      = p_score.get("weighted_score")
        actual  = p_score.get("actual_display", "N/A")
        sc_rows.append(html.Tr([
            html.Td(p_def["label"],   style=tdl_sc),
            html.Td(p_def["formula"], style={**tdl_sc, "fontSize": 10, "color": "#666"}),
            html.Td(p_def["source"],  style={**tdc_sc, "fontSize": 10}),
            html.Td(
                html.Span(p_def["green"],
                          style={"color": "#27AE60", "fontWeight": "bold"}),
                style=tdc_sc),
            html.Td(
                html.Span(p_def["amber"],
                          style={"color": "#F39C12", "fontWeight": "bold"}),
                style=tdc_sc),
            html.Td(
                html.Span(p_def["red"],
                          style={"color": "#E74C3C", "fontWeight": "bold"}),
                style=tdc_sc),
            html.Td(html.Span(actual, style={"fontWeight": "bold"}), style=tdc_sc),
            html.Td(
                rag_badge(rag) if rag else html.Span("N/A", style={"color": "#aaa", "fontSize": 11}),
                style=tdc_sc),
            html.Td(str(p_def["weight"]), style={**tdc_sc, "fontWeight": "bold"}),
            html.Td(
                str(rs) if rs is not None else "—",
                style={**tdc_sc, "fontWeight": "bold",
                       "color": RAG_COLOR.get(rag, "#333") if rag else "#aaa"}),
            html.Td(
                str(ws) if ws is not None else "—",
                style={**tdc_sc, "fontWeight": "bold"}),
        ], style={"borderBottom": "1px solid #f0f0f0"}))

    # Category summary row
    total_w  = cat_score.get("max_possible", 0) // 3
    total_ws = cat_score.get("total_weighted", 0)
    max_p    = cat_score.get("max_possible", 0)
    pct_s    = cat_score.get("pct_score")
    cat_rag  = cat_score.get("rag")
    sc_rows.append(html.Tr([
        html.Td("Sprint Total", style={**tdl_sc, "fontWeight": "bold", "color": "#1a6da3"}),
        html.Td("", style=tdc_sc), html.Td("", style=tdc_sc),
        html.Td("", style=tdc_sc), html.Td("", style=tdc_sc), html.Td("", style=tdc_sc),
        html.Td("", style=tdc_sc),
        html.Td(
            rag_badge(cat_rag, f"{pct_s:.0f}%" if pct_s is not None else "—")
            if cat_rag else html.Span("N/A", style={"color": "#aaa"}),
            style=tdc_sc),
        html.Td(str(total_w)  or "—", style={**tdc_sc, "fontWeight": "bold"}),
        html.Td(str(total_ws) or "—", style={**tdc_sc, "fontWeight": "bold"}),
        html.Td(str(max_p)    or "—", style={**tdc_sc, "fontWeight": "bold"}),
    ], style={"background": "#eaf4ff", "borderTop": "2px solid #1a6da3"}))

    scorecard_table = html.Table(
        [html.Thead(html.Tr([
            html.Th("Parameter",     style=th_sc),
            html.Th("Formula",       style=th_sc),
            html.Th("Source",        style=th_sc),
            html.Th("Green",         style={**th_sc, "background": "#1e8449"}),
            html.Th("Amber",         style={**th_sc, "background": "#b7770d"}),
            html.Th("Red",           style={**th_sc, "background": "#922b21"}),
            html.Th("Actual",        style=th_sc),
            html.Th("RAG",           style=th_sc),
            html.Th("Weight",        style=th_sc),
            html.Th("RAG Score",     style=th_sc),
            html.Th("Weighted Score",style=th_sc),
        ]))] + [html.Tbody(sc_rows)],
        style={"borderCollapse": "collapse", "width": "100%",
               "fontFamily": "Arial", "border": "1px solid #e0e0e0",
               "boxShadow": "0 1px 4px rgba(0,0,0,0.06)"})

    weighted_section = html.Div([
        html.H5("Sprint Parameter Weightage & Scoring",
                style={"fontFamily": "Arial", "color": "#2c3e50", "marginBottom": 8}),
        html.Div([
            html.Span("RAG Score: Green = 3  |  Amber = 2  |  Red = 1  |  "
                      "Weighted Score = Weight × RAG Score  |  "
                      "N/A parameters are excluded from totals",
                      style={"fontSize": 10, "color": "#888", "fontStyle": "italic"}),
        ], style={"marginBottom": 8}),
        html.Div(scorecard_table, style={"overflowX": "auto"}),
    ], style={"marginBottom": 20})

    # ── Sprint-by-sprint RAG table ─────────────────────────────────────────
    th = {"padding": "8px 12px", "background": "#f0f4f8", "fontSize": 11,
          "borderBottom": "1px solid #ccc", "fontWeight": "bold", "whiteSpace": "nowrap"}
    tdc = {"textAlign": "center", "padding": "8px 10px", "fontSize": 11}
    tdl = {"padding": "8px 12px", "fontSize": 11, "whiteSpace": "nowrap"}

    def _pvc_rag(v): return "Green" if v >= 95 else ("Amber" if v >= 85 else "Red")
    def _vv_rag(v):  return "Green" if v <= 10 else ("Amber" if v <= 20 else "Red")

    t_rows = []
    for _, r in sm.iterrows():
        t_rows.append(html.Tr([
            html.Td(r["Sprint"],                     style=tdl),
            html.Td(r.get("Board", ""),              style={**tdl, "color": "#555", "fontSize": 10}),
            html.Td(fmt_date(r.get("SprintStart")),  style={**tdc, "whiteSpace":"nowrap"}),
            html.Td(fmt_date(r.get("SprintEnd")),    style={**tdc, "whiteSpace":"nowrap"}),
            html.Td(r["Assigned"],                   style=tdc),
            html.Td(r["Completed"],                  style=tdc),
            html.Td(
                html.Span(f"{r['Completion %']}%",
                          style={"fontWeight":"bold",
                                 "color": _RAG_C[_pvc_rag(r["Completion %"])]})),
            html.Td(rag_badge(_pvc_rag(r["Completion %"]))),
            html.Td(r["SP Assigned"],                style=tdc),
            html.Td(r["SP Completed"],               style=tdc),
            html.Td(
                html.Span(f"{r['VV %']}%",
                          style={"fontWeight":"bold",
                                 "color": _RAG_C[_vv_rag(r["VV %"])]})),
            html.Td(rag_badge(_vv_rag(r["VV %"]))),
            html.Td(f"{r['Hours Logged']:.1f}h",     style=tdc),
        ], style={"borderBottom": "1px solid #f5f5f5"}))

    rag_table = html.Table(
        [html.Thead(html.Tr([
            html.Th("Sprint",         style=th),
            html.Th("Board",          style=th),
            html.Th("Start Date",     style=th),
            html.Th("End Date",       style=th),
            html.Th("Assigned",       style=th),
            html.Th("Completed",      style=th),
            html.Th("Completion %",   style=th),
            html.Th("RAG",            style=th),
            html.Th("SP Assigned",    style=th),
            html.Th("SP Completed",   style=th),
            html.Th("Velocity Var %", style=th),
            html.Th("Vel. RAG",       style=th),
            html.Th("Hours Logged",   style=th),
        ]))] + [html.Tbody(t_rows)],
        style={"borderCollapse": "collapse", "width": "100%",
               "fontFamily": "Arial", "border": "1px solid #e0e0e0"})

    # ── Individual assignee × sprint ticket breakdown ─────────────────────────
    # df already contains one row per ticket × sprint × assignee
    th_t = {"padding": "7px 10px", "background": "#2c3e50", "color": "#fff",
            "fontSize": 11, "fontWeight": "bold", "whiteSpace": "nowrap",
            "textAlign": "center"}

    def _done_style(status):
        if status in DONE_STATUSES:
            return {"color": "#27AE60", "fontWeight": "bold", "fontSize": 11}
        return {"color": "#E74C3C", "fontSize": 11}

    ticket_rows = []
    for _, r in df.sort_values(["IssueAssignee", "SprintStart", "IssueKey"]).iterrows():
        ticket_rows.append(html.Tr([
            html.Td(str(r.get("IssueAssignee", "—")),
                    style={"padding": "6px 10px", "fontSize": 11, "whiteSpace": "nowrap"}),
            html.Td(str(r.get("SprintName", "—")),
                    style={"padding": "6px 10px", "fontSize": 11, "whiteSpace": "nowrap",
                           "color": "#555"}),
            html.Td(str(r.get("IssueKey", "—")),
                    style={"padding": "6px 10px", "fontSize": 11, "whiteSpace": "nowrap",
                           "fontFamily": "monospace", "color": "#1a6da3"}),
            html.Td(str(r.get("IssueType", "—")),
                    style={"textAlign": "center", "padding": "6px 10px", "fontSize": 11}),
            html.Td(str(r.get("Priority", "—")),
                    style={"textAlign": "center", "padding": "6px 10px", "fontSize": 11}),
            html.Td(html.Span(str(r.get("CurrentStatus", "—")),
                              style=_done_style(str(r.get("CurrentStatus", "")))),
                    style={"textAlign": "center", "padding": "6px 10px"}),
            html.Td(str(r.get("StoryPoints", 0)),
                    style={"textAlign": "center", "padding": "6px 10px", "fontSize": 11}),
            html.Td(f"{r.get('HoursLogged', 0):.1f}h",
                    style={"textAlign": "center", "padding": "6px 10px", "fontSize": 11}),
        ], style={"borderBottom": "1px solid #f0f0f0"}))

    ticket_table = html.Table(
        [html.Thead(html.Tr([
            html.Th("Assignee",    style=th_t),
            html.Th("Sprint",      style=th_t),
            html.Th("Ticket",      style=th_t),
            html.Th("Type",        style=th_t),
            html.Th("Priority",    style=th_t),
            html.Th("Status",      style=th_t),
            html.Th("SP",          style=th_t),
            html.Th("Hours",       style=th_t),
        ]))] + [html.Tbody(ticket_rows)],
        style={"borderCollapse": "collapse", "width": "100%",
               "fontFamily": "Arial", "border": "1px solid #e0e0e0"})

    individual_section = html.Div([
        html.H5(f"Individual Tickets  ({len(df)} rows)",
                style={"fontFamily": "Arial", "color": "#2c3e50",
                       "marginBottom": 8, "marginTop": 20}),
        html.Div(ticket_table, style={"overflowX": "auto",
                                      "maxHeight": 500, "overflowY": "auto"}),
    ], style={"marginTop": 12})

    # ── Individual performance: comparison chart + per-sprint tiles ──────────
    recent_sprints = (sm.sort_values("SprintStart", ascending=False)["Sprint"]
                      .tolist()[:4])

    # Cross-sprint comparison: one chart, x = person, bars = sprint
    cmp_fig = _chart_individuals_by_sprint(df, list(reversed(recent_sprints)))
    indiv_cmp_section = html.Div()
    if cmp_fig:
        indiv_cmp_section = html.Div([
            html.H5("Individual Comparison — Completed Tickets across Sprints",
                    style={"fontFamily": "Arial", "color": "#2c3e50", "marginBottom": 8}),
            dcc.Graph(figure=cmp_fig, config={"displayModeBar": False}),
        ], style={"marginBottom": 20})

    # Per-sprint breakdown tiles (one tile per sprint)
    indiv_tiles = []
    for sname in recent_sprints:
        fig = _chart_individual_sprint(df, sname)
        if fig:
            indiv_tiles.append(
                html.Div(dcc.Graph(figure=fig, config={"displayModeBar": False}),
                         style={"flex": "1 1 45%", "minWidth": 0}))

    indiv_sprint_section = html.Div()
    if indiv_tiles:
        indiv_sprint_section = html.Div([
            html.H5("Individual Performance — Per Sprint Breakdown",
                    style={"fontFamily": "Arial", "color": "#2c3e50", "marginBottom": 8}),
            html.Div(indiv_tiles,
                     style={"display": "flex", "flexWrap": "wrap", "gap": 12}),
        ], style={"marginBottom": 20})

    return html.Div([
        html.H4("Sprint — Delivery Metrics",
                style={"fontFamily": "Arial", "color": "#1a6da3", "marginBottom": 16}),
        kpi_row,
        charts_row1,
        charts_row2,
        charts_row3,
        indiv_cmp_section,
        indiv_sprint_section,
        weighted_section,
        html.H5("Sprint-by-Sprint RAG",
                style={"fontFamily": "Arial", "color": "#2c3e50", "marginBottom": 8}),
        html.Div(rag_table, style={"overflowX": "auto"}),
        individual_section,
    ])


def _month_rag_badge(value, rag_fn):
    """Compute and render a RAG badge from a numeric value + a rag_fn."""
    try:
        rag = rag_fn(float(value))
    except Exception:
        rag = None
    return rag_badge(rag)


def render_billability_detail(customer_key: str) -> html.Div:
    """
    Month-by-month billability view:
      • KPI summary tiles for the latest month
      • Trend charts (headcount + hours)
      • Month-wise table (Additions / Exits highlighted)
      • Joiner / leaver detail per month
    """
    c = CUSTOMER_MAP.get(customer_key)
    if not c or not c["client_id"]:
        return html.Div("No data.", style={"color": "#888"})

    conn   = get_conn()
    months = get_monthly_resource_breakdown(conn, customer_key)
    conn.close()

    if not months:
        return html.Div("No resource allocation data found.", style={"color": "#888", "padding": 40})

    color   = KPI_CATALOG["billability"]["color"]
    latest  = months[-1]

    # ── KPI tiles ─────────────────────────────────────────────────────────────
    def _tile(label, value, sub="", color_v="#2c3e50"):
        return html.Div([
            html.Div(str(value), style={"fontSize": 26, "fontWeight": "bold",
                                        "color": color_v, "lineHeight": "1.1"}),
            html.Div(label,      style={"fontSize": 11, "color": "#888", "marginTop": 3}),
            html.Div(sub,        style={"fontSize": 10, "color": "#aaa", "marginTop": 2}),
        ], style={"background": "#f8f9fa", "borderRadius": 8, "padding": "12px 16px",
                  "textAlign": "center", "flex": 1, "minWidth": 110,
                  "border": "1px solid #e0e0e0"})

    bp_color = (_RAG_C["Green"] if latest["billing_pct"] >= 100
                else (_RAG_C["Amber"] if latest["billing_pct"] >= 90 else _RAG_C["Red"]))
    br_color = (_RAG_C["Green"] if latest["bench_pct"] <= 10
                else (_RAG_C["Amber"] if latest["bench_pct"] <= 20 else _RAG_C["Red"]))
    hr_color = (_RAG_C["Green"] if latest["avg_hours_fte"] >= 140
                else (_RAG_C["Amber"] if latest["avg_hours_fte"] >= 120 else _RAG_C["Red"]))

    tiles = html.Div([
        _tile("Target Headcount",  latest["target"],                        latest["label"]),
        _tile("Billing Count",     latest["billing_count"],                  latest["label"]),
        _tile("Billing %",         f"{latest['billing_pct']}%",              "vs target", bp_color),
        _tile("Bench Count",       latest["bench_count"],                    latest["label"]),
        _tile("Bench Rate",        f"{latest['bench_pct']}%",                "of headcount", br_color),
        _tile("Hrs / FTE",         f"{latest['avg_hours_fte']}h",            latest["label"], hr_color),
        _tile("Total Hrs Billed",  f"{latest['total_hours']}h",              latest["label"]),
    ], style={"display": "flex", "gap": 10, "marginBottom": 20, "flexWrap": "wrap"})

    # ── Trend charts ──────────────────────────────────────────────────────────
    labels           = [m["label"]             for m in months]
    targets          = [m["target"]            for m in months]
    billings         = [m["billing_count"]     for m in months]
    benches          = [m["bench_count"]       for m in months]
    hours_list       = [m["total_hours"]       for m in months]
    all_logged_list  = [m["all_logged_hours"]  for m in months]
    expected_list    = [m["expected_hours"]    for m in months]
    hpfte_list       = [m["avg_hours_fte"]     for m in months]

    fig_hc = go.Figure()
    fig_hc.add_bar(x=labels, y=targets,   name="Target",   marker_color="#4e79a7",
                   text=targets,  textposition="outside")
    fig_hc.add_bar(x=labels, y=billings,  name="Billing",  marker_color="#59a14f",
                   text=billings, textposition="outside")
    fig_hc.add_bar(x=labels, y=benches,   name="Bench",    marker_color="#e15759",
                   text=benches,  textposition="outside")
    fig_hc.update_layout(dict(plot_bgcolor="#fff", paper_bgcolor="#fff",
                              font=dict(family="Arial", size=11), height=300,
                              margin=dict(t=45, b=60, l=40, r=10)),
                         barmode="group",
                         title="Headcount — Target vs Billing vs Bench",
                         yaxis_title="People", legend=dict(orientation="h", y=1.1))
    fig_hc.update_xaxes(tickangle=-20)

    fig_hrs = go.Figure()
    fig_hrs.add_bar(x=labels, y=expected_list, name="Expected Hours",
                    marker_color="#bab0ac", text=expected_list, textposition="outside")
    fig_hrs.add_bar(x=labels, y=hours_list, name="Billed Hours (SOW)",
                    marker_color="#f28e2b", text=hours_list, textposition="outside")
    fig_hrs.add_bar(x=labels, y=all_logged_list, name="All Logged Hours",
                    marker_color="#59a14f", text=all_logged_list, textposition="outside")
    fig_hrs.add_scatter(x=labels, y=hpfte_list, name="Hrs/FTE",
                        mode="lines+markers+text",
                        text=[f"{v}h" for v in hpfte_list],
                        textposition="top center",
                        yaxis="y2", marker=dict(color="#4e79a7", size=8),
                        line=dict(color="#4e79a7", width=2))
    fig_hrs.update_layout(
        dict(plot_bgcolor="#fff", paper_bgcolor="#fff",
             font=dict(family="Arial", size=11), height=300,
             margin=dict(t=45, b=60, l=40, r=50)),
        barmode="group",
        title="Expected vs Logged Hours per Month",
        yaxis=dict(title="Hours"),
        yaxis2=dict(title="Hrs/FTE", overlaying="y", side="right", showgrid=False),
        legend=dict(orientation="h", y=1.1),
    )
    fig_hrs.update_xaxes(tickangle=-20)

    charts = html.Div([
        html.Div(dcc.Graph(figure=fig_hc,  config={"displayModeBar": False}),
                 style={"flex": 1, "minWidth": 0}),
        html.Div(dcc.Graph(figure=fig_hrs, config={"displayModeBar": False}),
                 style={"flex": 1, "minWidth": 0}),
    ], style={"display": "flex", "gap": 12, "marginBottom": 16})

    # ── YTD Comparison: first month vs latest month ───────────────────────────
    first  = months[0]
    hc_delta = latest["target"] - first["target"]

    def _delta(val, positive_good=True):
        if val == 0:
            return html.Span("—", style={"color": "#aaa"})
        arrow   = "▲" if val > 0 else "▼"
        color_v = (_RAG_C["Green"] if val > 0 else _RAG_C["Red"]) if positive_good \
                  else (_RAG_C["Red"] if val > 0 else _RAG_C["Green"])
        return html.Span(f"{arrow} {abs(val):.1f}",
                         style={"color": color_v, "fontWeight": "bold", "fontSize": 12})

    def _cmp_row(label, v_first, v_latest, fmt=lambda x: str(x), positive_good=True):
        delta_val = (v_latest - v_first) if isinstance(v_latest, (int, float)) else 0
        return html.Tr([
            html.Td(label,             style={"padding": "7px 14px", "fontSize": 11,
                                              "fontWeight": "bold", "color": "#555"}),
            html.Td(fmt(v_first),      style={"textAlign": "center", "padding": "7px 10px",
                                              "fontSize": 12, "fontWeight": "bold"}),
            html.Td(fmt(v_latest),     style={"textAlign": "center", "padding": "7px 10px",
                                              "fontSize": 12, "fontWeight": "bold"}),
            html.Td(_delta(delta_val, positive_good),
                                       style={"textAlign": "center", "padding": "7px 10px"}),
        ], style={"borderBottom": "1px solid #f0f0f0"})

    cmp_th = {"padding": "8px 14px", "background": "#1a5276", "color": "#fff",
              "fontSize": 11, "fontWeight": "bold", "textAlign": "center"}
    cmp_table = html.Table([
        html.Thead(html.Tr([
            html.Th("Metric",           style={**cmp_th, "textAlign": "left"}),
            html.Th(first["label"],     style=cmp_th),
            html.Th(latest["label"],    style=cmp_th),
            html.Th("Change",           style=cmp_th),
        ])),
        html.Tbody([
            _cmp_row("Headcount (billed)", first["billing_count"],  latest["billing_count"],
                     positive_good=True),
            _cmp_row("Billing %",          first["billing_pct"],    latest["billing_pct"],
                     fmt=lambda x: f"{x}%", positive_good=True),
            _cmp_row("Total Hrs Billed",   first["total_hours"],    latest["total_hours"],
                     positive_good=True),
            _cmp_row("Hrs / FTE",          first["avg_hours_fte"],  latest["avg_hours_fte"],
                     fmt=lambda x: f"{x}h", positive_good=True),
            _cmp_row("Team Exits (exits in period)",
                     0, sum(m["exits"] for m in months),
                     positive_good=False),
        ]),
    ], style={"borderCollapse": "collapse", "width": "100%",
              "fontFamily": "Arial", "border": "1px solid #e0e0e0"})

    note_text = (
        f"⚠  Headcount moved from {first['billing_count']} ({first['label']}) "
        f"to {latest['billing_count']} ({latest['label']}) due to "
        f"{sum(m['exits'] for m in months)} resource exit(s) — contract endings, not bench. "
        "Billing rate remained 100% throughout."
    ) if hc_delta < 0 else (
        f"✅  Headcount stable / growing: {first['billing_count']} → {latest['billing_count']}. "
        "Billing rate 100% maintained."
    )

    comparison_section = html.Div([
        html.H5("YTD Comparison — Start of Year vs Current",
                style={"fontFamily": "Arial", "color": "#2c3e50", "marginBottom": 8}),
        html.Div(cmp_table, style={"overflowX": "auto", "marginBottom": 8}),
        html.Div(note_text,
                 style={"fontSize": 11, "color": "#555", "fontStyle": "italic",
                        "padding": "6px 10px", "background": "#f8f9fa",
                        "border": "1px solid #e0e0e0", "borderRadius": 4,
                        "marginBottom": 20}),
    ])

    # ── Month-wise table ──────────────────────────────────────────────────────
    th = {"padding": "8px 12px", "background": "#1a5276", "color": "#fff",
          "fontSize": 11, "fontWeight": "bold", "whiteSpace": "nowrap",
          "textAlign": "center"}
    tdc = {"textAlign": "center", "padding": "7px 10px", "fontSize": 11}
    tdl = {"padding": "7px 12px", "fontSize": 11, "whiteSpace": "nowrap"}

    bill_rag  = KPI_CATALOG["billability"]["parameters"]
    _b_bill   = next(p["rag_fn"] for p in bill_rag if p["key"] == "billing_count")
    _b_bench  = next(p["rag_fn"] for p in bill_rag if p["key"] == "bench_rate")
    _b_hours  = next(p["rag_fn"] for p in bill_rag if p["key"] == "billable_hours")

    t_rows = []
    for m in reversed(months):
        add_style  = {"color": "#27AE60", "fontWeight": "bold"} if m["additions"] else {}
        exit_style = {"color": "#E74C3C", "fontWeight": "bold"} if m["exits"]     else {}
        t_rows.append(html.Tr([
            html.Td(m["label"],                       style={**tdl, "fontWeight": "bold"}),
            html.Td(m["target"],                      style=tdc),
            html.Td(m["billing_count"],               style=tdc),
            html.Td(f"{m['billing_pct']}%",           style=tdc),
            html.Td(_month_rag_badge(m["billing_pct"],  _b_bill)),
            html.Td(m["bench_count"],                 style=tdc),
            html.Td(f"{m['bench_pct']}%",             style=tdc),
            html.Td(_month_rag_badge(m["bench_pct"],    _b_bench)),
            html.Td(m["total_hours"],                 style=tdc),
            html.Td(f"{m['avg_hours_fte']}h",         style=tdc),
            html.Td(_month_rag_badge(m["avg_hours_fte"], _b_hours)),
            html.Td(html.Span(f"+{m['additions']}" if m["additions"] else "—",
                              style=add_style),  style=tdc),
            html.Td(html.Span(f"-{m['exits']}"   if m["exits"]     else "—",
                              style=exit_style), style=tdc),
        ], style={"borderBottom": "1px solid #f0f0f0"}))

    table = html.Table(
        [html.Thead(html.Tr([
            html.Th("Month",       style=th),
            html.Th("Target HC",   style=th),
            html.Th("Billing",     style=th),
            html.Th("Billing %",   style=th),
            html.Th("RAG",         style=th),
            html.Th("Bench",       style=th),
            html.Th("Bench %",     style=th),
            html.Th("RAG",         style=th),
            html.Th("Total Hrs",   style=th),
            html.Th("Hrs/FTE",     style=th),
            html.Th("RAG",         style=th),
            html.Th("Additions",   style={**th, "background": "#1e8449"}),
            html.Th("Exits",       style={**th, "background": "#922b21"}),
        ]))] + [html.Tbody(t_rows)],
        style={"borderCollapse": "collapse", "width": "100%",
               "fontFamily": "Arial", "border": "1px solid #e0e0e0"})

    # ── Joiner / leaver detail ────────────────────────────────────────────────
    people_sections = []
    for m in reversed(months):
        if not m["joiners"] and not m["leavers"]:
            continue
        items = []
        for j in m["joiners"]:
            items.append(html.Div([
                html.Span("▲ ", style={"color": "#27AE60", "fontWeight": "bold"}),
                html.Span(f"{j['name']}",
                          style={"fontWeight": "bold", "fontSize": 12}),
                html.Span(f"  —  {j['project']}  (from {j['date']})",
                          style={"fontSize": 11, "color": "#555"}),
            ], style={"marginBottom": 4}))
        for lv in m["leavers"]:
            reason_txt = f"  [{lv['reason']}]" if lv.get("reason") else ""
            items.append(html.Div([
                html.Span("▼ ", style={"color": "#E74C3C", "fontWeight": "bold"}),
                html.Span(f"{lv['name']}",
                          style={"fontWeight": "bold", "fontSize": 12}),
                html.Span(f"  —  {lv['project']}  (until {lv['date']})",
                          style={"fontSize": 11, "color": "#555"}),
                html.Span(reason_txt,
                          style={"fontSize": 11, "color": "#E74C3C", "fontStyle": "italic"}),
            ], style={"marginBottom": 4}))
        people_sections.append(html.Div([
            html.Div(m["label"],
                     style={"fontWeight": "bold", "fontSize": 13, "color": color,
                            "marginBottom": 6, "borderBottom": "1px solid #eee",
                            "paddingBottom": 4}),
            html.Div(items),
        ], style={"marginBottom": 16}))

    return html.Div([
        html.H4("Billability — Month-wise Analysis",
                style={"fontFamily": "Arial", "color": color, "marginBottom": 16}),
        tiles,
        charts,
        comparison_section,
        html.H5("Month-by-Month Breakdown",
                style={"fontFamily": "Arial", "color": "#2c3e50", "marginBottom": 8}),
        html.Div(table, style={"overflowX": "auto", "marginBottom": 20}),
        html.H5("Additions & Exits by Month",
                style={"fontFamily": "Arial", "color": "#2c3e50", "marginBottom": 8}),
        html.Div(people_sections if people_sections
                 else html.Div("No additions or exits in this period.",
                               style={"color": "#888", "fontSize": 12})),
    ])


def render_team_detail(customer_key: str) -> html.Div:
    """
    Month-by-month team health view:
      • KPI summary tiles
      • Headcount trend chart (stacked: stable + additions - exits)
      • Attrition % trend with RAG zones
      • Month-wise table with RAG per metric
      • Joiner / leaver detail
    """
    c = CUSTOMER_MAP.get(customer_key)
    if not c or not c["client_id"]:
        return html.Div("No data.", style={"color": "#888"})

    conn   = get_conn()
    months = get_monthly_resource_breakdown(conn, customer_key)
    conn.close()

    if not months:
        return html.Div("No resource allocation data found.",
                        style={"color": "#888", "padding": 40})

    color  = KPI_CATALOG["team"]["color"]
    latest = months[-1]

    # ── KPI tiles ─────────────────────────────────────────────────────────────
    def _tile(label, value, sub="", color_v="#2c3e50"):
        return html.Div([
            html.Div(str(value), style={"fontSize": 26, "fontWeight": "bold",
                                        "color": color_v, "lineHeight": "1.1"}),
            html.Div(label, style={"fontSize": 11, "color": "#888", "marginTop": 3}),
            html.Div(sub,   style={"fontSize": 10, "color": "#aaa", "marginTop": 2}),
        ], style={"background": "#f8f9fa", "borderRadius": 8, "padding": "12px 16px",
                  "textAlign": "center", "flex": 1, "minWidth": 110,
                  "border": "1px solid #e0e0e0"})

    total_exits     = sum(m["exits"]     for m in months)
    total_additions = sum(m["additions"] for m in months)
    avg_attrition   = round(sum(m["attrition_pct"] for m in months) / len(months), 2)
    att_color = (_RAG_C["Green"] if avg_attrition <= 1.5
                 else (_RAG_C["Amber"] if avg_attrition <= 2.5 else _RAG_C["Red"]))

    tiles = html.Div([
        _tile("Current Headcount",   latest["target"]),
        _tile("Total Additions",     total_additions, "in period", _RAG_C["Green"]),
        _tile("Total Exits",         total_exits,     "in period",
              _RAG_C["Red"] if total_exits > 0 else _RAG_C["Green"]),
        _tile("Avg Monthly Attrition", f"{avg_attrition}%", "over period", att_color),
        _tile("Active this Month",   latest["billing_count"], latest["label"]),
    ], style={"display": "flex", "gap": 10, "marginBottom": 20, "flexWrap": "wrap"})

    # ── Charts ────────────────────────────────────────────────────────────────
    labels     = [m["label"]         for m in months]
    targets    = [m["target"]        for m in months]
    additions  = [m["additions"]     for m in months]
    exits      = [-m["exits"]        for m in months]   # negative for visual
    attritions = [m["attrition_pct"] for m in months]

    fig_hc = go.Figure()
    fig_hc.add_bar(x=labels, y=targets,   name="Headcount",  marker_color="#4e79a7",
                   text=targets, textposition="outside")
    fig_hc.add_bar(x=labels, y=additions, name="Additions",  marker_color="#59a14f",
                   text=[f"+{v}" for v in additions], textposition="outside")
    fig_hc.add_bar(x=labels, y=exits,     name="Exits",      marker_color="#e15759",
                   text=[str(v) for v in exits], textposition="outside")
    fig_hc.update_layout(dict(plot_bgcolor="#fff", paper_bgcolor="#fff",
                              font=dict(family="Arial", size=11), height=300,
                              margin=dict(t=45, b=60, l=40, r=10)),
                         barmode="overlay",
                         title="Headcount + Additions & Exits per Month",
                         yaxis_title="People",
                         legend=dict(orientation="h", y=1.1))
    fig_hc.update_xaxes(tickangle=-20)

    fig_att = go.Figure()
    fig_att.add_hrect(y0=0,   y1=1.5, fillcolor="#d5f5e3", opacity=0.35, line_width=0)
    fig_att.add_hrect(y0=1.5, y1=2.5, fillcolor="#fdebd0", opacity=0.35, line_width=0)
    fig_att.add_hrect(y0=2.5, y1=max(max(attritions) + 1, 4),
                      fillcolor="#fadbd8", opacity=0.35, line_width=0)
    att_colors = [(_RAG_C["Green"] if v <= 1.5 else (_RAG_C["Amber"] if v <= 2.5
                   else _RAG_C["Red"])) for v in attritions]
    fig_att.add_scatter(x=labels, y=attritions,
                        mode="lines+markers+text",
                        text=[f"{v}%" for v in attritions],
                        textposition="top center",
                        marker=dict(color=att_colors, size=9),
                        line=dict(color="#4e79a7", width=2), name="Attrition %")
    fig_att.update_layout(dict(plot_bgcolor="#fff", paper_bgcolor="#fff",
                               font=dict(family="Arial", size=11), height=300,
                               margin=dict(t=45, b=60, l=40, r=10)),
                          title="Monthly Attrition %  (Green ≤1.5%  Amber ≤2.5%  Red >2.5%)",
                          yaxis=dict(title="%", range=[0, max(max(attritions) + 1, 4)]),
                          xaxis_title="Month")
    fig_att.update_xaxes(tickangle=-20)

    charts = html.Div([
        html.Div(dcc.Graph(figure=fig_hc,  config={"displayModeBar": False}),
                 style={"flex": 1, "minWidth": 0}),
        html.Div(dcc.Graph(figure=fig_att, config={"displayModeBar": False}),
                 style={"flex": 1, "minWidth": 0}),
    ], style={"display": "flex", "gap": 12, "marginBottom": 16})

    # ── Month-wise table ──────────────────────────────────────────────────────
    th = {"padding": "8px 12px", "background": "#1e8449", "color": "#fff",
          "fontSize": 11, "fontWeight": "bold", "whiteSpace": "nowrap",
          "textAlign": "center"}
    tdc = {"textAlign": "center", "padding": "7px 10px", "fontSize": 11}
    tdl = {"padding": "7px 12px", "fontSize": 11, "whiteSpace": "nowrap"}

    _t_att = next(p["rag_fn"] for p in KPI_CATALOG["team"]["parameters"]
                  if p["key"] == "monthly_attrition")

    t_rows = []
    for m in reversed(months):
        add_s  = {"color": "#27AE60", "fontWeight": "bold"} if m["additions"] else {}
        exit_s = {"color": "#E74C3C", "fontWeight": "bold"} if m["exits"]     else {}
        t_rows.append(html.Tr([
            html.Td(m["label"],                  style={**tdl, "fontWeight": "bold"}),
            html.Td(m["target"],                 style=tdc),
            html.Td(html.Span(f"+{m['additions']}" if m["additions"] else "—",
                              style=add_s),  style=tdc),
            html.Td(html.Span(f"-{m['exits']}"   if m["exits"]     else "—",
                              style=exit_s), style=tdc),
            html.Td(m["target"] + m["additions"] - m["exits"],   style=tdc),
            html.Td(f"{m['attrition_pct']}%",   style=tdc),
            html.Td(_month_rag_badge(m["attrition_pct"], _t_att)),
            html.Td(f"{m['billing_count']}",     style=tdc),
            html.Td(f"{m['total_hours']}h",      style=tdc),
        ], style={"borderBottom": "1px solid #f0f0f0"}))

    table = html.Table(
        [html.Thead(html.Tr([
            html.Th("Month",            style=th),
            html.Th("Headcount (SOM)",  style=th),
            html.Th("Additions",        style={**th, "background": "#1a6da3"}),
            html.Th("Exits",            style={**th, "background": "#922b21"}),
            html.Th("Headcount (EOM)",  style=th),
            html.Th("Attrition %",      style=th),
            html.Th("RAG",              style=th),
            html.Th("Active / Billing", style=th),
            html.Th("Hours Billed",     style=th),
        ]))] + [html.Tbody(t_rows)],
        style={"borderCollapse": "collapse", "width": "100%",
               "fontFamily": "Arial", "border": "1px solid #e0e0e0"})

    # ── People detail per month ───────────────────────────────────────────────
    people_sections = []
    for m in reversed(months):
        if not m["joiners"] and not m["leavers"]:
            continue
        items = []
        for j in m["joiners"]:
            items.append(html.Div([
                html.Span("▲ JOINED  ", style={"color": "#27AE60", "fontWeight": "bold",
                                                "fontSize": 11}),
                html.Span(f"{j['name']}",
                          style={"fontWeight": "bold", "fontSize": 12}),
                html.Span(f"  —  {j['project']}  (effective {j['date']})",
                          style={"fontSize": 11, "color": "#555"}),
            ], style={"marginBottom": 5}))
        for lv in m["leavers"]:
            reason_txt = f"  [{lv['reason']}]" if lv.get("reason") else ""
            items.append(html.Div([
                html.Span("▼ EXITED  ", style={"color": "#E74C3C", "fontWeight": "bold",
                                                "fontSize": 11}),
                html.Span(f"{lv['name']}",
                          style={"fontWeight": "bold", "fontSize": 12}),
                html.Span(f"  —  {lv['project']}  (last day {lv['date']})",
                          style={"fontSize": 11, "color": "#555"}),
                html.Span(reason_txt,
                          style={"fontSize": 11, "color": "#E74C3C", "fontStyle": "italic"}),
            ], style={"marginBottom": 5}))
        people_sections.append(html.Div([
            html.Div(m["label"],
                     style={"fontWeight": "bold", "fontSize": 13, "color": color,
                            "marginBottom": 6, "borderBottom": "1px solid #eee",
                            "paddingBottom": 4}),
            html.Div(items),
        ], style={"marginBottom": 18,
                  "background": "#fafafa", "borderRadius": 6,
                  "padding": "10px 14px", "border": "1px solid #e8e8e8"}))

    return html.Div([
        html.H4("Team — Month-wise Analysis",
                style={"fontFamily": "Arial", "color": color, "marginBottom": 16}),
        tiles,
        charts,
        html.H5("Month-by-Month Headcount Table",
                style={"fontFamily": "Arial", "color": "#2c3e50", "marginBottom": 8}),
        html.Div(table, style={"overflowX": "auto", "marginBottom": 20}),
        html.H5("Additions & Exits Detail",
                style={"fontFamily": "Arial", "color": "#2c3e50", "marginBottom": 8}),
        html.Div(people_sections if people_sections
                 else html.Div("No movement recorded in this period.",
                               style={"color": "#888", "fontSize": 12})),
    ])


def render_category_detail(customer_key: str, cat_key: str,
                            filter_state: dict) -> html.Div:
    """Dispatcher: Sprint / Team / Billability → detailed views; others → parameter table."""
    if cat_key == "sprint":
        return render_sprint_detail(customer_key, filter_state)
    if cat_key == "billability":
        return render_billability_detail(customer_key)
    if cat_key == "team":
        return render_team_detail(customer_key)

    # Generic: full parameter table for other categories
    c = CUSTOMER_MAP.get(customer_key)
    if not c:
        return html.Div()
    scores = compute_customer_scores(customer_key, **{
        k: filter_state.get(k) for k in
        ("sprint_ids","board_ids","assignee","priorities","start_date","end_date")
    })
    cat_score = (scores or {}).get("category_scores", {}).get(cat_key, {})
    cat_def   = KPI_CATALOG[cat_key]
    return html.Div([
        html.H4(f"{cat_def['label']} — Metrics Detail",
                style={"fontFamily":"Arial","color":cat_def["color"],"marginBottom":16}),
        _render_category_section(cat_key, cat_def, cat_score),
    ])


# ─── App layout ───────────────────────────────────────────────────────────────

_btn_link = {"background": "none", "border": "none", "padding": "0",
             "color": "#2c7be5", "cursor": "pointer", "fontSize": 11,
             "textDecoration": "underline"}

_customer_opts = [{"label": "All Customers", "value": "__all__"}] + \
                 [{"label": c["name"],        "value": c["key"]} for c in CUSTOMERS]

_metric_opts = [{"label": KPI_CATALOG[k]["label"], "value": k} for k in CATEGORY_ORDER]

def _submetric_opts(metric_keys: list) -> list:
    opts = []
    for k in (metric_keys or CATEGORY_ORDER):
        if k in KPI_CATALOG:
            for p in KPI_CATALOG[k]["parameters"]:
                opts.append({"label": f"{KPI_CATALOG[k]['label']} › {p['label']}",
                              "value": p["key"]})
    return opts

app = Dash(__name__, suppress_callback_exceptions=True)
app.title = "Delivery Metrics Dashboard"

app.layout = html.Div([
    dcc.Location(id="url", refresh=False),
    dcc.Store(id="store-customer",  data="__all__"),
    dcc.Store(id="store-filter",    data={}),
    dcc.Store(id="store-category",  data=None),
    dcc.Store(id="store-refresh",   data=0),

    # ── App header ─────────────────────────────────────────────────────────
    html.Div([
        html.Div([
            html.H1("Delivery Metrics",
                    style={"margin": 0, "fontSize": 20, "color": "#fff",
                           "fontFamily": "Arial", "fontWeight": "bold"}),
            html.Span("powered by Jira",
                      style={"fontSize": 11, "color": "#aed6f1", "marginLeft": 12}),
        ], style={"display": "flex", "alignItems": "baseline"}),
        html.Div([
            html.Button("← Overview",  id="btn-back-overview", n_clicks=0,
                        style={"display": "none", "marginRight": 8,
                               "padding": "5px 14px", "fontSize": 12,
                               "borderRadius": 4, "border": "1px solid #aed6f1",
                               "background": "transparent", "color": "#fff", "cursor": "pointer"}),
            html.Button("← Summary",   id="btn-back-summary", n_clicks=0,
                        style={"display": "none", "marginRight": 8,
                               "padding": "5px 14px", "fontSize": 12,
                               "borderRadius": 4, "border": "1px solid #aed6f1",
                               "background": "transparent", "color": "#fff", "cursor": "pointer"}),
            html.Button("Summary",     id="nav-summary", n_clicks=0,
                        style={"marginRight": 8, "padding": "5px 14px", "fontSize": 12,
                               "borderRadius": 4, "border": "1px solid #aed6f1",
                               "background": "transparent", "color": "#fff", "cursor": "pointer"}),
            html.Button("⚙ Admin",    id="nav-admin", n_clicks=0,
                        style={"padding": "5px 14px", "fontSize": 12,
                               "borderRadius": 4, "border": "1px solid #f39c12",
                               "background": "transparent", "color": "#f39c12", "cursor": "pointer"}),
        ], style={"display": "flex", "alignItems": "center"}),
    ], style={"display": "flex", "justifyContent": "space-between", "alignItems": "center",
              "background": "#2c3e50", "padding": "12px 24px",
              "borderBottom": "3px solid #1a6da3"}),

    # ── Global filter bar ─────────────────────────────────────────────────
    html.Div([
        # Customer
        html.Div([
            html.Label("Customer", style={"fontWeight": "bold", "fontSize": 11,
                                          "color": "#555", "display": "block",
                                          "marginBottom": 3}),
            dcc.Dropdown(id="dd-customer", options=_customer_opts, value="__all__",
                         clearable=False, style={"width": 180, "fontSize": 12}),
        ], style={"marginRight": 10}),

        # Metric category
        html.Div([
            html.Label("Metric", style={"fontWeight": "bold", "fontSize": 11,
                                        "color": "#555", "display": "block",
                                        "marginBottom": 3}),
            dcc.Dropdown(id="dd-metric", options=_metric_opts, value=None,
                         multi=True, placeholder="All metrics",
                         style={"width": 220, "fontSize": 12}),
        ], style={"marginRight": 10}),

        # Sub-metric
        html.Div([
            html.Label("Sub-Metric", style={"fontWeight": "bold", "fontSize": 11,
                                            "color": "#555", "display": "block",
                                            "marginBottom": 3}),
            dcc.Dropdown(id="dd-submetric", options=[], value=None,
                         multi=True, placeholder="All sub-metrics",
                         style={"width": 220, "fontSize": 12}),
        ], style={"marginRight": 10}),

        # Board
        html.Div([
            html.Label("Board", style={"fontWeight": "bold", "fontSize": 11,
                                       "color": "#555", "display": "block",
                                       "marginBottom": 3}),
            dcc.Dropdown(id="dd-board", options=[], value=None, multi=True,
                         placeholder="All boards",
                         style={"width": 180, "fontSize": 12}),
        ], style={"marginRight": 10}),

        # Assignee
        html.Div([
            html.Label("Assignee", style={"fontWeight": "bold", "fontSize": 11,
                                          "color": "#555", "display": "block",
                                          "marginBottom": 3}),
            dcc.Dropdown(id="dd-assignee", options=[], value=None,
                         placeholder="All assignees",
                         style={"width": 180, "fontSize": 12}),
        ], style={"marginRight": 10}),

        # Sprint
        html.Div([
            html.Label("Sprint", style={"fontWeight": "bold", "fontSize": 11,
                                        "color": "#555", "display": "block",
                                        "marginBottom": 3}),
            dcc.Dropdown(id="dd-sprint", options=[], value=None, multi=True,
                         placeholder="All sprints",
                         style={"width": 200, "fontSize": 12}),
        ], style={"marginRight": 10}),

        # Priority
        html.Div([
            html.Label("Priority", style={"fontWeight": "bold", "fontSize": 11,
                                          "color": "#555", "display": "block",
                                          "marginBottom": 3}),
            dcc.Dropdown(id="dd-priority",
                         options=[{"label": p, "value": p}
                                  for p in ["Blocker","Critical","Major","Minor","Trivial"]],
                         value=None, multi=True, placeholder="All",
                         style={"width": 140, "fontSize": 12}),
        ], style={"marginRight": 10}),

        # Date range
        html.Div([
            html.Label("From", style={"fontWeight": "bold", "fontSize": 11,
                                      "color": "#555", "display": "block",
                                      "marginBottom": 3}),
            dcc.DatePickerSingle(id="dp-start",
                                 date=_DEFAULT_START,
                                 clearable=True,
                                 display_format="DD MMM YY",
                                 style={"fontSize": 11}),
        ], style={"marginRight": 6}),
        html.Div([
            html.Label("To", style={"fontWeight": "bold", "fontSize": 11,
                                    "color": "#555", "display": "block",
                                    "marginBottom": 3}),
            dcc.DatePickerSingle(id="dp-end",
                                 date=_TODAY,
                                 clearable=True,
                                 display_format="DD MMM YY",
                                 style={"fontSize": 11}),
        ], style={"marginRight": 10}),

        # Reset
        html.Div([
            html.Label(" ", style={"display": "block", "marginBottom": 3,
                                        "fontSize": 11}),
            html.Button("Reset Filters", id="btn-reset", n_clicks=0,
                        style={"padding": "6px 12px", "fontSize": 11, "borderRadius": 4,
                               "border": "1px solid #ccc", "background": "#fff",
                               "cursor": "pointer"}),
        ]),

        # Refresh
        html.Div([
            html.Label(" ", style={"display": "block", "marginBottom": 3,
                                        "fontSize": 11}),
            html.Button("↻ Refresh", id="btn-refresh", n_clicks=0,
                        style={"padding": "6px 12px", "fontSize": 11, "borderRadius": 4,
                               "border": "1px solid #1a6da3", "background": "#eaf4ff",
                               "color": "#1a6da3", "cursor": "pointer",
                               "fontWeight": "bold"}),
        ], style={"marginLeft": 6}),
    ], style={"display": "flex", "flexWrap": "nowrap", "alignItems": "flex-end",
              "padding": "10px 20px", "background": "#f0f4f8",
              "borderBottom": "1px solid #d0d7de", "overflowX": "auto"}),

    # ── Main content area ─────────────────────────────────────────────────
    dcc.Loading(
        id="loading-page",
        type="circle",
        color="#1a6da3",
        children=html.Div(id="page-content",
                          style={"padding": "20px 24px", "fontFamily": "Arial",
                                 "maxWidth": 1600, "margin": "0 auto"}),
    ),

    # ── Admin panel (hidden by default) ───────────────────────────────────
    html.Div(id="admin-panel", style={"display": "none"}, children=[
        html.Div([
            html.H2("Data Management", style={"margin": "0 0 20px",
                    "fontSize": 18, "color": "#2c3e50"}),

            # ── Row: clients + dates ───────────────────────────────────
            html.Div([
                # Client checkboxes
                html.Div([
                    html.Label("Clients", style={"fontWeight": "bold",
                               "fontSize": 12, "color": "#555",
                               "display": "block", "marginBottom": 8}),
                    dcc.Checklist(
                        id="admin-clients",
                        options=[
                            {"label": " Wolters Kluwer (WK)",  "value": "wk"},
                            {"label": " Learners Digest (LDI)", "value": "ldi"},
                            {"label": " TradePending (TP)",     "value": "tp"},
                        ],
                        value=["wk", "ldi", "tp"],
                        labelStyle={"display": "block", "marginBottom": 6,
                                    "fontSize": 13},
                    ),
                ], style={"marginRight": 40}),

                # Date range
                html.Div([
                    html.Label("Start Date", style={"fontWeight": "bold",
                               "fontSize": 12, "color": "#555",
                               "display": "block", "marginBottom": 6}),
                    dcc.DatePickerSingle(id="admin-start", date=_DEFAULT_START,
                                        display_format="DD MMM YYYY",
                                        style={"fontSize": 12}),
                ], style={"marginRight": 24}),
                html.Div([
                    html.Label("End Date", style={"fontWeight": "bold",
                               "fontSize": 12, "color": "#555",
                               "display": "block", "marginBottom": 6}),
                    dcc.DatePickerSingle(id="admin-end", date=_TODAY,
                                        display_format="DD MMM YYYY",
                                        style={"fontSize": 12}),
                ], style={"marginRight": 40}),

                # Report month (for report generation)
                html.Div([
                    html.Label("Report Month", style={"fontWeight": "bold",
                               "fontSize": 12, "color": "#555",
                               "display": "block", "marginBottom": 6}),
                    dcc.Dropdown(
                        id="admin-report-month",
                        options=[
                            {"label": f"{y}-{m:02d}",
                             "value": f"{y}-{m:02d}"}
                            for y in [2025, 2026]
                            for m in range(1, 13)
                        ],
                        value=__import__("datetime").date.today().strftime("%Y-%m"),
                        clearable=False,
                        style={"width": 130, "fontSize": 12},
                    ),
                ]),
            ], style={"display": "flex", "alignItems": "flex-start",
                      "flexWrap": "wrap", "marginBottom": 24}),

            # ── Action buttons ─────────────────────────────────────────
            html.Div([
                html.Button("🗑  Delete Data",
                            id="btn-admin-delete", n_clicks=0,
                            style={"marginRight": 10, "padding": "8px 18px",
                                   "fontSize": 13, "borderRadius": 4,
                                   "border": "1px solid #e74c3c",
                                   "background": "#fdf2f2", "color": "#e74c3c",
                                   "cursor": "pointer", "fontWeight": "bold"}),
                html.Button("↻  Re-ingest",
                            id="btn-admin-ingest", n_clicks=0,
                            style={"marginRight": 10, "padding": "8px 18px",
                                   "fontSize": 13, "borderRadius": 4,
                                   "border": "1px solid #1a6da3",
                                   "background": "#eaf4ff", "color": "#1a6da3",
                                   "cursor": "pointer", "fontWeight": "bold"}),
                html.Button("🗑 + ↻  Delete & Re-ingest",
                            id="btn-admin-full", n_clicks=0,
                            style={"marginRight": 10, "padding": "8px 18px",
                                   "fontSize": 13, "borderRadius": 4,
                                   "border": "1px solid #8e44ad",
                                   "background": "#f5eeff", "color": "#8e44ad",
                                   "cursor": "pointer", "fontWeight": "bold"}),
                html.Button("📄  Generate Reports",
                            id="btn-admin-reports", n_clicks=0,
                            style={"padding": "8px 18px", "fontSize": 13,
                                   "borderRadius": 4,
                                   "border": "1px solid #27ae60",
                                   "background": "#eafaf1", "color": "#27ae60",
                                   "cursor": "pointer", "fontWeight": "bold"}),
            ], style={"marginBottom": 20}),

            # ── Status + log ───────────────────────────────────────────
            dcc.Loading(type="circle", children=[
                html.Div(id="admin-status",
                         style={"marginBottom": 8, "fontWeight": "bold",
                                "fontSize": 13}),
                html.Pre(id="admin-log",
                         style={"background": "#1e1e1e", "color": "#d4d4d4",
                                "padding": "16px", "borderRadius": 6,
                                "fontSize": 11, "lineHeight": 1.5,
                                "minHeight": 120, "maxHeight": 420,
                                "overflowY": "auto", "whiteSpace": "pre-wrap",
                                "fontFamily": "monospace",
                                "display": "none"}),
            ]),
        ], style={"padding": "24px 28px", "background": "#fff",
                  "borderRadius": 8, "margin": "20px 24px",
                  "boxShadow": "0 2px 8px rgba(0,0,0,.1)",
                  "border": "1px solid #e0e0e0"}),
    ]),

], style={"fontFamily": "Arial", "minHeight": "100vh"})


# ─── Callbacks ────────────────────────────────────────────────────────────────


@app.callback(
    Output("dd-submetric", "options"),
    Output("dd-submetric", "value"),
    Input("dd-metric", "value"),
    prevent_initial_call=False,
)
def update_submetric_opts(metrics):
    return _submetric_opts(metrics or CATEGORY_ORDER), None


@app.callback(
    Output("dd-board",    "options"),
    Output("dd-board",    "value"),
    Output("dd-assignee", "options"),
    Output("dd-assignee", "value"),
    Output("dd-sprint",   "options"),
    Output("dd-sprint",   "value"),
    Output("dp-start",    "date", allow_duplicate=True),
    Output("dp-end",      "date", allow_duplicate=True),
    Input("dd-customer", "value"),
    prevent_initial_call="initial_duplicate",
)
def cascade_filters(customer_key):
    if not customer_key or customer_key == "__all__":
        # Aggregate dropdowns from all customers; date range = full current year.
        board_opts  = []
        assign_opts = []
        sprint_opts = []
        for c in CUSTOMERS:
            if not c["client_id"]:
                continue
            for bid, bname in load_boards(c["client_id"]):
                if not any(o["value"] == bid for o in board_opts):
                    board_opts.append({"label": bname, "value": bid})
            for name in load_assignees(c["client_id"], c["key"]):
                if not any(o["value"] == name for o in assign_opts):
                    assign_opts.append({"label": name, "value": name})
            for sid, sname in load_sprints(c["client_id"]):
                if not any(o["value"] == sid for o in sprint_opts):
                    sprint_opts.append({"label": sname, "value": sid})
        year_start, today = _default_date_range(None)
        return (sorted(board_opts,  key=lambda o: o["label"]), None,
                sorted(assign_opts, key=lambda o: o["label"]), None,
                sprint_opts, None,
                year_start, today)

    c = CUSTOMER_MAP.get(customer_key)
    if not c or not c["client_id"]:
        return [], None, [], None, [], None, _DEFAULT_START, _TODAY

    cid          = c["client_id"]
    board_opts   = [{"label": bn, "value": bi} for bi, bn in load_boards(cid)]
    assign_opts  = [{"label": n,  "value": n}  for n  in load_assignees(cid, customer_key)]
    sprint_opts  = [{"label": sn, "value": si} for si, sn in load_sprints(cid)]
    default_sprs = _default_sprint_names(cid)
    start, end   = _default_date_range(cid)
    return board_opts, None, assign_opts, None, sprint_opts, default_sprs or None, start, end


@app.callback(
    Output("dd-customer", "value"),
    Output("dp-start",    "date"),
    Output("dp-end",      "date"),
    Output("dd-metric",   "value"),
    Output("dd-priority", "value"),
    Input("btn-reset", "n_clicks"),
    prevent_initial_call=True,
)
def reset_filters(_):
    return "__all__", _DEFAULT_START, _TODAY, None, None


# ── Navigation writes to dd-customer (single source of truth) ─────────────────
# dd-customer.value then drives store-customer + cascade_filters downstream.
@app.callback(
    Output("dd-customer", "value", allow_duplicate=True),
    Input({"type": "details-btn",   "key": ALL}, "n_clicks"),
    Input({"type": "customer-link", "key": ALL}, "n_clicks"),
    Input("btn-back-summary",                    "n_clicks"),
    Input("nav-summary",                         "n_clicks"),
    prevent_initial_call=True,
)
def navigate_customer(detail_clicks, link_clicks, back, nav):
    _ = detail_clicks, link_clicks, back, nav
    triggered = ctx.triggered_id
    if triggered in ("btn-back-summary", "nav-summary"):
        return "__all__"
    if isinstance(triggered, dict):
        if triggered.get("type") in ("details-btn", "customer-link"):
            if ctx.triggered[0]["value"]:
                return triggered["key"]
    from dash.exceptions import PreventUpdate
    raise PreventUpdate


# ── dd-customer → store-customer (simple passthrough) ─────────────────────────
@app.callback(
    Output("store-customer", "data"),
    Input("dd-customer", "value"),
    prevent_initial_call=False,
)
def update_customer_store(dd_val):
    return dd_val or "__all__"


@app.callback(
    Output("store-category", "data"),
    Input({"type": "cat-link", "cat": ALL, "cust": ALL}, "n_clicks"),
    Input("btn-back-overview",                            "n_clicks"),
    Input("btn-back-summary",                             "n_clicks"),
    Input("nav-summary",                                  "n_clicks"),
    prevent_initial_call=True,
)
def update_category_store(cat_clicks, back_ov, back_sum, nav_sum):
    _ = cat_clicks, back_ov, back_sum, nav_sum
    triggered = ctx.triggered_id

    if triggered in ("btn-back-overview", "btn-back-summary", "nav-summary"):
        return None

    if isinstance(triggered, dict) and triggered.get("type") == "cat-link":
        if ctx.triggered[0]["value"]:
            return triggered["cat"]

    return None


@app.callback(
    Output("btn-back-summary",  "style"),
    Output("btn-back-overview", "style"),
    Input("store-customer",  "data"),
    Input("store-category",  "data"),
    prevent_initial_call=False,
)
def toggle_nav_buttons(customer_key, cat_key):
    base = {"marginRight": 8, "padding": "5px 14px", "fontSize": 12,
            "borderRadius": 4, "border": "1px solid #aed6f1",
            "background": "transparent", "color": "#fff", "cursor": "pointer"}
    hide = {**base, "display": "none"}
    on_customer  = bool(customer_key and customer_key != "__all__")
    on_category  = bool(on_customer and cat_key)
    # Back to Summary: visible on Screen 2 (overview) and Screen 3 (category)
    back_sum_style  = base if on_customer else hide
    # Back to Overview: visible only on Screen 3 (category detail)
    back_ov_style   = base if on_category else hide
    return back_sum_style, back_ov_style


@app.callback(
    Output("store-filter", "data"),
    Input("dd-board",    "value"),
    Input("dd-assignee", "value"),
    Input("dd-sprint",   "value"),
    Input("dd-priority", "value"),
    Input("dp-start",    "date"),
    Input("dp-end",      "date"),
    prevent_initial_call=False,
)
def update_filter_store(boards, assignee, sprints, priorities, start, end):
    return {
        "board_ids":  boards     or None,
        "assignee":   assignee   or None,
        "sprint_ids": sprints    or None,
        "priorities": priorities or None,
        "start_date": start      or None,
        "end_date":   end        or None,
    }


@app.callback(
    Output("store-refresh", "data"),
    Input("btn-refresh", "n_clicks"),
    prevent_initial_call=True,
)
def do_refresh(n):
    return n


@app.callback(
    Output("page-content", "children"),
    Input("store-customer", "data"),
    Input("store-category", "data"),
    Input("store-filter",   "data"),
    Input("store-refresh",  "data"),
    prevent_initial_call=False,
)
def render_page(customer_key, cat_key, filter_state, _):
    import traceback as _tb
    fs = filter_state or {}
    try:
        # Screen 1 — All-customers summary
        if not customer_key or customer_key == "__all__":
            return render_summary(fs)

        # Screen 3 — Category detail (Sprint charts, etc.)
        if cat_key:
            return render_category_detail(customer_key, cat_key, fs)

        # Screen 2 — Customer overview (6 metric tiles)
        return render_customer_overview(customer_key, fs)
    except Exception:
        return html.Div([
            html.Strong("Error loading content:", style={"color": "#c0392b"}),
            html.Pre(_tb.format_exc(),
                     style={"fontSize": 11, "color": "#c0392b",
                            "background": "#fdf2f2", "padding": 12,
                            "borderRadius": 4, "overflowX": "auto",
                            "marginTop": 8}),
        ], style={"padding": 24})


# ─── Admin helpers ────────────────────────────────────────────────────────────

_JIRA_DIR   = Path(__file__).parent.parent / "jira"
_REPORTS_DIR = Path(__file__).parent.parent / "reports"

_INGEST_SCRIPT = {
    "wk":  str(_JIRA_DIR  / "wk_user_ingestion.py"),
    "ldi": str(_JIRA_DIR  / "ldi_user_ingestion.py"),
    "tp":  str(_JIRA_DIR  / "tp_user_ingestion.py"),
}
_REPORT_SCRIPT = str(_REPORTS_DIR / "generate_sprint_report.py")


def _get_admin_conn():
    return mysql.connector.connect(
        host     = config.get("db", "db_server"),
        database = config.get("db", "db_database"),
        user     = config.get("db", "db_username"),
        password = config.get("db", "db_password"),
        port     = config.getint("db", "db_port", fallback=3306),
    )


def _delete_client_data(client_key: str, start: str, end: str) -> str:
    """Delete normalized + source table rows for [start, end] for one client."""
    lines: list[str] = []
    conn  = _get_admin_conn()
    cur   = conn.cursor()
    end_ts = end + " 23:59:59"

    _CID: dict[str, int] = {"wk": 2, "ldi": 3, "tp": 5}

    # client prefix used to name source tables e.g. WK → WKTickets
    _PREFIX = {"wk": "WK", "ldi": "LDI", "tp": "TP"}

    try:
        client_id: int = _CID[client_key]
        prefix         = _PREFIX[client_key]
        ticket_tbl     = f"{prefix}Tickets"
        ticket_pk      = f"{prefix}TicketId"
        sprint_tbl     = f"{prefix}TicketSprints"

        lines.append(f"[{client_key.upper()}] Deleting normalized data "
                     f"{start} → {end} (ClientId={client_id})")

        # ── Normalized tables ──────────────────────────────────────────────
        cur.execute("SELECT JiraBoardId FROM JiraBoards WHERE ClientId = %s",
                    (client_id,))
        board_ids: list[int] = [int(r[0]) for r in cur.fetchall()]  # type: ignore[index,arg-type]

        if board_ids:
            ph = ",".join(["%s"] * len(board_ids))

            # Sprints whose start falls within the requested range
            cur.execute(f"""
                SELECT JiraSprintId FROM JiraSprints
                WHERE JiraBoardId IN ({ph})
                  AND SprintStart BETWEEN %s AND %s
            """, board_ids + [start, end])   # type: ignore[arg-type]
            sprint_ids: list[int] = [int(r[0]) for r in cur.fetchall()]  # type: ignore[index,arg-type]

            if sprint_ids:
                sph = ",".join(["%s"] * len(sprint_ids))

                # All issues in those sprints
                cur.execute(
                    f"SELECT JiraIssueId FROM JiraIssues WHERE JiraSprintId IN ({sph})",
                    sprint_ids,   # type: ignore[arg-type]
                )
                issue_ids: list[int] = [int(r[0]) for r in cur.fetchall()]  # type: ignore[index,arg-type]

                if issue_ids:
                    iph = ",".join(["%s"] * len(issue_ids))
                    for tbl in ("JiraIssueAssigneeHistory", "JiraIssueWorkLog"):
                        cur.execute(
                            f"DELETE FROM {tbl} WHERE JiraIssueId IN ({iph})",
                            issue_ids,   # type: ignore[arg-type]
                        )
                        lines.append(f"  Deleted {cur.rowcount} rows from {tbl}")

                    cur.execute(
                        f"DELETE FROM JiraSprintCapacity WHERE JiraIssueId IN ({iph})",
                        issue_ids,   # type: ignore[arg-type]
                    )
                    lines.append(f"  Deleted {cur.rowcount} rows from JiraSprintCapacity")

                cur.execute(
                    f"DELETE FROM JiraIssues WHERE JiraSprintId IN ({sph})",
                    sprint_ids,   # type: ignore[arg-type]
                )
                lines.append(f"  Deleted {cur.rowcount} rows from JiraIssues")

            cur.execute(f"""
                DELETE FROM JiraSprints
                WHERE JiraBoardId IN ({ph})
                  AND SprintStart BETWEEN %s AND %s
            """, board_ids + [start, end])   # type: ignore[arg-type]
            lines.append(f"  Deleted {cur.rowcount} rows from JiraSprints")

        # ── Source tables ──────────────────────────────────────────────────
        lines.append(f"[{client_key.upper()}] Deleting source table data")

        # TicketSprints: filter by SprintStartDate
        cur.execute(f"""
            DELETE ts FROM {sprint_tbl} ts
            JOIN {ticket_tbl} t ON ts.{ticket_pk} = t.{ticket_pk}
            WHERE t.ClientId = %s
              AND ts.SprintStartDate BETWEEN %s AND %s
        """, (client_id, start, end))
        lines.append(f"  Deleted {cur.rowcount} rows from {sprint_tbl}")

        # Assignments & worklogs: join through tickets by IssueUpdatedAt
        for child in (f"{prefix}TicketAssignments", f"{prefix}TicketWorkLogs"):
            cur.execute(f"""
                DELETE c FROM {child} c
                JOIN {ticket_tbl} t ON c.{ticket_pk} = t.{ticket_pk}
                WHERE t.ClientId = %s
                  AND t.IssueUpdatedAt BETWEEN %s AND %s
            """, (client_id, start, end_ts))
            lines.append(f"  Deleted {cur.rowcount} rows from {child}")

        # Tickets themselves
        cur.execute(f"""
            DELETE FROM {ticket_tbl}
            WHERE ClientId = %s AND IssueUpdatedAt BETWEEN %s AND %s
        """, (client_id, start, end_ts))
        lines.append(f"  Deleted {cur.rowcount} rows from {ticket_tbl}")

        conn.commit()
        lines.append(f"[{client_key.upper()}] ✅ Delete complete")

    except Exception as exc:
        conn.rollback()
        lines.append(f"[{client_key.upper()}] ❌ Error: {exc}")
    finally:
        cur.close(); conn.close()

    return "\n".join(lines)


def _run_script(script: str, extra_args: list[str]) -> str:
    """Run a Python script in the project venv and return combined stdout+stderr."""
    python = str(Path(__file__).parent.parent / ".venv" / "bin" / "python3")
    cmd    = [python, script] + extra_args
    result = subprocess.run(
        cmd,
        capture_output=True, text=True,
        cwd=str(Path(__file__).parent.parent),
    )
    out = (result.stdout or "") + (result.stderr or "")
    return out.strip()


# ─── Admin callbacks ──────────────────────────────────────────────────────────

@app.callback(
    Output("admin-panel",  "style"),
    Output("page-content", "style"),
    Input("nav-admin",     "n_clicks"),
    Input("nav-summary",   "n_clicks"),
    Input("btn-back-overview", "n_clicks"),
    Input("btn-back-summary",  "n_clicks"),
    prevent_initial_call=True,
)
def toggle_admin_panel(adm, summ, ov, bsum):
    _content_style = {"padding": "20px 24px", "fontFamily": "Arial",
                      "maxWidth": 1600, "margin": "0 auto"}
    if ctx.triggered_id == "nav-admin":
        return {"display": "block"}, {"display": "none"}
    return {"display": "none"}, _content_style


@app.callback(
    Output("admin-status", "children"),
    Output("admin-status", "style"),
    Output("admin-log",    "children"),
    Output("admin-log",    "style"),
    Input("btn-admin-delete",  "n_clicks"),
    Input("btn-admin-ingest",  "n_clicks"),
    Input("btn-admin-full",    "n_clicks"),
    Input("btn-admin-reports", "n_clicks"),
    State("admin-clients",      "value"),
    State("admin-start",        "date"),
    State("admin-end",          "date"),
    State("admin-report-month", "value"),
    prevent_initial_call=True,
)
def run_admin_action(del_clicks, ing_clicks, full_clicks, rep_clicks,
                     clients, start_date, end_date, report_month):
    _log_visible   = {"background": "#1e1e1e", "color": "#d4d4d4",
                      "padding": "16px", "borderRadius": 6, "fontSize": 11,
                      "lineHeight": 1.5, "minHeight": 120, "maxHeight": 420,
                      "overflowY": "auto", "whiteSpace": "pre-wrap",
                      "fontFamily": "monospace", "display": "block"}
    _status_style  = {"marginBottom": 8, "fontWeight": "bold", "fontSize": 13}

    if not clients:
        return "⚠️ Select at least one client.", _status_style, "", {"display": "none"}
    if not start_date:
        return "⚠️ Start date is required.", _status_style, "", {"display": "none"}

    triggered = ctx.triggered_id
    log_lines = []

    do_delete = triggered in ("btn-admin-delete", "btn-admin-full")
    do_ingest = triggered in ("btn-admin-ingest", "btn-admin-full")
    do_report = triggered == "btn-admin-reports"

    if do_delete:
        ed = end_date or _TODAY
        for key in clients:
            log_lines.append(_delete_client_data(key, start_date, ed))
            log_lines.append("")

    if do_ingest:
        for key in clients:
            log_lines.append(f"[{key.upper()}] Starting ingestion since {start_date} …")
            out = _run_script(_INGEST_SCRIPT[key], ["--since", start_date])
            log_lines.append(out)
            log_lines.append("")

    if do_report:
        if not report_month:
            return "⚠️ Select a report month.", _status_style, "", {"display": "none"}
        for key in clients:
            log_lines.append(f"[{key.upper()}] Generating report for {report_month} …")
            out = _run_script(_REPORT_SCRIPT,
                              ["--month", report_month, "--client", key])
            log_lines.append(out)
            log_lines.append("")

    log_text = "\n".join(log_lines).strip()
    status   = "✅ Done." if "❌" not in log_text else "⚠️ Completed with errors — see log."
    return status, _status_style, log_text, _log_visible


# ─── Run ─────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    app.run(debug=True, port=8052)
