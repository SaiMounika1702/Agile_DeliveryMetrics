"""
generate_sprint_report.py
-------------------------
Generates Adroitent-style sprint delivery PDF reports for each client/board.

Sections per report:
  1. Cover page
  2. Month Highlights  (completed tickets this month)
  3. Delivery by Sprint table  (board-wise, last 6 sprints)
  4. Sprint Comparison chart   (last 3 closed sprints, grouped bar)
  5. Individual Performance    (per-assignee bar chart, last 4 sprints)

Usage:
  python reports/generate_sprint_report.py            # current month, all clients
  python reports/generate_sprint_report.py --month 2026-03   # specific month
  python reports/generate_sprint_report.py --client tp       # single client
"""

import argparse
import configparser
import io
import os
import textwrap
from datetime import date, datetime
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.patches as mpatches
import mysql.connector
import numpy as np
import pandas as pd
from reportlab.lib import colors
from reportlab.lib.colors import HexColor
from reportlab.lib.enums import TA_CENTER, TA_LEFT, TA_RIGHT
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import cm, mm
from reportlab.platypus import (
    Image, PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle,
    HRFlowable, KeepTogether,
)
from reportlab.pdfgen import canvas as pdfcanvas

# ── Brand colours ──────────────────────────────────────────────────────────────
ORANGE      = HexColor("#E8551A")   # Adroitent orange
DARK_NAVY   = HexColor("#1F3864")   # Table header background
LIGHT_BLUE  = HexColor("#D6E4F0")   # Alternating table row
MID_BLUE    = HexColor("#4472C4")   # Chart bar 1 (planned)
CHART_ORG   = HexColor("#E8551A")   # Chart bar 2 (completed)
CHART_GRAY  = HexColor("#A6A6A6")   # Chart bar 3
CHART_YEL   = HexColor("#FFC000")   # Chart bar 4
GREEN_RAG   = HexColor("#70AD47")
AMBER_RAG   = HexColor("#FFC000")
RED_RAG     = HexColor("#FF0000")
WHITE       = colors.white
BLACK       = colors.black

PAGE_W, PAGE_H = landscape(A4)

CONFIG_PATH  = Path(__file__).parent.parent / "config" / "config.ini"
REPORTS_DIR  = Path(__file__).parent
RECENT_DAYS  = 90   # boards/sprints older than this many days from today are excluded

# ── DB ─────────────────────────────────────────────────────────────────────────

def get_conn(cfg):
    return mysql.connector.connect(
        host     = cfg.get("db", "db_server"),
        database = cfg.get("db", "db_database"),
        user     = cfg.get("db", "db_username"),
        password = cfg.get("db", "db_password"),
        port     = cfg.getint("db", "db_port", fallback=3306),
    )

def qdf(conn, sql, params=()):
    return pd.read_sql(sql, conn, params=params)

# ── Data queries ───────────────────────────────────────────────────────────────

SPRINT_METRICS_SQL = {
    "wk": """
        SELECT base.SprintName, base.SprintState, base.SprintStartDate, base.SprintEndDate,
               base.BoardName, base.Assignee,
               COUNT(*)                                                                      AS Assigned,
               SUM(base.IsDone)                                                              AS Completed,
               COALESCE(SUM(base.StoryPoints), 0)                                            AS SPAssigned,
               COALESCE(SUM(CASE WHEN base.IsDone THEN base.StoryPoints ELSE 0 END), 0)     AS SPCompleted,
               SUM(CASE WHEN base.IssueType = 'Bug' THEN 1 ELSE 0 END)                      AS Bugs,
               SUM(CASE WHEN base.CurrentStatus = 'On Hold' THEN 1 ELSE 0 END)              AS Blocked
        FROM (
            SELECT DISTINCT wkt.WKTicketId,
                   COALESCE(wkt.StoryPoints, 0) AS StoryPoints,
                   CASE WHEN wkt.CurrentStatus IN ('Done','Closed','Resolved','Released') THEN 1 ELSE 0 END AS IsDone,
                   wkt.CurrentAssignee AS Assignee,
                   wkt.IssueType, wkt.CurrentStatus,
                   wkts.SprintName, wkts.SprintState, wkts.SprintStartDate, wkts.SprintEndDate,
                   wkts.BoardName
            FROM WKTickets wkt
            JOIN WKUsers wku ON wku.ClientId=wkt.ClientId AND wku.DisplayName=wkt.CurrentAssignee AND wku.IsApprovedAssignee=1
            JOIN WKTicketSprints wkts ON wkt.WKTicketId=wkts.WKTicketId
            JOIN (SELECT s2.WKTicketId, MAX(s2.SprintStartDate) AS max_start
                  FROM WKTicketSprints s2
                  WHERE s2.SprintStartDate IS NOT NULL AND s2.SprintStartDate <= CURDATE()
                  GROUP BY s2.WKTicketId) lsp
              ON lsp.WKTicketId=wkt.WKTicketId AND wkts.SprintStartDate=lsp.max_start
            WHERE wkt.ClientId=%s AND wkt.IssueType!='Sub-task'
              AND wkts.SprintStartDate IS NOT NULL
        ) base
        GROUP BY base.SprintName, base.SprintState, base.SprintStartDate, base.SprintEndDate,
                 base.BoardName, base.Assignee
        ORDER BY base.SprintStartDate DESC, base.BoardName, base.SprintName, base.Assignee
    """,
    "tp": """
        SELECT base.SprintName, base.SprintState, base.SprintStartDate, base.SprintEndDate,
               base.BoardName, base.Assignee,
               COUNT(*)                                                                      AS Assigned,
               SUM(base.IsDone)                                                              AS Completed,
               COALESCE(SUM(base.StoryPoints), 0)                                            AS SPAssigned,
               COALESCE(SUM(CASE WHEN base.IsDone THEN base.StoryPoints ELSE 0 END), 0)     AS SPCompleted,
               SUM(CASE WHEN base.IssueType IN ('Bug','Bug Fix','Story Defect','Break Fix') THEN 1 ELSE 0 END) AS Bugs,
               SUM(CASE WHEN base.CurrentStatus = 'Blocked' THEN 1 ELSE 0 END)              AS Blocked
        FROM (
            SELECT DISTINCT tpt.TPTicketId,
                   COALESCE(tpt.StoryPoints, 0) AS StoryPoints,
                   CASE WHEN tpt.CurrentStatus IN ('Done','Closed','Resolved','Released') THEN 1 ELSE 0 END AS IsDone,
                   tpt.CurrentAssignee AS Assignee,
                   tpt.IssueType, tpt.CurrentStatus,
                   tpts.SprintName, tpts.SprintState, tpts.SprintStartDate, tpts.SprintEndDate,
                   tpts.BoardName
            FROM TPTickets tpt
            JOIN TPUsers tpu ON tpu.ClientId=tpt.ClientId AND tpu.DisplayName=tpt.CurrentAssignee AND tpu.IsApprovedAssignee=1
            JOIN TPTicketSprints tpts ON tpt.TPTicketId=tpts.TPTicketId
            JOIN (SELECT s2.TPTicketId, MAX(s2.SprintStartDate) AS max_start
                  FROM TPTicketSprints s2
                  WHERE s2.SprintStartDate IS NOT NULL AND s2.SprintStartDate <= CURDATE()
                  GROUP BY s2.TPTicketId) lsp
              ON lsp.TPTicketId=tpt.TPTicketId AND tpts.SprintStartDate=lsp.max_start
            WHERE tpt.ClientId=%s AND tpt.IssueType!='Sub-task'
              AND tpts.SprintStartDate IS NOT NULL
        ) base
        GROUP BY base.SprintName, base.SprintState, base.SprintStartDate, base.SprintEndDate,
                 base.BoardName, base.Assignee
        ORDER BY base.SprintStartDate DESC, base.BoardName, base.SprintName, base.Assignee
    """,
    "ldi": """
        SELECT base.SprintName, base.SprintState, base.SprintStartDate, base.SprintEndDate,
               base.BoardName, base.Assignee,
               COUNT(*)                                                                      AS Assigned,
               SUM(base.IsDone)                                                              AS Completed,
               COALESCE(SUM(base.StoryPoints), 0)                                            AS SPAssigned,
               COALESCE(SUM(CASE WHEN base.IsDone THEN base.StoryPoints ELSE 0 END), 0)     AS SPCompleted,
               SUM(CASE WHEN base.IssueType = 'Bug' THEN 1 ELSE 0 END)                      AS Bugs,
               0                                                                             AS Blocked
        FROM (
            SELECT DISTINCT ldt.LDITicketId,
                   COALESCE(ldt.StoryPoints, 0) AS StoryPoints,
                   CASE WHEN ldt.CurrentStatus IN ('Done','Closed','Resolved','Released') THEN 1 ELSE 0 END AS IsDone,
                   ldt.CurrentAssignee AS Assignee,
                   ldt.IssueType, ldt.CurrentStatus,
                   ldts.SprintName, ldts.SprintState, ldts.SprintStartDate, ldts.SprintEndDate,
                   ldts.BoardName
            FROM LDITickets ldt
            JOIN LDIUsers ldu ON ldu.ClientId=ldt.ClientId AND ldu.DisplayName=ldt.CurrentAssignee AND ldu.IsApprovedAssignee=1
            JOIN LDITicketSprints ldts ON ldt.LDITicketId=ldts.LDITicketId
            JOIN (SELECT s2.LDITicketId, MAX(s2.SprintStartDate) AS max_start
                  FROM LDITicketSprints s2
                  WHERE s2.SprintStartDate IS NOT NULL AND s2.SprintStartDate <= CURDATE()
                  GROUP BY s2.LDITicketId) lsp
              ON lsp.LDITicketId=ldt.LDITicketId AND ldts.SprintStartDate=lsp.max_start
            WHERE ldt.ClientId=%s AND ldt.IssueType!='Sub-task'
              AND ldts.SprintStartDate IS NOT NULL
        ) base
        GROUP BY base.SprintName, base.SprintState, base.SprintStartDate, base.SprintEndDate,
                 base.BoardName, base.Assignee
        ORDER BY base.SprintStartDate DESC, base.BoardName, base.SprintName, base.Assignee
    """,
}

HIGHLIGHTS_SQL = {
    "wk":  "SELECT IssueKey, IssueSummary, CurrentStatus, CurrentAssignee FROM WKTickets  WHERE ClientId=%s AND CurrentStatus IN ('Done','Closed','Resolved','Released') AND IssueResolvedAt >= %s AND IssueResolvedAt < %s AND IssueType!='Sub-task' ORDER BY IssueResolvedAt DESC",
    "tp":  "SELECT IssueKey, IssueSummary, CurrentStatus, CurrentAssignee FROM TPTickets  WHERE ClientId=%s AND CurrentStatus IN ('Done','Closed','Resolved','Released') AND IssueResolvedAt >= %s AND IssueResolvedAt < %s AND IssueType!='Sub-task' ORDER BY IssueResolvedAt DESC",
    "ldi": "SELECT IssueKey, IssueSummary, CurrentStatus, CurrentAssignee FROM LDITickets WHERE ClientId=%s AND CurrentStatus IN ('Done','Closed','Resolved','Released') AND IssueResolvedAt >= %s AND IssueResolvedAt < %s AND IssueType!='Sub-task' ORDER BY IssueResolvedAt DESC",
}

# ── Styles ─────────────────────────────────────────────────────────────────────

def make_styles():
    s = getSampleStyleSheet()
    def ps(name, **kw):
        return ParagraphStyle(name, **kw)

    return {
        "title":      ps("title",      fontSize=28, textColor=WHITE,   alignment=TA_CENTER, fontName="Helvetica-Bold", spaceAfter=6),
        "subtitle":   ps("subtitle",   fontSize=18, textColor=WHITE,   alignment=TA_CENTER, fontName="Helvetica",      spaceAfter=4),
        "tagline":    ps("tagline",    fontSize=10, textColor=WHITE,   alignment=TA_CENTER, fontName="Helvetica-Oblique"),
        "section":    ps("section",    fontSize=16, textColor=DARK_NAVY, fontName="Helvetica-Bold", spaceAfter=8, spaceBefore=4),
        "body":       ps("body",       fontSize=9,  textColor=BLACK,   fontName="Helvetica", leading=13),
        "bullet":     ps("bullet",     fontSize=9,  textColor=BLACK,   fontName="Helvetica", leftIndent=12, bulletIndent=0, leading=14),
        "cell_hdr":   ps("cell_hdr",   fontSize=8,  textColor=WHITE,   fontName="Helvetica-Bold", alignment=TA_CENTER),
        "cell":       ps("cell",       fontSize=8,  textColor=BLACK,   fontName="Helvetica",      alignment=TA_CENTER),
        "cell_l":     ps("cell_l",     fontSize=8,  textColor=BLACK,   fontName="Helvetica",      alignment=TA_LEFT),
        "rag_g":      ps("rag_g",      fontSize=8,  textColor=HexColor("#375623"), fontName="Helvetica-Bold", alignment=TA_CENTER),
        "rag_a":      ps("rag_a",      fontSize=8,  textColor=HexColor("#7F6000"), fontName="Helvetica-Bold", alignment=TA_CENTER),
        "rag_r":      ps("rag_r",      fontSize=8,  textColor=HexColor("#9C0006"), fontName="Helvetica-Bold", alignment=TA_CENTER),
    }

ST = make_styles()

# ── Page usable area (landscape A4 minus margins + header/footer strips) ───────
# Page: 297 × 210 mm  |  margins: 15mm L/R, 18mm top, 14mm bottom
# Header strip: 10mm, footer strip: 6mm
USABLE_W_CM = 26.7   # cm  (297 - 2×15 mm)
USABLE_H_CM = 15.2   # cm  (210 - 18 - 14 - 10 - 6 mm, minus section title ~6mm)

# matplotlib figure sizes in inches (1 cm ≈ 0.3937 in)
FIG_W_IN = USABLE_W_CM * 0.3937   # ≈ 10.5 in  — full page width
FIG_H_IN = USABLE_H_CM * 0.3937   # ≈  6.0 in  — full page height (chart only)
FIG_H_HALF_IN = FIG_H_IN / 2      # ≈  3.0 in  — half height (2-row grid)

# ── Chart helpers ──────────────────────────────────────────────────────────────

def _fig_to_image(fig, width_cm=None, height_cm=None):
    """Render figure to a ReportLab Image sized to the usable page area."""
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=150, bbox_inches="tight")
    plt.close(fig)
    buf.seek(0)
    w = (width_cm  or USABLE_W_CM) * cm
    h = (height_cm or USABLE_H_CM) * cm
    return Image(buf, width=w, height=h)


def _bar_labels(ax, bars, fmt="{:.0f}"):
    for bar in bars:
        h = bar.get_height()
        if h > 0:
            ax.text(bar.get_x() + bar.get_width() / 2, h + 0.2,
                    fmt.format(h), ha="center", va="bottom", fontsize=8, fontweight="bold")


def _style_ax(ax):
    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)
    ax.yaxis.grid(True, alpha=0.25, linestyle="--")
    ax.set_axisbelow(True)


def chart_sprint_comparison(sprint_df, title="Sprint Comparison — Last 3 Completed Sprints"):
    """Full-page-width grouped bar: Planned / Completed / SP Assigned / SP Completed."""
    closed = sprint_df[sprint_df["SprintState"].str.lower().isin(["closed", "done", "complete"])]
    recent = (closed.groupby(["SprintName", "SprintStartDate"])
              .agg(Assigned=("Assigned", "sum"), Completed=("Completed", "sum"),
                   SPAssigned=("SPAssigned", "sum"), SPCompleted=("SPCompleted", "sum"))
              .reset_index()
              .sort_values("SprintStartDate", ascending=False)
              .head(3)
              .iloc[::-1])

    if recent.empty:
        return None

    sprints = [textwrap.fill(s, 22) for s in recent["SprintName"]]
    x = np.arange(len(sprints))
    w = 0.20

    fig, ax = plt.subplots(figsize=(FIG_W_IN, FIG_H_IN))
    b1 = ax.bar(x - w*1.5, recent["Assigned"],    w, label="Planned",      color="#4472C4", zorder=3)
    b2 = ax.bar(x - w*0.5, recent["Completed"],   w, label="Completed",    color="#E8551A", zorder=3)
    b3 = ax.bar(x + w*0.5, recent["SPAssigned"],  w, label="SP Assigned",  color="#A6A6A6", zorder=3)
    b4 = ax.bar(x + w*1.5, recent["SPCompleted"], w, label="SP Completed", color="#FFC000", zorder=3)

    for bars in [b1, b2, b3, b4]:
        _bar_labels(ax, bars)

    ax.set_xticks(x)
    ax.set_xticklabels(sprints, fontsize=10)
    ax.set_ylabel("# Items / Story Points", fontsize=10)
    ax.set_title(title, fontsize=13, fontweight="bold", color="#1F3864", pad=14)
    ax.legend(fontsize=10, loc="upper left", framealpha=0.9)
    _style_ax(ax)
    fig.tight_layout(pad=1.5)
    return _fig_to_image(fig)


def _short_name(name):
    """Display name: first word (handles both 'First Last' and 'Last, First' formats)."""
    parts = str(name).split(",")
    return parts[0].strip() if len(parts) >= 2 else str(name).split()[0]


def _perf_grid(sprint_df, sprint_names, col_a, col_b, label_a, label_b,
               color_a, color_b, y_label, suptitle):
    """
    Generic 2×2 subplot grid — one subplot per sprint.
    X-axis sorted alphabetically by resource name.
    """
    n = len(sprint_names)
    if n == 0:
        return None

    cols = 2 if n > 1 else 1
    rows = (n + 1) // 2

    fig, axes = plt.subplots(rows, cols, figsize=(FIG_W_IN, FIG_H_IN), squeeze=False)

    for idx, sname in enumerate(sprint_names):
        r, c = divmod(idx, cols)
        ax = axes[r][c]
        grp = sprint_df[sprint_df["SprintName"] == sname]
        if grp.empty:
            ax.axis("off")
            continue

        agg = (grp.groupby("Assignee")
               .agg(**{col_a: (col_a, "sum"), col_b: (col_b, "sum")})
               .reset_index()
               .sort_values("Assignee", ascending=True))   # alphabetical by name

        labels = [_short_name(nm) for nm in agg["Assignee"]]
        x = np.arange(len(labels))
        w = 0.35
        b1 = ax.bar(x - w/2, agg[col_a],            w, label=label_a, color=color_a, zorder=3)
        b2 = ax.bar(x + w/2, agg[col_b].astype(int), w, label=label_b, color=color_b, zorder=3)
        _bar_labels(ax, b1)
        _bar_labels(ax, b2)

        ax.set_xticks(x)
        ax.set_xticklabels(labels, fontsize=9, rotation=15, ha="right")
        ax.set_ylabel(y_label, fontsize=8)
        ax.set_title(textwrap.fill(sname, 40), fontsize=10, fontweight="bold", color="#1F3864", pad=8)
        ax.legend(fontsize=9, loc="upper right", framealpha=0.9)
        _style_ax(ax)

    for idx in range(n, rows * cols):
        r, c = divmod(idx, cols)
        axes[r][c].axis("off")

    fig.suptitle(suptitle, fontsize=12, fontweight="bold", color="#1F3864", y=1.01)
    fig.tight_layout(pad=1.5, h_pad=2.5, w_pad=2.0)
    return _fig_to_image(fig)


def chart_individual_performance_grid(sprint_df, sprint_names):
    """2×2 grid — Tickets Assigned vs Completed per sprint, x sorted by name."""
    return _perf_grid(
        sprint_df, sprint_names,
        "Assigned", "Completed", "Assigned", "Completed",
        "#4472C4", "#E8551A", "# Tickets",
        "Individual Performance — Tickets per Sprint",
    )


def chart_individual_sp_grid(sprint_df, sprint_names):
    """2×2 grid — SP Assigned vs SP Completed per sprint, x sorted by name."""
    return _perf_grid(
        sprint_df, sprint_names,
        "SPAssigned", "SPCompleted", "SP Assigned", "SP Completed",
        "#A6A6A6", "#FFC000", "Story Points",
        "Individual Performance — Story Points per Sprint",
    )

# ── PDF building blocks ────────────────────────────────────────────────────────

def _rag(pct):
    if pct >= 80:  return ("🟢 Green",  ST["rag_g"])
    if pct >= 50:  return ("🟡 Amber",  ST["rag_a"])
    return ("🔴 Red",    ST["rag_r"])


def cover_page(elements, client_name, month_label):
    """Full-page cover with orange gradient-style background."""
    elements.append(Spacer(1, 3.5 * cm))
    elements.append(Paragraph("Agility. Delivered.", ST["tagline"]))
    elements.append(Spacer(1, 1.5 * cm))
    elements.append(Paragraph("Sprint Delivery Report", ST["title"]))
    elements.append(Spacer(1, 0.5 * cm))
    elements.append(Paragraph(client_name, ST["subtitle"]))
    elements.append(Spacer(1, 0.3 * cm))
    elements.append(Paragraph(month_label, ST["subtitle"]))
    elements.append(Spacer(1, 2 * cm))
    elements.append(Paragraph("'make the difference'", ST["tagline"]))
    elements.append(PageBreak())


def highlights_section(elements, highlights_df, month_label):
    elements.append(Paragraph(f"{month_label} — Month Highlights", ST["section"]))
    elements.append(HRFlowable(width="100%", thickness=2, color=ORANGE, spaceAfter=8))

    if highlights_df.empty:
        elements.append(Paragraph("No resolved tickets found for this month.", ST["body"]))
    else:
        shown = highlights_df.head(12)
        for _, row in shown.iterrows():
            summary = str(row.get("IssueSummary", ""))[:120]
            assignee = str(row.get("CurrentAssignee", ""))
            bullet = f"<b>{row['IssueKey']}</b>  {summary}  <i>({assignee})</i>"
            elements.append(Paragraph(bullet, ST["bullet"], bulletText="➤"))
        if len(highlights_df) > 12:
            elements.append(Paragraph(f"… and {len(highlights_df)-12} more tickets resolved this month.", ST["body"]))

    elements.append(PageBreak())


def sprint_table_section(elements, sprint_df, board_name, month_start, month_end):
    """Table showing sprint metrics; highlights current-month sprints."""
    board_df = sprint_df[sprint_df["BoardName"] == board_name].copy() if board_name else sprint_df.copy()

    # Aggregate to sprint level — sprint_df is already filtered to RECENT_DAYS
    agg = (board_df.groupby(["SprintName", "SprintState", "SprintStartDate", "SprintEndDate"])
           .agg(Assigned=("Assigned", "sum"), Completed=("Completed", "sum"),
                SPAssigned=("SPAssigned", "sum"), SPCompleted=("SPCompleted", "sum"))
           .reset_index()
           .sort_values("SprintStartDate", ascending=False)
           .head(4))

    if agg.empty:
        return

    title = f"Delivery by Sprint — {board_name}" if board_name else "Delivery by Sprint"
    elements.append(Paragraph(title, ST["section"]))
    elements.append(HRFlowable(width="100%", thickness=2, color=ORANGE, spaceAfter=8))

    hdr = ["Sprint", "Period", "State", "Planned", "Completed", "Compl %",
           "Bugs", "Blocked", "SP Assigned", "SP Done", "SP %", "RAG"]
    rows = [hdr]

    for _, r in agg.iterrows():
        pct    = (r["Completed"] / r["Assigned"] * 100) if r["Assigned"] else 0
        sp_pct = (r["SPCompleted"] / r["SPAssigned"] * 100) if r["SPAssigned"] else 0
        rag, rag_st = _rag(pct)
        start = r["SprintStartDate"].strftime("%d %b") if pd.notna(r["SprintStartDate"]) else ""
        end   = r["SprintEndDate"].strftime("%d %b %Y") if pd.notna(r["SprintEndDate"]) else ""
        period = f"{start} – {end}" if start else "—"
        state  = str(r["SprintState"] or "").capitalize()
        bugs    = int(r.get("Bugs",    0) or 0)
        blocked = int(r.get("Blocked", 0) or 0)
        rows.append([
            Paragraph(str(r["SprintName"]), ST["cell_l"]),
            Paragraph(period, ST["cell"]),
            Paragraph(state, ST["cell"]),
            Paragraph(str(int(r["Assigned"])), ST["cell"]),
            Paragraph(str(int(r["Completed"])), ST["cell"]),
            Paragraph(f"{pct:.0f}%", ST["cell"]),
            Paragraph(str(bugs),    ST["cell"]),
            Paragraph(str(blocked), ST["cell"]),
            Paragraph(f"{r['SPAssigned']:.0f}", ST["cell"]),
            Paragraph(f"{r['SPCompleted']:.0f}", ST["cell"]),
            Paragraph(f"{sp_pct:.0f}%", ST["cell"]),
            Paragraph(rag, rag_st),
        ])

    # 12 columns fitting 267mm usable width
    col_w = [5.0*cm, 3.2*cm, 1.8*cm, 1.7*cm, 2.0*cm, 1.7*cm, 1.5*cm, 1.8*cm, 2.0*cm, 2.0*cm, 1.7*cm, 2.3*cm]
    tbl = Table(rows, colWidths=col_w, repeatRows=1)
    tbl.setStyle(TableStyle([
        ("BACKGROUND",    (0, 0), (-1, 0),  DARK_NAVY),
        ("TEXTCOLOR",     (0, 0), (-1, 0),  WHITE),
        ("FONTNAME",      (0, 0), (-1, 0),  "Helvetica-Bold"),
        ("FONTSIZE",      (0, 0), (-1, -1), 9),
        ("ALIGN",         (1, 0), (-1, 0),  "CENTER"),
        ("ROWBACKGROUNDS",(0, 1), (-1, -1), [WHITE, LIGHT_BLUE]),
        ("GRID",          (0, 0), (-1, -1), 0.3, HexColor("#CCCCCC")),
        ("VALIGN",        (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING",    (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
    ]))
    elements.append(tbl)
    elements.append(PageBreak())


def comparison_section(elements, sprint_df, board_name):
    """Full-page-width sprint comparison chart — occupies its own page."""
    board_df = sprint_df[sprint_df["BoardName"] == board_name].copy() if board_name else sprint_df.copy()
    title = f"Sprint Comparison — {board_name}" if board_name else "Sprint Comparison"
    img = chart_sprint_comparison(board_df, title)
    if img:
        elements.append(img)
        elements.append(PageBreak())


def individual_performance_section(elements, sprint_df, board_name):
    """
    Two full-page 2×2 figures covering the last 4 sprints:
      1. Tickets Assigned vs Completed (x sorted by name)
      2. SP Assigned vs SP Completed   (x sorted by name)
    """
    board_df = sprint_df[sprint_df["BoardName"] == board_name].copy() if board_name else sprint_df.copy()

    recent_sprints = (board_df.sort_values("SprintStartDate", ascending=False)
                     ["SprintName"].drop_duplicates().tolist()[:4])

    if not recent_sprints:
        return

    for fn in (chart_individual_performance_grid, chart_individual_sp_grid):
        img = fn(board_df, recent_sprints)
        if img:
            elements.append(img)
            elements.append(PageBreak())


def current_month_section(elements, sprint_df, board_name, month_start, month_end, month_label):
    """Detailed table for sprints that overlap the current month."""
    board_df = sprint_df[sprint_df["BoardName"] == board_name].copy() if board_name else sprint_df.copy()

    ms = pd.Timestamp(month_start)
    me = pd.Timestamp(month_end)
    board_df["SprintStartDate"] = pd.to_datetime(board_df["SprintStartDate"])
    board_df["SprintEndDate"]   = pd.to_datetime(board_df["SprintEndDate"])

    month_sprints = board_df[
        (board_df["SprintStartDate"] <= me) &
        (board_df["SprintEndDate"]   >= ms)
    ]

    if month_sprints.empty:
        return

    sprint_names = month_sprints["SprintName"].drop_duplicates().tolist()
    title = f"{month_label} — Sprint Details  ({board_name})" if board_name else f"{month_label} — Sprint Details"
    elements.append(Paragraph(title, ST["section"]))
    elements.append(HRFlowable(width="100%", thickness=2, color=ORANGE, spaceAfter=8))

    for sname in sprint_names:
        s_df = month_sprints[month_sprints["SprintName"] == sname]
        total_assigned  = int(s_df["Assigned"].sum())
        total_completed = int(s_df["Completed"].sum())
        sp_assigned     = float(s_df["SPAssigned"].sum())
        sp_completed    = float(s_df["SPCompleted"].sum())
        pct = (total_completed / total_assigned * 100) if total_assigned else 0

        state = str(s_df["SprintState"].iloc[0]).capitalize()
        start = s_df["SprintStartDate"].iloc[0]
        end   = s_df["SprintEndDate"].iloc[0]
        period = f"{start.strftime('%d %b')} → {end.strftime('%d %b %Y')}"

        elements.append(Paragraph(
            f"<b>{sname}</b>  &nbsp; <font color='grey'>{period}  [{state}]</font>",
            ST["body"]
        ))
        elements.append(Spacer(1, 3))

        hdr = ["Assignee", "Assigned", "Completed", "Compl %", "Bugs", "Blocked", "SP Assigned", "SP Done", "RAG"]
        rows = [hdr]
        for _, row in s_df.sort_values("Assigned", ascending=False).iterrows():
            rpct = (row["Completed"] / row["Assigned"] * 100) if row["Assigned"] else 0
            rag, rag_st = _rag(rpct)
            rows.append([
                Paragraph(str(row["Assignee"]), ST["cell_l"]),
                Paragraph(str(int(row["Assigned"])),              ST["cell"]),
                Paragraph(str(int(row["Completed"])),             ST["cell"]),
                Paragraph(f"{rpct:.0f}%",                         ST["cell"]),
                Paragraph(str(int(row.get("Bugs",    0) or 0)),   ST["cell"]),
                Paragraph(str(int(row.get("Blocked", 0) or 0)),   ST["cell"]),
                Paragraph(f"{row['SPAssigned']:.0f}",             ST["cell"]),
                Paragraph(f"{row['SPCompleted']:.0f}",            ST["cell"]),
                Paragraph(rag, rag_st),
            ])

        # Total row
        total_bugs    = int(s_df.get("Bugs",    pd.Series([0])).sum())
        total_blocked = int(s_df.get("Blocked", pd.Series([0])).sum())
        total_pct = (total_completed / total_assigned * 100) if total_assigned else 0
        rag_t, rag_ts = _rag(total_pct)
        rows.append([
            Paragraph("<b>TOTAL</b>",               ST["cell_l"]),
            Paragraph(f"<b>{total_assigned}</b>",   ST["cell"]),
            Paragraph(f"<b>{total_completed}</b>",  ST["cell"]),
            Paragraph(f"<b>{total_pct:.0f}%</b>",  ST["cell"]),
            Paragraph(f"<b>{total_bugs}</b>",       ST["cell"]),
            Paragraph(f"<b>{total_blocked}</b>",    ST["cell"]),
            Paragraph(f"<b>{sp_assigned:.0f}</b>",  ST["cell"]),
            Paragraph(f"<b>{sp_completed:.0f}</b>", ST["cell"]),
            Paragraph(rag_t, rag_ts),
        ])

        col_w = [5.8*cm, 2.0*cm, 2.2*cm, 1.8*cm, 1.6*cm, 1.8*cm, 2.4*cm, 2.2*cm, 2.2*cm]
        tbl = Table(rows, colWidths=col_w, repeatRows=1)
        tbl.setStyle(TableStyle([
            ("BACKGROUND",    (0, 0), (-1, 0),   DARK_NAVY),
            ("TEXTCOLOR",     (0, 0), (-1, 0),   WHITE),
            ("FONTNAME",      (0, 0), (-1, 0),   "Helvetica-Bold"),
            ("FONTSIZE",      (0, 0), (-1, -1),  8),
            ("ALIGN",         (0, 0), (-1, 0),   "CENTER"),
            ("BACKGROUND",    (0, -1), (-1, -1), HexColor("#E2EFDA")),
            ("ROWBACKGROUNDS",(0, 1), (-1, -2),  [WHITE, LIGHT_BLUE]),
            ("GRID",          (0, 0), (-1, -1),  0.3, HexColor("#CCCCCC")),
            ("VALIGN",        (0, 0), (-1, -1),  "MIDDLE"),
            ("TOPPADDING",    (0, 0), (-1, -1),  4),
            ("BOTTOMPADDING", (0, 0), (-1, -1),  4),
        ]))
        elements.append(tbl)
        elements.append(Spacer(1, 0.5 * cm))

    elements.append(PageBreak())

def _person_hbar(sprint_df, board_name, col_a, col_b, label_a, label_b,
                 color_a, color_b, x_label, title_suffix):
    """Generic horizontal bar chart sorted A→Z by resource name."""
    board_df = sprint_df[sprint_df["BoardName"] == board_name].copy() if board_name else sprint_df.copy()
    agg = (board_df.groupby("Assignee")
           .agg(**{col_a: (col_a, "sum"), col_b: (col_b, "sum")})
           .reset_index()
           .sort_values("Assignee", ascending=True))   # alphabetical A at bottom

    if agg.empty:
        return None

    labels = [_short_name(n) for n in agg["Assignee"]]
    y = np.arange(len(labels))
    h = 0.35
    fig, ax = plt.subplots(figsize=(FIG_W_IN, max(FIG_H_IN, len(labels) * 0.45 + 1.2)))
    b1 = ax.barh(y + h / 2, agg[col_a], h, label=label_a, color=color_a, zorder=3)
    b2 = ax.barh(y - h / 2, agg[col_b], h, label=label_b, color=color_b, zorder=3)

    for bar in list(b1) + list(b2):
        v = bar.get_width()
        if v > 0:
            ax.text(v + 0.15, bar.get_y() + bar.get_height() / 2,
                    f"{v:.0f}", va="center", fontsize=8, fontweight="bold")

    ax.set_yticks(y)
    ax.set_yticklabels(labels, fontsize=9)
    ax.set_xlabel(x_label, fontsize=10)
    title = f"{title_suffix} — {board_name}" if board_name else title_suffix
    ax.set_title(title, fontsize=13, fontweight="bold", color="#1F3864", pad=14)
    ax.legend(fontsize=10, loc="lower right", framealpha=0.9)
    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)
    ax.spines["left"].set_visible(False)
    ax.xaxis.grid(True, alpha=0.25, linestyle="--")
    ax.set_axisbelow(True)
    fig.tight_layout(pad=1.5)
    return _fig_to_image(fig)


def chart_person_performance(sprint_df, board_name):
    """Horizontal bar — Tickets Assigned vs Completed, sorted A→Z by name."""
    return _person_hbar(sprint_df, board_name,
                        "Assigned", "Completed", "Assigned", "Completed",
                        "#4472C4", "#E8551A", "# Tickets",
                        "Individual Performance Summary — Tickets")


def chart_person_sp_performance(sprint_df, board_name):
    """Horizontal bar — SP Assigned vs SP Completed, sorted A→Z by name."""
    return _person_hbar(sprint_df, board_name,
                        "SPAssigned", "SPCompleted", "SP Assigned", "SP Completed",
                        "#A6A6A6", "#FFC000", "Story Points",
                        "Individual Performance Summary — Story Points")


def person_performance_section(elements, sprint_df, board_name, month_label):
    """
    Per-assignee summary table (totals across all recent sprints) plus a
    horizontal bar chart — one page for the table, one for the chart.
    """
    board_df = sprint_df[sprint_df["BoardName"] == board_name].copy() if board_name else sprint_df.copy()
    agg = (board_df.groupby("Assignee")
           .agg(Assigned=("Assigned", "sum"), Completed=("Completed", "sum"),
                SPAssigned=("SPAssigned", "sum"), SPCompleted=("SPCompleted", "sum"),
                Bugs=("Bugs", "sum"), Blocked=("Blocked", "sum"))
           .reset_index()
           .sort_values("Assigned", ascending=False))

    if agg.empty:
        return

    title = f"Team Performance Summary — {board_name}" if board_name else "Team Performance Summary"
    elements.append(Paragraph(title, ST["section"]))
    elements.append(HRFlowable(width="100%", thickness=2, color=ORANGE, spaceAfter=8))

    sub = (f"Aggregated across all sprints in the last {RECENT_DAYS} days  "
           f"({month_label})")
    elements.append(Paragraph(sub, ST["body"]))
    elements.append(Spacer(1, 6))

    hdr = ["Assignee", "Assigned", "Completed", "Compl %",
           "Bugs", "Blocked", "SP Assigned", "SP Done", "SP %", "RAG"]
    rows = [hdr]
    for _, row in agg.iterrows():
        pct    = (row["Completed"] / row["Assigned"]    * 100) if row["Assigned"]    else 0
        sp_pct = (row["SPCompleted"] / row["SPAssigned"] * 100) if row["SPAssigned"]  else 0
        rag, rag_st = _rag(pct)
        rows.append([
            Paragraph(str(row["Assignee"]),              ST["cell_l"]),
            Paragraph(str(int(row["Assigned"])),          ST["cell"]),
            Paragraph(str(int(row["Completed"])),         ST["cell"]),
            Paragraph(f"{pct:.0f}%",                     ST["cell"]),
            Paragraph(str(int(row.get("Bugs",    0))),   ST["cell"]),
            Paragraph(str(int(row.get("Blocked", 0))),   ST["cell"]),
            Paragraph(f"{row['SPAssigned']:.0f}",        ST["cell"]),
            Paragraph(f"{row['SPCompleted']:.0f}",       ST["cell"]),
            Paragraph(f"{sp_pct:.0f}%",                  ST["cell"]),
            Paragraph(rag, rag_st),
        ])

    # Totals row
    ta  = int(agg["Assigned"].sum());     tc  = int(agg["Completed"].sum())
    tsa = float(agg["SPAssigned"].sum()); tsc = float(agg["SPCompleted"].sum())
    tbg = int(agg["Bugs"].sum());         tbl = int(agg["Blocked"].sum())
    tp  = (tc / ta   * 100) if ta  else 0
    tsp = (tsc / tsa * 100) if tsa else 0
    rag_t, rag_ts = _rag(tp)
    rows.append([
        Paragraph("<b>TOTAL</b>",          ST["cell_l"]),
        Paragraph(f"<b>{ta}</b>",          ST["cell"]),
        Paragraph(f"<b>{tc}</b>",          ST["cell"]),
        Paragraph(f"<b>{tp:.0f}%</b>",    ST["cell"]),
        Paragraph(f"<b>{tbg}</b>",         ST["cell"]),
        Paragraph(f"<b>{tbl}</b>",         ST["cell"]),
        Paragraph(f"<b>{tsa:.0f}</b>",    ST["cell"]),
        Paragraph(f"<b>{tsc:.0f}</b>",    ST["cell"]),
        Paragraph(f"<b>{tsp:.0f}%</b>",   ST["cell"]),
        Paragraph(rag_t, rag_ts),
    ])

    col_w = [5.0*cm, 2.0*cm, 2.2*cm, 1.8*cm, 1.6*cm, 1.8*cm, 2.2*cm, 2.0*cm, 1.7*cm, 2.4*cm]
    tbl = Table(rows, colWidths=col_w, repeatRows=1)
    tbl.setStyle(TableStyle([
        ("BACKGROUND",    (0, 0),  (-1, 0),  DARK_NAVY),
        ("TEXTCOLOR",     (0, 0),  (-1, 0),  WHITE),
        ("FONTNAME",      (0, 0),  (-1, 0),  "Helvetica-Bold"),
        ("FONTSIZE",      (0, 0),  (-1, -1), 8),
        ("ALIGN",         (0, 0),  (-1, 0),  "CENTER"),
        ("BACKGROUND",    (0, -1), (-1, -1), HexColor("#E2EFDA")),
        ("ROWBACKGROUNDS",(0, 1),  (-1, -2), [WHITE, LIGHT_BLUE]),
        ("GRID",          (0, 0),  (-1, -1), 0.3, HexColor("#CCCCCC")),
        ("VALIGN",        (0, 0),  (-1, -1), "MIDDLE"),
        ("TOPPADDING",    (0, 0),  (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0),  (-1, -1), 4),
    ]))
    elements.append(tbl)
    elements.append(PageBreak())

    # Horizontal bar charts — tickets then story points
    for fn in (chart_person_performance, chart_person_sp_performance):
        img = fn(sprint_df, board_name)
        if img:
            elements.append(img)
            elements.append(PageBreak())


# ── Page template (background colour on cover) ─────────────────────────────────

class _OrangeCoverTemplate:
    def __init__(self, is_cover):
        self.is_cover = is_cover

    def __call__(self, canvas, doc):
        canvas.saveState()
        if doc.page == 1:
            canvas.setFillColor(DARK_NAVY)
            canvas.rect(0, 0, PAGE_W, PAGE_H, fill=1, stroke=0)
            # Orange accent strip
            canvas.setFillColor(ORANGE)
            canvas.rect(0, PAGE_H - 1.2*cm, PAGE_W, 1.2*cm, fill=1, stroke=0)
            canvas.rect(0, 0, PAGE_W, 0.8*cm, fill=1, stroke=0)
        else:
            # Header strip
            canvas.setFillColor(ORANGE)
            canvas.rect(0, PAGE_H - 1*cm, PAGE_W, 1*cm, fill=1, stroke=0)
            canvas.setFillColor(WHITE)
            canvas.setFont("Helvetica", 8)
            canvas.drawString(1*cm, PAGE_H - 0.7*cm, "Adroitent  |  Agility. Delivered.")
            canvas.drawRightString(PAGE_W - 1*cm, PAGE_H - 0.7*cm, f"Page {doc.page}")
            # Footer
            canvas.setFillColor(DARK_NAVY)
            canvas.rect(0, 0, PAGE_W, 0.6*cm, fill=1, stroke=0)
            canvas.setFillColor(WHITE)
            canvas.setFont("Helvetica-Oblique", 7)
            canvas.drawCentredString(PAGE_W/2, 0.2*cm, "'make the difference'")
        canvas.restoreState()


# ── Main report generation ─────────────────────────────────────────────────────

def _safe_filename(name: str) -> str:
    """Convert a board name to a safe filename component."""
    import re
    safe = re.sub(r"[^\w\s-]", "", name).strip()
    safe = re.sub(r"[\s]+", "_", safe)
    return safe


def _build_board_pdf(fname, client_name, board_name, sprint_df, hl_df,
                     month_start, month_end, month_label, per_board: bool):
    """Render a PDF for a single board (or all boards if per_board=False)."""
    cover_title = f"{client_name} — {board_name}" if per_board else client_name
    boards = [board_name] if per_board else sprint_df["BoardName"].unique().tolist()

    doc = SimpleDocTemplate(
        str(fname),
        pagesize=landscape(A4),
        leftMargin=1.5*cm, rightMargin=1.5*cm,
        topMargin=1.8*cm, bottomMargin=1.4*cm,
        title=f"{cover_title} Sprint Report — {month_label}",
    )
    tmpl = _OrangeCoverTemplate(is_cover=True)
    elements = []

    cover_page(elements, cover_title, month_label)

    if not per_board:
        highlights_section(elements, hl_df, month_label)

    for board in boards:
        board_df = sprint_df[sprint_df["BoardName"] == board]
        if board_df["Assigned"].sum() == 0:
            continue
        sprint_table_section(elements, sprint_df, board, month_start, month_end)
        comparison_section(elements, sprint_df, board)
        current_month_section(elements, sprint_df, board, month_start, month_end, month_label)
        individual_performance_section(elements, sprint_df, board)
        person_performance_section(elements, sprint_df, board, month_label)

    doc.build(elements, onFirstPage=tmpl, onLaterPages=tmpl)


def generate_report(conn, client_key, client_name, client_id, report_month: date,
                    out_dir: Path, per_board: bool = False):
    month_start = report_month.replace(day=1)
    if report_month.month == 12:
        month_end = date(report_month.year + 1, 1, 1)
    else:
        month_end = date(report_month.year, report_month.month + 1, 1)

    month_label = report_month.strftime("%B %Y")
    print(f"  📄 {client_name} — {month_label}")

    sql = SPRINT_METRICS_SQL.get(client_key)
    if not sql:
        print(f"    ⚠️  No SQL defined for '{client_key}' — skipping.")
        return

    try:
        sprint_df = qdf(conn, sql, (client_id,))
    except Exception as e:
        print(f"    ❌ Sprint metrics query failed: {e}")
        return

    if sprint_df.empty:
        print(f"    ⚠️  No sprint data found — skipping.")
        return

    sprint_df["SprintStartDate"] = pd.to_datetime(sprint_df["SprintStartDate"])
    sprint_df["SprintEndDate"]   = pd.to_datetime(sprint_df["SprintEndDate"])
    sprint_df["BoardName"]       = sprint_df["BoardName"].fillna("(No Board)")

    cutoff = pd.Timestamp(date.today()) - pd.Timedelta(days=RECENT_DAYS)
    CLOSED_STATES = {"closed", "done", "complete"}
    is_closed  = sprint_df["SprintState"].str.lower().isin(CLOSED_STATES)
    is_recent  = sprint_df["SprintStartDate"] >= cutoff
    sprint_df  = sprint_df[is_closed & is_recent].copy()   # active sprints excluded

    if sprint_df.empty:
        print(f"    ⚠️  No closed sprint data in the last {RECENT_DAYS} days — skipping.")
        return

    active_boards = (sprint_df.groupby("BoardName")["SprintStartDate"]
                     .max()
                     .sort_values(ascending=False))
    boards = active_boards.index.tolist()[:8]
    print(f"    📋 Boards with recent activity: {boards}")

    try:
        hl_df = qdf(conn, HIGHLIGHTS_SQL[client_key],
                    (client_id, month_start.isoformat(), month_end.isoformat()))
    except Exception:
        hl_df = pd.DataFrame()

    out_dir.mkdir(parents=True, exist_ok=True)
    month_tag = report_month.strftime("%Y_%m")
    client_slug = client_name.replace(" ", "_")

    if per_board:
        generated = []
        for board in boards:
            board_df = sprint_df[sprint_df["BoardName"] == board]
            if board_df["Assigned"].sum() == 0:
                continue
            safe_board = _safe_filename(board)
            fname = out_dir / f"{client_slug}_{safe_board}_Sprint_Report_{month_tag}.pdf"
            _build_board_pdf(fname, client_name, board, sprint_df, hl_df,
                             month_start, month_end, month_label, per_board=True)
            print(f"    ✅ Written: {fname}")
            generated.append(fname)
        return generated
    else:
        fname = out_dir / f"{client_slug}_Sprint_Report_{month_tag}.pdf"
        _build_board_pdf(fname, client_name, None, sprint_df, hl_df,
                         month_start, month_end, month_label, per_board=False)
        print(f"    ✅ Written: {fname}")
        return fname


# ── Entry point ────────────────────────────────────────────────────────────────

CLIENTS = {
    "wk":  ("WK",  "Wolters Kluwer",   2),
    "tp":  ("TP",  "TradePending",      5),
    "ldi": ("LDI", "Learners Digest",   3),
}

def _auto_report_month(conn) -> date:
    """
    Return the most recent month for which at least one sprint has ended.
    If the current calendar month has no completed sprint end dates yet,
    fall back to the previous month.
    """
    today = date.today()
    month_start = today.replace(day=1)

    cur = conn.cursor()
    sprint_tables = [
        "WKTicketSprints",
        "TPTicketSprints",
        "LDITicketSprints",
    ]
    found = False
    for tbl in sprint_tables:
        try:
            cur.execute(
                f"SELECT COUNT(*) FROM {tbl} "
                f"WHERE SprintEndDate >= %s AND SprintEndDate < %s "
                f"AND SprintState IN ('closed','done','complete','CLOSED','DONE')",
                (month_start.isoformat(), today.isoformat()),
            )
            if (cur.fetchone() or [0])[0] > 0:
                found = True
                break
        except Exception:
            pass
    cur.close()

    if found:
        return month_start

    # No sprints ended in the current month — use the previous month
    if today.month == 1:
        prev = date(today.year - 1, 12, 1)
    else:
        prev = date(today.year, today.month - 1, 1)
    print(f"ℹ️  No sprint end dates in {today.strftime('%B %Y')} yet — reporting on {prev.strftime('%B %Y')}.")
    return prev


def main():
    parser = argparse.ArgumentParser(description="Generate Adroitent sprint delivery PDFs")
    parser.add_argument("--month",  default=None, help="YYYY-MM (default: auto-detected from data)")
    parser.add_argument("--client", default=None, help="wk / tp / ldi (default: all)")
    args = parser.parse_args()

    cfg = configparser.ConfigParser()
    cfg.read(CONFIG_PATH)
    conn = mysql.connector.connect(
        host     = cfg.get("db", "db_server"),
        database = cfg.get("db", "db_database"),
        user     = cfg.get("db", "db_username"),
        password = cfg.get("db", "db_password"),
        port     = cfg.getint("db", "db_port", fallback=3306),
    )

    if args.month:
        report_month = datetime.strptime(args.month, "%Y-%m").date()
    else:
        report_month = _auto_report_month(conn)

    targets = [args.client.lower()] if args.client else list(CLIENTS.keys())

    # WK gets one PDF per board; other clients get a single combined PDF
    PER_BOARD_CLIENTS = {"wk"}

    for key in targets:
        if key not in CLIENTS:
            print(f"⚠️  Unknown client '{key}' — skipping.")
            continue
        short, full_name, client_id = CLIENTS[key]
        out_dir = REPORTS_DIR / full_name.replace(" ", "_")
        generate_report(conn, key, full_name, client_id, report_month, out_dir,
                        per_board=(key in PER_BOARD_CLIENTS))

    conn.close()
    print("\n✅ All reports generated.")


if __name__ == "__main__":
    main()
