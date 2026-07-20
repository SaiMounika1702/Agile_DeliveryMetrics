"""
kpi_engine.py
-------------
KPI catalog, RAG thresholds, and weighted scoring engine.

All metric definitions are centralised here so thresholds and weights can be
updated without touching the dashboard UI code.

Scoring (§8-9 of requirements spec)
-------------------------------------
  RAG numeric scores : Green = 3  |  Amber = 2  |  Red = 1
  Per-parameter      : Weighted Score  = Weight × RAG Score
  Per-category       : % Score = Total Weighted Score / Max Possible Score
  Overall RAG        : ≥75% Green  |  50-74.99% Amber  |  <50% Red

Data availability
-----------------
  Jira-computable    : velocity_variance, planned_vs_completed,
                       milestone_slippage, sp_estimation_coverage,
                       effort_logging_rate, unestimated_backlog
  Needs external data: all others (shown as N/A until data source connected)
"""

from __future__ import annotations
from typing import Any

# ---------------------------------------------------------------------------
# RAG constants
# ---------------------------------------------------------------------------
RAG_SCORE  = {"Green": 3, "Amber": 2, "Red": 1}
RAG_COLOR  = {"Green": "#27AE60", "Amber": "#F39C12", "Red": "#E74C3C"}
RAG_BG     = {"Green": "#d5f5e3",  "Amber": "#fdebd0",  "Red": "#fadbd8"}
RAG_ICON   = {"Green": "●", "Amber": "●", "Red": "●"}

# Overall % → category/customer RAG
OVERALL_GREEN_MIN  = 75.0
OVERALL_AMBER_MIN  = 50.0

# ---------------------------------------------------------------------------
# Helper: evaluate RAG from a numeric actual value
# ---------------------------------------------------------------------------

def _pct_rag(val: float, green_min: float, amber_min: float) -> str:
    """Higher-is-better percentage metric."""
    if val >= green_min:  return "Green"
    if val >= amber_min:  return "Amber"
    return "Red"

def _inv_rag(val: float, green_max: float, amber_max: float) -> str:
    """Lower-is-better metric (e.g. attrition, bench rate)."""
    if val <= green_max:  return "Green"
    if val <= amber_max:  return "Amber"
    return "Red"

def _count_rag(val: float, green_val: float, amber_val: float) -> str:
    """Count metric: exact value determines RAG."""
    if val <= green_val:  return "Green"
    if val <= amber_val:  return "Amber"
    return "Red"

# ---------------------------------------------------------------------------
# KPI catalog
# Each parameter dict keys:
#   key          : unique identifier
#   label        : display label
#   green / amber / red : human-readable threshold strings (for UI)
#   formula      : formula description
#   source       : data source label
#   weight       : numeric weight used in scoring
#   computable   : True if derivable from Jira data in this project
#   rag_fn       : callable(actual_value) → "Green"|"Amber"|"Red"
#   fmt          : callable(value) → display string
# ---------------------------------------------------------------------------

def _na(*_):  return "N/A"

KPI_CATALOG: dict[str, dict] = {

    # ── Sprint ────────────────────────────────────────────────────────────────
    "sprint": {
        "label": "Sprint",
        "color": "#1a6da3",
        "parameters": [
            {
                "key": "velocity_variance",
                "label": "Velocity Variance",
                "green": "≤10%", "amber": "10–20%", "red": ">20%",
                "formula": "Actual − Planned velocity deviation",
                "source": "Jira (Sprint Report)",
                "weight": 10,
                "computable": True,
                "rag_fn": lambda v: _inv_rag(v, 10, 20),
                "fmt":    lambda v: f"{abs(v):.1f}%",
            },
            {
                "key": "planned_vs_completed",
                "label": "Planned vs Completed",
                "green": "≥95%", "amber": "85–94%", "red": "<85%",
                "formula": "Completed SP / Planned SP × 100",
                "source": "Jira (Sprint Report)",
                "weight": 10,
                "computable": True,
                "rag_fn": lambda v: _pct_rag(v, 95, 85),
                "fmt":    lambda v: f"{v:.1f}%",
            },
            {
                "key": "defect_density",
                "label": "Defect Density",
                "green": "≤0.5", "amber": "0.5–1", "red": ">1",
                "formula": "Defects / Story Points delivered",
                "source": "Jira (Issue Query)",
                "weight": 10,
                "computable": False,
                "rag_fn": lambda v: _inv_rag(v, 0.5, 1.0),
                "fmt":    lambda v: f"{v:.2f}",
            },
            {
                "key": "test_coverage",
                "label": "Test Coverage",
                "green": "≥85%", "amber": "70–84%", "red": "<70%",
                "formula": "Covered Code / Total Code × 100",
                "source": "Jira or SonarQube",
                "weight": 10,
                "computable": False,
                "rag_fn": lambda v: _pct_rag(v, 85, 70),
                "fmt":    lambda v: f"{v:.1f}%",
            },
            {
                "key": "milestone_slippage",
                "label": "Milestone Slippage",
                "green": "0%", "amber": "≤5%", "red": ">5%",
                "formula": "Tickets carried to next sprint / Total × 100",
                "source": "Jira",
                "weight": 10,
                "computable": True,
                "rag_fn": lambda v: ("Green" if v == 0 else ("Amber" if v <= 5 else "Red")),
                "fmt":    lambda v: f"{v:.1f}%",
            },
            {
                "key": "cicd_success",
                "label": "CI/CD Success Rate",
                "green": "≥96%", "amber": "85–95%", "red": "<85%",
                "formula": "Successful Builds / Total Builds",
                "source": "DevOps Tool",
                "weight": 5,
                "computable": False,
                "rag_fn": lambda v: _pct_rag(v, 96, 85),
                "fmt":    lambda v: f"{v:.1f}%",
            },
            {
                "key": "ai_usage",
                "label": "AI Usage",
                "green": ">95%", "amber": "85–95%", "red": "<85%",
                "formula": "AI tool adoption rate",
                "source": "Devailey",
                "weight": 10,
                "computable": False,
                "rag_fn": lambda v: _pct_rag(v, 95, 85),
                "fmt":    lambda v: f"{v:.1f}%",
            },
        ],
    },

    # ── Team ──────────────────────────────────────────────────────────────────
    "team": {
        "label": "Team",
        "color": "#1e8449",
        "parameters": [
            {
                "key": "monthly_attrition",
                "label": "Monthly Attrition Rate",
                "green": "≤1.5%/mo", "amber": "1.6–2.5%", "red": ">2.5%/mo",
                "formula": "Voluntary Exits / Avg Headcount × 100",
                "source": "AARAM",
                "weight": 20,
                "computable": False,
                "rag_fn": lambda v: _inv_rag(v, 1.5, 2.5),
                "fmt":    lambda v: f"{v:.1f}%",
            },
            {
                "key": "critical_resource_risk",
                "label": "Critical Resource Risk",
                "green": "0", "amber": "1", "red": ">1",
                "formula": "Count of at-risk critical resources",
                "source": "Manual Input",
                "weight": 25,
                "computable": False,
                "rag_fn": lambda v: _count_rag(v, 0, 1),
                "fmt":    lambda v: str(int(v)),
            },
            {
                "key": "skill_gap",
                "label": "Skill Gap in Resources",
                "green": "0", "amber": "1", "red": ">1",
                "formula": "Count of identified skill gaps",
                "source": "Manual Input",
                "weight": 10,
                "computable": False,
                "rag_fn": lambda v: _count_rag(v, 0, 1),
                "fmt":    lambda v: str(int(v)),
            },
            {
                "key": "new_joiner_attrition",
                "label": "New Joiner Attrition",
                "green": "≤5%", "amber": "6–12%", "red": ">12%",
                "formula": "Exits within 3mo / Total New Joiners × 100",
                "source": "AARAM",
                "weight": 25,
                "computable": False,
                "rag_fn": lambda v: _inv_rag(v, 5, 12),
                "fmt":    lambda v: f"{v:.1f}%",
            },
            {
                "key": "involuntary_attrition",
                "label": "Involuntary Attrition Rate",
                "green": "≤1%", "amber": "1–2%", "red": ">2%",
                "formula": "Involuntary Exits / Avg Headcount × 100",
                "source": "Manual Input",
                "weight": 20,
                "computable": False,
                "rag_fn": lambda v: _inv_rag(v, 1, 2),
                "fmt":    lambda v: f"{v:.1f}%",
            },
        ],
    },

    # ── Process ───────────────────────────────────────────────────────────────
    "process": {
        "label": "Process",
        "color": "#7d6608",
        "parameters": [
            {
                "key": "sp_estimation_coverage",
                "label": "Story Point Estimation Coverage",
                "green": "≥95%", "amber": "85–94%", "red": "<85%",
                "formula": "Stories with SP / Total Stories × 100",
                "source": "Jira",
                "weight": 30,
                "computable": True,
                "rag_fn": lambda v: _pct_rag(v, 95, 85),
                "fmt":    lambda v: f"{v:.1f}%",
            },
            {
                "key": "effort_logging_rate",
                "label": "Hour-Level Effort Logging Rate",
                "green": "≥95%", "amber": "85–94%", "red": "<85%",
                "formula": "Tasks with Hours / Total Closed Tasks × 100",
                "source": "Jira",
                "weight": 30,
                "computable": True,
                "rag_fn": lambda v: _pct_rag(v, 95, 85),
                "fmt":    lambda v: f"{v:.1f}%",
            },
            {
                "key": "unestimated_backlog",
                "label": "Unestimated Backlog Items",
                "green": "≤5%", "amber": "6–15%", "red": ">15%",
                "formula": "Items without SP / Total Backlog × 100",
                "source": "Jira",
                "weight": 20,
                "computable": True,
                "rag_fn": lambda v: _inv_rag(v, 5, 15),
                "fmt":    lambda v: f"{v:.1f}%",
            },
            {
                "key": "timesheet_submission",
                "label": "Timesheet Submission Rate",
                "green": "≥98%", "amber": "90–97%", "red": "<90%",
                "formula": "On-time Submissions / Expected × 100",
                "source": "AARAM",
                "weight": 10,
                "computable": False,
                "rag_fn": lambda v: _pct_rag(v, 98, 90),
                "fmt":    lambda v: f"{v:.1f}%",
            },
            {
                "key": "leave_logging",
                "label": "Leave/Absence Logging Timeliness",
                "green": "≥95%", "amber": "85–94%", "red": "<85%",
                "formula": "On-time Absences / Total Absences × 100",
                "source": "AARAM",
                "weight": 10,
                "computable": False,
                "rag_fn": lambda v: _pct_rag(v, 95, 85),
                "fmt":    lambda v: f"{v:.1f}%",
            },
        ],
    },

    # ── CSAT ──────────────────────────────────────────────────────────────────
    "csat": {
        "label": "CSAT",
        "color": "#6c3483",
        "parameters": [
            {
                "key": "csat_score",
                "label": "CSAT Score",
                "green": "≥4.5", "amber": "4.0–4.49", "red": "<4.0",
                "formula": "Direct CSAT survey input",
                "source": "CSAT Survey",
                "weight": 10,
                "computable": False,
                "rag_fn": lambda v: _pct_rag(v, 4.5, 4.0),
                "fmt":    lambda v: f"{v:.2f}/5",
            },
            {
                "key": "escalations",
                "label": "Customer Escalations",
                "green": "0", "amber": "1", "red": ">1",
                "formula": "Count of escalations in period",
                "source": "Manual Input",
                "weight": 10,
                "computable": False,
                "rag_fn": lambda v: _count_rag(v, 0, 1),
                "fmt":    lambda v: str(int(v)),
            },
        ],
    },

    # ── Billability ───────────────────────────────────────────────────────────
    "billability": {
        "label": "Billability",
        "color": "#1a5276",
        "parameters": [
            {
                "key": "billing_count",
                "label": "No. of Billings in Month",
                "green": "≥ Target", "amber": "90–99% of Target", "red": "<90% of Target",
                "formula": "Billable resource count from AARAM",
                "source": "AARAM",
                "weight": 25,
                "computable": False,
                "rag_fn": lambda v: _pct_rag(v, 100, 90),
                "fmt":    lambda v: f"{v:.0f}%",
            },
            {
                "key": "bench_rate",
                "label": "Bench Rate",
                "green": "≤10%", "amber": "11–20%", "red": ">20%",
                "formula": "Non-billable / Total resources × 100",
                "source": "AARAM",
                "weight": 25,
                "computable": False,
                "rag_fn": lambda v: _inv_rag(v, 10, 20),
                "fmt":    lambda v: f"{v:.1f}%",
            },
            {
                "key": "bench_duration",
                "label": "Avg Bench Duration (days)",
                "green": "≤30 days", "amber": "30–60 days", "red": ">60 days",
                "formula": "Total Bench Days / Bench Resources",
                "source": "AARAM",
                "weight": 25,
                "computable": False,
                "rag_fn": lambda v: _inv_rag(v, 30, 60),
                "fmt":    lambda v: f"{v:.0f}d",
            },
            {
                "key": "billable_hours",
                "label": "Billable Hours per FTE",
                "green": "≥140 hrs", "amber": "120–139 hrs", "red": "<120 hrs",
                "formula": "Total Billed Hours / Total Billable FTEs",
                "source": "AARAM",
                "weight": 25,
                "computable": False,
                "rag_fn": lambda v: _pct_rag(v, 140, 120),
                "fmt":    lambda v: f"{v:.0f}h",
            },
        ],
    },

    # ── Growth & Relationship ─────────────────────────────────────────────────
    "growth": {
        "label": "Growth & Relationship",
        "color": "#784212",
        "parameters": [
            {
                "key": "revenue_growth",
                "label": "Account Revenue Growth Rate",
                "green": "≥10% QoQ", "amber": "5–9% QoQ", "red": "<5% or Negative",
                "formula": "(Current - Prior) / Prior × 100",
                "source": "ACARSH",
                "weight": 20,
                "computable": False,
                "rag_fn": lambda v: _pct_rag(v, 10, 5),
                "fmt":    lambda v: f"{v:.1f}%",
            },
            {
                "key": "client_retention",
                "label": "Client Retention Rate",
                "green": "≥90%", "amber": "80–89%", "red": "<80%",
                "formula": "(End - New) / Start × 100",
                "source": "ACARSH",
                "weight": 20,
                "computable": False,
                "rag_fn": lambda v: _pct_rag(v, 90, 80),
                "fmt":    lambda v: f"{v:.1f}%",
            },
            {
                "key": "contract_renewal",
                "label": "Contract/SOW Renewal Rate",
                "green": "≥95%", "amber": "85–94%", "red": "<85%",
                "formula": "Renewed / Due for Renewal × 100",
                "source": "ACARSH",
                "weight": 20,
                "computable": False,
                "rag_fn": lambda v: _pct_rag(v, 95, 85),
                "fmt":    lambda v: f"{v:.1f}%",
            },
            {
                "key": "referrals",
                "label": "Referrals/Introductions",
                "green": "≥2/Qtr/Acct", "amber": "1/Qtr", "red": "0/Qtr",
                "formula": "Count of referral leads",
                "source": "ACARSH",
                "weight": 20,
                "computable": False,
                "rag_fn": lambda v: _count_rag(v, 999, 1) if v >= 2 else ("Amber" if v >= 1 else "Red"),
                "fmt":    lambda v: str(int(v)),
            },
            {
                "key": "testimonials",
                "label": "Testimonials Secured",
                "green": "≥2/Qtr", "amber": "1/Qtr", "red": "0/Qtr",
                "formula": "Count of case studies/testimonials",
                "source": "ACARSH",
                "weight": 20,
                "computable": False,
                "rag_fn": lambda v: ("Green" if v >= 2 else ("Amber" if v >= 1 else "Red")),
                "fmt":    lambda v: str(int(v)),
            },
        ],
    },
}

# Ordered list of category keys for consistent display
CATEGORY_ORDER = ["sprint", "team", "process", "csat", "billability", "growth"]

# ---------------------------------------------------------------------------
# Config helper: parse multi-Jira instances for a client section
# ---------------------------------------------------------------------------

def get_client_jira_instances(config, section: str) -> list[dict]:
    """
    Return a list of Jira instance dicts for a config section.
    Supports both numbered keys (JIRA_URL_1, JIRA_URL_2 …) and the legacy
    plain key (JIRA_URL) for backward compatibility.
    """
    import json
    instances = []

    # Try numbered instances first
    i = 1
    while True:
        url_key = f"JIRA_URL_{i}"
        if not config.has_option(section, url_key):
            break
        instances.append({
            "index":     i,
            "name":      config.get(section, f"JIRA_NAME_{i}",          fallback=f"Instance {i}"),
            "url":       config.get(section, url_key),
            "email":     config.get(section, f"JIRA_EMAIL_{i}",         fallback=""),
            "token":     config.get(section, f"JIRA_API_TOKEN_{i}",     fallback=""),
            "auth_type": config.get(section, f"JIRA_AUTH_TYPE_{i}",     fallback="bearer"),
            "approved":  json.loads(config.get(section, f"APPROVED_ASSIGNEES_{i}", fallback="[]")),
        })
        i += 1

    # Fallback: legacy plain keys (treat as instance 1)
    if not instances and config.has_option(section, "JIRA_URL"):
        instances.append({
            "index":     1,
            "name":      config.get(section, "JIRA_NAME",          fallback="Default"),
            "url":       config.get(section, "JIRA_URL"),
            "email":     config.get(section, "JIRA_EMAIL",         fallback=""),
            "token":     config.get(section, "JIRA_API_TOKEN",     fallback=""),
            "auth_type": config.get(section, "JIRA_AUTH_TYPE",     fallback="bearer"),
            "approved":  json.loads(config.get(section, "APPROVED_ASSIGNEES", fallback="[]")),
        })

    return instances


def get_all_approved_assignees(config, section: str) -> set[str]:
    """Aggregate approved assignees across all Jira instances for a client."""
    names: set[str] = set()
    for inst in get_client_jira_instances(config, section):
        names.update(inst["approved"])
    return names


# ---------------------------------------------------------------------------
# Scoring engine
# ---------------------------------------------------------------------------

def score_parameter(param_def: dict, actual_value) -> dict:
    """
    Evaluate RAG and compute weighted score for one parameter.
    actual_value=None means no data available → excluded from scoring.
    """
    if actual_value is None:
        return {
            "key":            param_def["key"],
            "label":          param_def["label"],
            "actual":         None,
            "actual_display": "N/A",
            "rag":            None,
            "rag_score":      None,
            "weight":         param_def["weight"],
            "weighted_score": None,
        }
    rag         = param_def["rag_fn"](actual_value)
    rag_score   = RAG_SCORE[rag]
    return {
        "key":            param_def["key"],
        "label":          param_def["label"],
        "actual":         actual_value,
        "actual_display": param_def["fmt"](actual_value),
        "rag":            rag,
        "rag_score":      rag_score,
        "weight":         param_def["weight"],
        "weighted_score": param_def["weight"] * rag_score,
    }


def score_category(category_key: str, actuals: dict[str, Any]) -> dict:
    """
    Score an entire category given a dict of {param_key: actual_value}.
    Missing keys → N/A (excluded from numerator/denominator).
    """
    cat          = KPI_CATALOG[category_key]
    param_scores = []
    total_ws     = 0
    max_possible = 0

    for p in cat["parameters"]:
        val   = actuals.get(p["key"])
        score = score_parameter(p, val)
        param_scores.append(score)
        if score["weighted_score"] is not None:
            total_ws     += score["weighted_score"]
            max_possible += p["weight"] * 3

    pct = round(total_ws / max_possible * 100, 1) if max_possible else None
    if pct is None:
        rag = None
    elif pct >= OVERALL_GREEN_MIN:
        rag = "Green"
    elif pct >= OVERALL_AMBER_MIN:
        rag = "Amber"
    else:
        rag = "Red"

    return {
        "category_key":   category_key,
        "category_label": cat["label"],
        "param_scores":   param_scores,
        "total_weighted": total_ws,
        "max_possible":   max_possible,
        "pct_score":      pct,
        "rag":            rag,
    }


def score_customer(category_actuals: dict[str, dict[str, Any]]) -> dict:
    """
    Score all categories and compute the overall customer RAG.
    category_actuals = { "sprint": { "velocity_variance": 8.5, … }, … }
    """
    category_scores = {}
    total_ws        = 0
    max_possible    = 0

    for cat_key in CATEGORY_ORDER:
        actuals = category_actuals.get(cat_key, {})
        cs      = score_category(cat_key, actuals)
        category_scores[cat_key] = cs
        total_ws     += cs["total_weighted"]
        max_possible += cs["max_possible"]

    overall_pct = round(total_ws / max_possible * 100, 1) if max_possible else None
    if overall_pct is None:
        overall_rag = None
    elif overall_pct >= OVERALL_GREEN_MIN:
        overall_rag = "Green"
    elif overall_pct >= OVERALL_AMBER_MIN:
        overall_rag = "Amber"
    else:
        overall_rag = "Red"

    return {
        "category_scores": category_scores,
        "total_weighted":  total_ws,
        "max_possible":    max_possible,
        "overall_pct":     overall_pct,
        "overall_rag":     overall_rag,
    }


# ---------------------------------------------------------------------------
# Billability & Team metrics  (computed from ACARsh_db.SOWDetail + L_db.timesheet)
# ---------------------------------------------------------------------------

# customer_key → Client value in ACARsh_db.SOWDetail
_SOW_CLIENT_NAME = {"wk": "WK", "tp": "Tradepending", "ldi": "LDI"}

# customer_key → L_db.client.id (used to join timesheet via L_db.client table)
_CLIENT_ID = {"wk": 2, "ldi": 3, "tp": 5}

# Standard productive hours per FTE per month
_STD_HOURS_PER_MONTH = 160

# Normalise EmployeeCode for joins (strips spaces, case-insensitive)
_EMP_NORM = "REPLACE(TRIM({col}), ' ', '')"

# Employees who always count as fully logged (no timesheet entries required)
# Key = normalised EmployeeCode (spaces stripped), value = display name
_FULL_HOURS_EXCEPTIONS = {"AH001-2": "Sriram Cherukuvada"}


def _run_scalar(conn, sql: str, params: tuple):
    """Execute a scalar query and return the single value (or None)."""
    cur = conn.cursor()
    cur.execute(sql, params)
    row = cur.fetchone()
    cur.close()
    return row[0] if row else None


def get_monthly_resource_breakdown(conn, customer_key: str) -> list[dict]:
    """
    Month-by-month resource breakdown sourced from:
      • ACARsh_db.SOWDetail  — headcount targets, billing dates, joiners/leavers
      • L_db.timesheet       — actual hours logged per employee per month

    Returns a list of dicts (one per month with timesheet data), each containing:
      year, month, target, billing_count, bench_count, bench_pct,
      total_hours, avg_hours_fte, billing_pct,
      additions, exits, attrition_pct,
      joiners [list], leavers [list]
    """
    import calendar as _cal
    from datetime import date as _date, timedelta as _td

    sow_client = _SOW_CLIENT_NAME.get(customer_key.lower())
    client_id  = _CLIENT_ID.get(customer_key.lower())
    if not sow_client or not client_id:
        return []

    # Distinct months where the client's SOW employees logged hours
    # AND the SOW billing period is active (avoids pre-SOW historic timesheet entries)
    cur = conn.cursor()
    cur.execute("""
        SELECT DISTINCT YEAR(t.date) AS yr, MONTH(t.date) AS mo
        FROM L_db.timesheet t
        JOIN L_db.employee e ON t.employee_id = e.id
        JOIN L_db.client   c ON t.client = c.name AND c.id = %s
        WHERE REPLACE(TRIM(e.employee_id), ' ', '') IN (
            SELECT DISTINCT REPLACE(TRIM(EmployeeCode), ' ', '')
            FROM ACARsh_db.SOWDetail WHERE Client = %s
        )
        AND t.hours_worked > 0
        AND EXISTS (
            SELECT 1 FROM ACARsh_db.SOWDetail sd2
            WHERE sd2.Client = %s
              AND sd2.BillingStartDate <= LAST_DAY(t.date)
              AND (sd2.BillingEndDate IS NULL OR sd2.BillingEndDate >= DATE_FORMAT(t.date,'%%Y-%%m-01'))
        )
        ORDER BY yr, mo
    """, (client_id, sow_client, sow_client))
    months = cur.fetchall()
    cur.close()

    if not months:
        return []

    tracking_year = months[0][0]
    result = []
    prev_month_end = None

    for year, month in months:
        month_start = _date(year, month, 1)
        if month == 12:
            month_end = _date(year + 1, 1, 1) - _date.resolution
        else:
            month_end = _date(year, month + 1, 1) - _date.resolution

        # Target: distinct SOW position slots active this month.
        # Uses StartDate/EndDate (engagement date).  Replacements share a SOWPositionId
        # and are NOT counted as additional headcount.
        target = _run_scalar(conn, """
            SELECT COUNT(DISTINCT SOWPositionId)
            FROM ACARsh_db.SOWDetail
            WHERE Client = %s
              AND StartDate <= %s
              AND (EndDate IS NULL OR EndDate >= %s)
        """, (sow_client, month_end, month_start)) or 0

        # Billing count and hours from L_db.timesheet, restricted to active SOW employees
        cur = conn.cursor()
        cur.execute("""
            SELECT COUNT(DISTINCT t.employee_id), COALESCE(SUM(t.hours_worked), 0)
            FROM L_db.timesheet t
            JOIN L_db.employee e ON t.employee_id = e.id
            JOIN L_db.client   c ON t.client = c.name AND c.id = %s
            WHERE REPLACE(TRIM(e.employee_id), ' ', '') IN (
                SELECT DISTINCT REPLACE(TRIM(EmployeeCode), ' ', '')
                FROM ACARsh_db.SOWDetail
                WHERE Client = %s
                  AND BillingStartDate <= %s
                  AND (BillingEndDate IS NULL OR BillingEndDate >= %s)
            )
            AND YEAR(t.date) = %s AND MONTH(t.date) = %s
            AND t.hours_worked > 0
        """, (client_id, sow_client, month_end, month_start, year, month))
        row = cur.fetchone(); cur.close()
        billing_count = int(row[0] or 0)
        total_hours   = int(row[1] or 0)

        # Holidays this month that fall on weekdays
        cur = conn.cursor()
        cur.execute("""
            SELECT date FROM L_db.holidays
            WHERE date >= %s AND date <= %s AND WEEKDAY(date) < 5
        """, (month_start, month_end))
        holiday_dates = {r[0] for r in cur.fetchall()}
        cur.close()

        # Per-POSITION expected hours: prorate by SOW StartDate/EndDate.
        # Group by SOWPositionId so multiple resources on the same position slot
        # (replacements or hand-over overlaps) count as one position's worth of hours.
        cur = conn.cursor()
        cur.execute("""
            SELECT
                SOWPositionId,
                MIN(StartDate)  AS first_start,
                MAX(EndDate)    AS last_end
            FROM ACARsh_db.SOWDetail
            WHERE Client = %s
              AND StartDate <= %s
              AND (EndDate IS NULL OR EndDate >= %s)
            GROUP BY SOWPositionId
        """, (sow_client, month_end, month_start))
        pos_ranges = cur.fetchall()
        cur.close()

        expected_hours = 0
        for _pos_id, first_start, last_end in pos_ranges:
            eff_start = max(first_start, month_start)
            eff_end   = min(last_end, month_end) if last_end else month_end
            span = (eff_end - eff_start).days + 1
            emp_working = sum(
                1 for i in range(span)
                if (d := eff_start + _td(days=i)).weekday() < 5
                and d not in holiday_dates
            )
            expected_hours += emp_working * 8

        working_days = sum(
            1 for d in range(1, month_end.day + 1)
            if _cal.weekday(year, month, d) < 5
        ) - len(holiday_dates)

        # Logged hours = same pool as billing hours (billing-period-gated).
        # Using the broader SOW-employee pool caused hours from people outside their
        # billing period (e.g. Ishtyaqe logging after BillingEnd, Mahesh on SOW4
        # logging before its BillingStart) to inflate "logged" vs "expected".
        all_logged_hours = total_hours

        # Exception: employees who always contribute full working hours.
        # For each exception employee, ensure billing_count includes them and their
        # hours contribution equals full working hours for the month — topping up
        # any partial timesheet hours rather than only injecting when none exist.
        for exc_code, _exc_name in _FULL_HOURS_EXCEPTIONS.items():
            _exc_cur = conn.cursor()
            _exc_cur.execute("""
                SELECT MIN(StartDate), MAX(EndDate)
                FROM ACARsh_db.SOWDetail
                WHERE Client = %s
                  AND REPLACE(TRIM(EmployeeCode), ' ', '') = %s
                  AND StartDate <= %s
                  AND (EndDate IS NULL OR EndDate >= %s)
            """, (sow_client, exc_code, month_end, month_start))
            _exc_row = _exc_cur.fetchone()
            _exc_cur.close()
            exc_range = (_exc_row[0], _exc_row[1]) if (_exc_row and _exc_row[0]) else None
            if exc_range is None:
                continue  # not active for this client/month
            # Compute full prorated working hours for this month
            eff_start = max(exc_range[0], month_start)
            eff_end   = min(exc_range[1], month_end) if exc_range[1] else month_end
            span = (eff_end - eff_start).days + 1
            exc_hours = sum(
                8 for i in range(span)
                if (d := eff_start + _td(days=i)).weekday() < 5
                and d not in holiday_dates
            )
            # Actual logged hours this month (may be 0 if no timesheet)
            exc_logged = int(_run_scalar(conn, """
                SELECT COALESCE(SUM(t.hours_worked), 0)
                FROM L_db.timesheet t
                JOIN L_db.employee e ON t.employee_id = e.id
                JOIN L_db.client   c ON t.client = c.name AND c.id = %s
                WHERE REPLACE(TRIM(e.employee_id), ' ', '') = %s
                  AND YEAR(t.date) = %s AND MONTH(t.date) = %s
                  AND t.hours_worked > 0
            """, (client_id, exc_code, year, month)) or 0)
            if exc_logged == 0:
                # Not counted in billing at all — add as full-time biller
                billing_count    += 1
                total_hours      += exc_hours
                all_logged_hours += exc_hours
            elif exc_logged < exc_hours:
                # Logged less than full hours — top up to full working hours
                delta = exc_hours - exc_logged
                total_hours      += delta
                all_logged_hours += delta
            # If exc_logged >= exc_hours: already at/above full hours, no action

        # Window for joiners/leavers detection
        window_start = (prev_month_end + _date.resolution) if prev_month_end \
                       else _date(tracking_year, 1, 1)

        # Additions: first BillingStartDate for this employee falls within window
        additions = _run_scalar(conn, """
            SELECT COUNT(DISTINCT REPLACE(TRIM(EmployeeCode), ' ', ''))
            FROM ACARsh_db.SOWDetail sd
            WHERE Client = %s
              AND (
                  SELECT MIN(sd2.BillingStartDate)
                  FROM ACARsh_db.SOWDetail sd2
                  WHERE sd2.Client = sd.Client
                    AND REPLACE(TRIM(sd2.EmployeeCode),' ','') = REPLACE(TRIM(sd.EmployeeCode),' ','')
              ) BETWEEN %s AND %s
        """, (sow_client, window_start, month_end)) or 0

        # Exits: last BillingEndDate falls within window and no open contract remains
        exits = _run_scalar(conn, """
            SELECT COUNT(DISTINCT REPLACE(TRIM(EmployeeCode), ' ', ''))
            FROM ACARsh_db.SOWDetail sd
            WHERE Client = %s AND BillingEndDate IS NOT NULL
              AND BillingEndDate BETWEEN %s AND %s
              AND NOT EXISTS (
                  SELECT 1 FROM ACARsh_db.SOWDetail sd2
                  WHERE sd2.Client = sd.Client
                    AND REPLACE(TRIM(sd2.EmployeeCode),' ','') = REPLACE(TRIM(sd.EmployeeCode),' ','')
                    AND (sd2.BillingEndDate IS NULL OR sd2.BillingEndDate > sd.BillingEndDate)
              )
        """, (sow_client, window_start, month_end)) or 0

        # Joiner detail
        cur = conn.cursor()
        cur.execute("""
            SELECT sd.Resource, sd.Role, first.JoinDate
            FROM (
                SELECT REPLACE(TRIM(EmployeeCode),' ','') AS empcode, Client,
                       MIN(BillingStartDate) AS JoinDate
                FROM ACARsh_db.SOWDetail WHERE Client = %s
                GROUP BY empcode, Client
            ) first
            JOIN ACARsh_db.SOWDetail sd
              ON REPLACE(TRIM(sd.EmployeeCode),' ','') = first.empcode
             AND sd.Client = first.Client
             AND sd.BillingStartDate = first.JoinDate
            WHERE first.JoinDate BETWEEN %s AND %s
            GROUP BY sd.Resource, sd.Role, first.JoinDate
            ORDER BY first.JoinDate
        """, (sow_client, window_start, month_end))
        joiners = [{"name": r[0], "project": r[1], "date": str(r[2])} for r in cur.fetchall()]
        cur.close()

        # Leaver detail
        cur = conn.cursor()
        cur.execute("""
            SELECT sd.Resource, sd.Role, sd.BillingEndDate, sd.EndReason
            FROM ACARsh_db.SOWDetail sd
            WHERE sd.Client = %s AND sd.BillingEndDate IS NOT NULL
              AND sd.BillingEndDate BETWEEN %s AND %s
              AND NOT EXISTS (
                  SELECT 1 FROM ACARsh_db.SOWDetail sd2
                  WHERE sd2.Client = sd.Client
                    AND REPLACE(TRIM(sd2.EmployeeCode),' ','') = REPLACE(TRIM(sd.EmployeeCode),' ','')
                    AND (sd2.BillingEndDate IS NULL OR sd2.BillingEndDate > sd.BillingEndDate)
              )
            GROUP BY sd.Resource, sd.Role, sd.BillingEndDate, sd.EndReason
            ORDER BY sd.BillingEndDate
        """, (sow_client, window_start, month_end))
        leavers = [{"name": r[0], "project": r[1], "date": str(r[2]), "reason": r[3] or ""} for r in cur.fetchall()]
        cur.close()

        prev_month_end = month_end

        bench = max(target - billing_count, 0)
        result.append({
            "year":             year,
            "month":            month,
            "label":            _date(year, month, 1).strftime("%b %Y"),
            "target":           target,
            "billing_count":    billing_count,
            "bench_count":      bench,
            "bench_pct":        round(bench / target * 100, 1)        if target else 0.0,
            "billing_pct":      round(billing_count / target * 100, 1) if target else 0.0,
            "total_hours":      total_hours,
            "all_logged_hours": all_logged_hours,
            "expected_hours":   expected_hours,
            "working_days":     working_days,
            "avg_hours_fte":    round(total_hours / billing_count, 1)  if billing_count else 0.0,
            "additions":        int(additions),
            "exits":            int(exits),
            "attrition_pct":    round(exits / target * 100, 1)         if target else 0.0,
            "joiners":          joiners,
            "leavers":          leavers,
        })
    return result


def _latest_timesheet_month(conn, customer_key: str):
    """Return (year, month) of the most recent timesheet month for a customer, or None."""
    sow_client = _SOW_CLIENT_NAME.get(customer_key.lower() if customer_key else "")
    client_id  = _CLIENT_ID.get(customer_key.lower() if customer_key else "")
    if not sow_client or not client_id:
        return None
    cur = conn.cursor()
    cur.execute("""
        SELECT YEAR(MAX(t.date)), MONTH(MAX(t.date))
        FROM L_db.timesheet t
        JOIN L_db.employee e ON t.employee_id = e.id
        JOIN L_db.client   c ON t.client = c.name AND c.id = %s
        WHERE REPLACE(TRIM(e.employee_id), ' ', '') IN (
            SELECT DISTINCT REPLACE(TRIM(EmployeeCode), ' ', '')
            FROM ACARsh_db.SOWDetail WHERE Client = %s
        ) AND t.hours_worked > 0
    """, (client_id, sow_client))
    row = cur.fetchone(); cur.close()
    return (int(row[0]), int(row[1])) if row and row[0] else None


def compute_billability_actuals(conn, customer_key: str, *_args, **_kwargs) -> dict:
    """
    Annual billability summary — fully date-filter-independent.

    Averages Billing %, Bench %, and Hrs/FTE across ALL available timesheet
    months so the scorecard reflects the entire year, not just one month.
    Bench duration uses the average tenure of all exited resources YTD.

    Returns  { billing_count, bench_rate, bench_duration, billable_hours }
    """
    if not _SOW_CLIENT_NAME.get(customer_key.lower()):
        return {}

    months = get_monthly_resource_breakdown(conn, customer_key)
    if not months:
        return {}

    n = len(months)
    avg_billing_pct = round(sum(m["billing_pct"]   for m in months) / n, 1)
    avg_bench_pct   = round(sum(m["bench_pct"]     for m in months) / n, 1)
    avg_hours_fte   = round(sum(m["avg_hours_fte"] for m in months) / n, 1)
    total_hours_ytd = sum(m["total_hours"] for m in months)
    latest          = months[-1]

    return {
        "billing_count":     avg_billing_pct,    # avg monthly billing % across full year
        "bench_rate":        avg_bench_pct,       # avg monthly bench %
        "bench_duration":    None,                # N/A — inter-assignment idle time not tracked
        "billable_hours":    avg_hours_fte,       # avg monthly hrs/FTE
        "_target_headcount": latest["target"],
        "_billing_count_n":  latest["billing_count"],
        "_total_hours":      total_hours_ytd,
        "_months":           n,
        "_first":            months[0],           # for YTD comparison
        "_latest":           latest,
    }


def compute_team_actuals(conn, customer_key: str,
                          year: int | None = None,
                          month: int | None = None) -> dict:
    """
    Derive team KPI actuals from ClientResources.

    monthly_attrition is computed as the AVERAGE across all months that have
    timesheet data — a single calendar month (especially the current one) can
    be misleading (0 exits in June gives Green even though March had 39% exits).

    new_joiner_attrition uses all joiners in the data window who also exited
    within 90 days.

    Returns  { monthly_attrition, new_joiner_attrition, involuntary_attrition,
               critical_resource_risk, skill_gap }
    """
    sow_client = _SOW_CLIENT_NAME.get(customer_key.lower())
    if not sow_client:
        return {}

    # Build month-by-month data using the shared breakdown function
    months = get_monthly_resource_breakdown(conn, customer_key)
    if not months:
        return {}

    # Average monthly attrition across all timesheet months (reflects real history)
    avg_attrition = round(
        sum(m["attrition_pct"] for m in months) / len(months), 2
    )

    latest   = months[-1]
    total_hc = latest["target"]
    total_ex = sum(m["exits"]     for m in months)
    total_ad = sum(m["additions"] for m in months)

    # New-joiner early attrition: joiners who left within 90 days of billing start
    try:
        early_exits = _run_scalar(conn, """
            SELECT COUNT(DISTINCT REPLACE(TRIM(EmployeeCode), ' ', ''))
            FROM ACARsh_db.SOWDetail
            WHERE Client = %s
              AND BillingEndDate IS NOT NULL
              AND BillingStartDate IS NOT NULL
              AND DATEDIFF(BillingEndDate, BillingStartDate) <= 90
        """, (sow_client,)) or 0
        total_joiners = _run_scalar(conn, """
            SELECT COUNT(DISTINCT REPLACE(TRIM(EmployeeCode), ' ', ''))
            FROM ACARsh_db.SOWDetail
            WHERE Client = %s AND BillingStartDate IS NOT NULL
        """, (sow_client,)) or 1
        new_joiner_attrition = round(early_exits / total_joiners * 100, 1)
    except Exception:
        new_joiner_attrition = 0.0

    return {
        "monthly_attrition":     avg_attrition,       # avg across all timesheet months → scored
        "new_joiner_attrition":  new_joiner_attrition,# computed from data → scored
        "involuntary_attrition": None,                # no manual flag yet → N/A (excluded)
        "critical_resource_risk": None,               # no manual input yet → N/A (excluded)
        "skill_gap":              None,               # no manual input yet → N/A (excluded)
        "_headcount":   int(total_hc),
        "_exits":       int(total_ex),
        "_new_joiners": int(total_ad),
        "_months":      len(months),
    }
