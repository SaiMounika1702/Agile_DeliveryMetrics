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
# Billability & Team metrics  (computed from ClientResources + ResourceTimesheets)
# ---------------------------------------------------------------------------

# Customer section key → CustomerName stored in ClientResources
_CUSTOMER_CODE = {"wk": "WK", "tp": "TP", "ldi": "LDI", "adroitent": "ADROITENT"}

# Standard productive hours per FTE per month (used to compute bench capacity)
_STD_HOURS_PER_MONTH = 160


def _run_scalar(conn, sql: str, params: tuple):
    """Execute a scalar query and return the single value (or None)."""
    cur = conn.cursor()
    cur.execute(sql, params)
    row = cur.fetchone()
    cur.close()
    return row[0] if row else None


def get_monthly_resource_breakdown(conn, customer_key: str) -> list[dict]:
    """
    Month-by-month resource breakdown for a customer.
    Returns a list of dicts (one per month with timesheet data), each containing:
      year, month, target, billing_count, bench_count, bench_pct,
      total_hours, avg_hours_fte, billing_pct,
      additions, exits, attrition_pct,
      joiners [list], leavers [list]
    """
    from datetime import date as _date
    cname = _CUSTOMER_CODE.get(customer_key.lower())
    if not cname:
        return []

    cur = conn.cursor()
    cur.execute(
        "SELECT DISTINCT rt.TimesheetYear, rt.TimesheetMonth "
        "FROM ResourceTimesheets rt "
        "JOIN ClientResources cr ON rt.ResourceId=cr.ResourceId AND rt.ProjectId=cr.ProjectId "
        "WHERE cr.CustomerName=%s "
        "ORDER BY rt.TimesheetYear, rt.TimesheetMonth",
        (cname,),
    )
    months = cur.fetchall()
    cur.close()

    tracking_year = months[0][0] if months else _date.today().year

    result = []
    prev_month_end: "_date | None" = None   # last day of the previous timesheet month
    for year, month in months:
        month_start = _date(year, month, 1)
        # Last calendar day of this month
        if month == 12:
            month_end = _date(year + 1, 1, 1) - _date.resolution
        else:
            month_end = _date(year, month + 1, 1) - _date.resolution

        target = _run_scalar(conn, """
            SELECT COUNT(DISTINCT ResourceId) FROM ClientResources
            WHERE CustomerName=%s AND StartDate <= %s
              AND (EndDate IS NULL OR EndDate >= %s)
        """, (cname, month_start, month_start)) or 0

        cur = conn.cursor()
        cur.execute("""
            SELECT COUNT(DISTINCT rt.ResourceId), COALESCE(SUM(rt.WorkDuration), 0)
            FROM ResourceTimesheets rt
            JOIN ClientResources cr ON rt.ResourceId=cr.ResourceId AND rt.ProjectId=cr.ProjectId
            WHERE cr.CustomerName=%s AND rt.TimesheetYear=%s AND rt.TimesheetMonth=%s
              AND rt.WorkDuration > 0
        """, (cname, year, month))
        row = cur.fetchone(); cur.close()
        billing_count = int(row[0] or 0)
        total_hours   = int(row[1] or 0)

        # Window: from day after the previous timesheet month ended to end of this month.
        # For the first timesheet month, window starts at Jan 1 of the tracking year so
        # we only show genuine new-year joiners, not all historical members.
        # This also captures movements in gap months (e.g. someone who joined in April
        # appears under the next timesheet month, May).
        window_start = (prev_month_end + _date.resolution) if prev_month_end \
                       else _date(tracking_year, 1, 1)

        # Additions in window: first contract start for this customer falls within window.
        additions = _run_scalar(conn, """
            SELECT COUNT(DISTINCT ResourceId) FROM ClientResources cr
            WHERE CustomerName=%s
              AND (SELECT MIN(cr2.StartDate) FROM ClientResources cr2
                   WHERE cr2.CustomerName=cr.CustomerName AND cr2.ResourceId=cr.ResourceId)
                  BETWEEN %s AND %s
        """, (cname, window_start, month_end)) or 0

        # Exits in window: last contract end for this resource falls within window,
        # and no active contracts remain.
        exits = _run_scalar(conn, """
            SELECT COUNT(DISTINCT ResourceId) FROM ClientResources cr
            WHERE CustomerName=%s AND EndDate IS NOT NULL
              AND EndDate BETWEEN %s AND %s
              AND NOT EXISTS (
                  SELECT 1 FROM ClientResources cr2
                  WHERE cr2.CustomerName=cr.CustomerName AND cr2.ResourceId=cr.ResourceId
                    AND (cr2.EndDate IS NULL OR cr2.EndDate > cr.EndDate)
              )
        """, (cname, window_start, month_end)) or 0

        cur = conn.cursor()
        # Find each resource's first join date, then look up their name/project
        cur.execute("""
            SELECT cr.EmployeeName, cr.ProjectName, first.JoinDate
            FROM (
                SELECT ResourceId, CustomerName, MIN(StartDate) AS JoinDate
                FROM ClientResources
                WHERE CustomerName=%s
                GROUP BY ResourceId, CustomerName
            ) first
            JOIN ClientResources cr ON cr.ResourceId=first.ResourceId
                                   AND cr.CustomerName=first.CustomerName
                                   AND cr.StartDate=first.JoinDate
            WHERE first.JoinDate BETWEEN %s AND %s
            GROUP BY cr.EmployeeName, cr.ProjectName, first.JoinDate
            ORDER BY first.JoinDate
        """, (cname, window_start, month_end))
        joiners = [{"name": r[0], "project": r[1], "date": str(r[2])} for r in cur.fetchall()]
        cur.close()

        cur = conn.cursor()
        cur.execute("""
            SELECT cr.EmployeeName, cr.ProjectName, cr.EndDate
            FROM ClientResources cr
            WHERE cr.CustomerName=%s AND cr.EndDate IS NOT NULL
              AND cr.EndDate BETWEEN %s AND %s
              AND NOT EXISTS (
                  SELECT 1 FROM ClientResources cr2
                  WHERE cr2.CustomerName=cr.CustomerName AND cr2.ResourceId=cr.ResourceId
                    AND (cr2.EndDate IS NULL OR cr2.EndDate > cr.EndDate)
              )
            GROUP BY cr.EmployeeName, cr.ProjectName, cr.EndDate ORDER BY cr.EndDate
        """, (cname, window_start, month_end))
        leavers = [{"name": r[0], "project": r[1], "date": str(r[2])} for r in cur.fetchall()]
        cur.close()

        prev_month_end = month_end   # carry forward for next iteration's window_start

        bench    = max(target - billing_count, 0)
        result.append({
            "year":          year,
            "month":         month,
            "label":         _date(year, month, 1).strftime("%b %Y"),
            "target":        target,
            "billing_count": billing_count,
            "bench_count":   bench,
            "bench_pct":     round(bench / target * 100, 1)   if target else 0.0,
            "billing_pct":   round(billing_count / target * 100, 1) if target else 0.0,
            "total_hours":   total_hours,
            "avg_hours_fte": round(total_hours / billing_count, 1) if billing_count else 0.0,
            "additions":     int(additions),
            "exits":         int(exits),
            "attrition_pct": round(exits / target * 100, 1)   if target else 0.0,
            "joiners":       joiners,
            "leavers":       leavers,
        })
    return result


def _latest_timesheet_month(conn, cname: str) -> tuple[int, int] | None:
    """Return (year, month) of the most recent timesheet entry for a customer, or None."""
    row = _run_scalar(
        conn,
        "SELECT TimesheetYear*100 + TimesheetMonth "
        "FROM ResourceTimesheets rt "
        "JOIN ClientResources cr ON rt.ResourceId=cr.ResourceId AND rt.ProjectId=cr.ProjectId "
        "WHERE cr.CustomerName=%s "
        "ORDER BY TimesheetYear DESC, TimesheetMonth DESC LIMIT 1",
        (cname,),
    )
    return divmod(int(row), 100) if row else None


def compute_billability_actuals(conn, customer_key: str, *_args, **_kwargs) -> dict:
    """
    Annual billability summary — fully date-filter-independent.

    Averages Billing %, Bench %, and Hrs/FTE across ALL available timesheet
    months so the scorecard reflects the entire year, not just one month.
    Bench duration uses the average tenure of all exited resources YTD.

    Returns  { billing_count, bench_rate, bench_duration, billable_hours }
    """
    cname = _CUSTOMER_CODE.get(customer_key.lower())
    if not cname:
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
    cname = _CUSTOMER_CODE.get(customer_key.lower())
    if not cname:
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

    # New-joiner early attrition: joiners who left within 90 days
    try:
        early_exits = _run_scalar(conn, """
            SELECT COUNT(DISTINCT ResourceId)
            FROM ClientResources
            WHERE CustomerName=%s
              AND EndDate IS NOT NULL
              AND DATEDIFF(EndDate, StartDate) <= 90
        """, (cname,)) or 0
        total_joiners = _run_scalar(conn, """
            SELECT COUNT(DISTINCT ResourceId)
            FROM ClientResources
            WHERE CustomerName=%s AND StartDate >= (
                SELECT MIN(MAKEDATE(TimesheetYear, 1) + INTERVAL (TimesheetMonth-1) MONTH)
                FROM ResourceTimesheets rt2
                JOIN ClientResources cr2 ON rt2.ResourceId=cr2.ResourceId
                                        AND rt2.ProjectId=cr2.ProjectId
                WHERE cr2.CustomerName=%s
            )
        """, (cname, cname)) or 1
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
