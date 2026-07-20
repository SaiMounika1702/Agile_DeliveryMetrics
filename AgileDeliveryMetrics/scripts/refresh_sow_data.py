"""
refresh_sow_data.py
-------------------
Rebuilds the SOW normalized tables in ACARsh_db from SOW_Info_2026.csv.

Tables managed:
  ACARsh_db.SOWMaster          — one row per SOW document
  ACARsh_db.SOWPosition        — one row per position slot within a SOW
  ACARsh_db.SOWPositionResource — one row per resource assignment (incl. replacements)
  ACARsh_db.SOWDetail          — VIEW (backward-compatible with kpi_engine.py)

Usage:
  python scripts/refresh_sow_data.py
  python scripts/refresh_sow_data.py --csv path/to/other.csv
"""

from __future__ import annotations

import argparse
import configparser
import csv
from datetime import date
from pathlib import Path

import mysql.connector

# ---------------------------------------------------------------------------
PROJECT_ROOT = Path(__file__).parent.parent
CONFIG_PATH  = PROJECT_ROOT / "config" / "config.ini"
DEFAULT_CSV  = PROJECT_ROOT / "source_files" / "SOW_Info_2026.csv"

# ---------------------------------------------------------------------------
# CSV column indices (0-based)
# Client,SOW ID,SOWFileName,SOWName,SOWPositionID,Role,Resource,ResourceId,
# EmployeeCode,StartDate,EndDate,BillingStartDate,BillingEndDate,<EndReason>,
# SOWRate,RateType,Currency,Location
# ---------------------------------------------------------------------------
C_CLIENT     = 0
C_SOW_ID     = 1
C_FILENAME   = 2
C_SOW_NAME   = 3
C_POS_NUM    = 4
C_ROLE       = 5
C_RESOURCE   = 6
C_RES_ID     = 7
C_EMP_CODE   = 8
C_START      = 9
C_END        = 10
C_BILL_START = 11
C_BILL_END   = 12
C_END_REASON = 13
C_RATE       = 14
C_RATE_TYPE  = 15
C_CURRENCY   = 16
C_LOCATION   = 17


def _db_conn():
    cfg = configparser.ConfigParser()
    cfg.read(CONFIG_PATH)
    s = cfg["db"]
    return mysql.connector.connect(
        host     = s["db_server"],
        port     = int(s.get("db_port", 3306)),
        user     = s["db_username"],
        password = s["db_password"],
        database = "ACARsh_db",
        autocommit = False,
    )


def _d(val: str) -> "date | None":
    v = val.strip()
    return date.fromisoformat(v) if v else None


def _f(val: str) -> "float | None":
    v = val.strip()
    return float(v) if v else None


def _i(val: str) -> "int | None":
    v = val.strip()
    return int(v) if v else None


def _s(val: str) -> "str | None":
    v = val.strip()
    return v if v else None


def parse_csv(csv_path: Path) -> tuple[dict, dict, list]:
    """
    Returns:
      masters   — {sow_id: {client, filename, name}}
      positions — {(sow_id, pos_num): role}
      resources — list of dicts with all assignment fields
    """
    masters:   dict[int, dict]          = {}
    positions: dict[tuple, str]         = {}
    resources: list[dict]               = []

    with open(csv_path, encoding="utf-8-sig") as fh:
        reader = csv.reader(fh)
        for i, row in enumerate(reader):
            # Skip header row and blank / separator rows
            if i == 0:
                continue
            if not row or not row[C_SOW_ID].strip().isdigit():
                continue
            if len(row) < C_LOCATION + 1:
                continue

            sow_id  = int(row[C_SOW_ID].strip())
            pos_num = int(row[C_POS_NUM].strip())
            client  = row[C_CLIENT].strip()

            # First occurrence wins for master & position records
            if sow_id not in masters:
                masters[sow_id] = {
                    "client":   client,
                    "filename": _s(row[C_FILENAME]) or "",
                    "name":     _s(row[C_SOW_NAME]) or "",
                }

            pos_key = (sow_id, pos_num)
            if pos_key not in positions:
                positions[pos_key] = _s(row[C_ROLE]) or ""

            resources.append({
                "sow_id":     sow_id,
                "pos_num":    pos_num,
                "resource":   _s(row[C_RESOURCE]),
                "resource_id": _i(row[C_RES_ID]),
                "emp_code":   _s(row[C_EMP_CODE]),
                "start":      _d(row[C_START]),
                "end":        _d(row[C_END]),
                "bill_start": _d(row[C_BILL_START]),
                "bill_end":   _d(row[C_BILL_END]),
                "end_reason": _s(row[C_END_REASON]),
                "rate":       _f(row[C_RATE]),
                "rate_type":  _s(row[C_RATE_TYPE]),
                "currency":   _s(row[C_CURRENCY]),
                "location":   _s(row[C_LOCATION]),
            })

    return masters, positions, resources


DDL_SCHEMA = """\
DROP TABLE IF EXISTS SOWPositionResource;
DROP TABLE IF EXISTS SOWPosition;
DROP TABLE IF EXISTS SOWMaster;
DROP TABLE IF EXISTS SOWDetail;
DROP VIEW  IF EXISTS SOWDetail;

CREATE TABLE SOWMaster (
    SOWId       INT          NOT NULL PRIMARY KEY,
    Client      VARCHAR(30)  NOT NULL,
    SOWFileName VARCHAR(250),
    SOWName     VARCHAR(300)
);

CREATE TABLE SOWPosition (
    SOWPositionId  INT          NOT NULL PRIMARY KEY AUTO_INCREMENT,
    SOWId          INT          NOT NULL,
    PositionNumber INT          NOT NULL,
    Role           VARCHAR(200),
    UNIQUE KEY uq_sow_position (SOWId, PositionNumber),
    FOREIGN KEY (SOWId) REFERENCES SOWMaster(SOWId)
);

CREATE TABLE SOWPositionResource (
    SOWPositionResourceId INT           NOT NULL PRIMARY KEY AUTO_INCREMENT,
    SOWPositionId         INT           NOT NULL,
    Resource              VARCHAR(200),
    ResourceId            INT,
    EmployeeCode          VARCHAR(50),
    StartDate             DATE,
    EndDate               DATE,
    BillingStartDate      DATE,
    BillingEndDate        DATE,
    EndReason             VARCHAR(100),
    SOWRate               DECIMAL(10,2),
    RateType              VARCHAR(20),
    Currency              VARCHAR(5),
    Location              VARCHAR(50),
    FOREIGN KEY (SOWPositionId) REFERENCES SOWPosition(SOWPositionId)
);

CREATE VIEW SOWDetail AS
SELECT
    sm.Client,
    sp.Role,
    spr.Resource,
    spr.ResourceId,
    spr.EmployeeCode,
    spr.StartDate,
    spr.EndDate,
    spr.BillingStartDate,
    spr.BillingEndDate,
    spr.EndReason,
    spr.SOWRate,
    spr.RateType,
    spr.Currency,
    spr.Location,
    sm.SOWId,
    sm.SOWFileName,
    sm.SOWName,
    sp.PositionNumber    AS SOWPositionNumber,
    sp.SOWPositionId,
    spr.SOWPositionResourceId
FROM  SOWMaster          sm
JOIN  SOWPosition        sp  ON sp.SOWId          = sm.SOWId
JOIN  SOWPositionResource spr ON spr.SOWPositionId = sp.SOWPositionId;
"""


def rebuild_schema(cur):
    cur.execute("SET FOREIGN_KEY_CHECKS=0")
    for stmt in DDL_SCHEMA.strip().split(";"):
        stmt = stmt.strip()
        if stmt:
            cur.execute(stmt)
    cur.execute("SET FOREIGN_KEY_CHECKS=1")


def load_data(cur, masters: dict, positions: dict, resources: list):
    # 1. SOWMaster
    for sow_id, m in sorted(masters.items()):
        cur.execute(
            "INSERT INTO SOWMaster (SOWId, Client, SOWFileName, SOWName) VALUES (%s,%s,%s,%s)",
            (sow_id, m["client"], m["filename"], m["name"]),
        )

    # 2. SOWPosition — capture auto-increment IDs
    pos_id_map: dict[tuple, int] = {}
    for (sow_id, pos_num), role in sorted(positions.items()):
        cur.execute(
            "INSERT INTO SOWPosition (SOWId, PositionNumber, Role) VALUES (%s,%s,%s)",
            (sow_id, pos_num, role),
        )
        pos_id_map[(sow_id, pos_num)] = cur.lastrowid

    # 3. SOWPositionResource
    for r in resources:
        pos_id = pos_id_map[(r["sow_id"], r["pos_num"])]
        cur.execute(
            """INSERT INTO SOWPositionResource
               (SOWPositionId, Resource, ResourceId, EmployeeCode,
                StartDate, EndDate, BillingStartDate, BillingEndDate,
                EndReason, SOWRate, RateType, Currency, Location)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (
                pos_id,
                r["resource"], r["resource_id"], r["emp_code"],
                r["start"], r["end"], r["bill_start"], r["bill_end"],
                r["end_reason"], r["rate"], r["rate_type"],
                r["currency"], r["location"],
            ),
        )


def print_summary(cur):
    cur.execute("SELECT COUNT(*) FROM SOWMaster")
    n_sow = cur.fetchone()[0]
    cur.execute("SELECT COUNT(*) FROM SOWPosition")
    n_pos = cur.fetchone()[0]
    cur.execute("SELECT COUNT(*) FROM SOWPositionResource")
    n_res = cur.fetchone()[0]

    print(f"\n  SOWMaster          : {n_sow} SOWs")
    print(f"  SOWPosition        : {n_pos} positions")
    print(f"  SOWPositionResource: {n_res} resource assignments")

    print("\n  SOWDetail view (rows by client):")
    cur.execute(
        "SELECT Client, COUNT(*) FROM SOWDetail GROUP BY Client ORDER BY Client"
    )
    for row in cur.fetchall():
        print(f"    {row[0]:15s}  {row[1]} rows")


def main(csv_path: Path):
    print(f"Reading  : {csv_path}")
    masters, positions, resources = parse_csv(csv_path)
    print(f"Parsed   : {len(masters)} SOWs, {len(positions)} positions, {len(resources)} assignments")

    print("Connecting to ACARsh_db …")
    conn = _db_conn()
    cur  = conn.cursor()

    try:
        print("Rebuilding schema …")
        rebuild_schema(cur)

        print("Loading data …")
        load_data(cur, masters, positions, resources)

        conn.commit()
        print("Committed.")
        print_summary(cur)

    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
        conn.close()

    print("\nDone — SOW tables refreshed successfully.")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Refresh SOW tables from CSV")
    ap.add_argument("--csv", type=Path, default=DEFAULT_CSV, help="Path to SOW CSV file")
    args = ap.parse_args()
    main(args.csv)
