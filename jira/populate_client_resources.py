"""
populate_client_resources.py
----------------------------
Creates ClientResources and ResourceTimesheets tables and populates them
from the ClientResourceList PDF data (resource allocations + monthly timesheets).

Tables:
  ClientResources     — one row per resource-project-invoice combination
  ResourceTimesheets  — monthly WorkDuration per resource-project

Usage:
  python jira/populate_client_resources.py
  python jira/populate_client_resources.py --reload   # drop and recreate
"""

import configparser
import sys
from datetime import datetime
from pathlib import Path

import mysql.connector

CONFIG_PATH = Path(__file__).parent.parent / "config" / "config.ini"

# ---------------------------------------------------------------------------
# DDL
# ---------------------------------------------------------------------------

DDL_RESOURCES = """
CREATE TABLE IF NOT EXISTS ClientResources (
    Id              INT AUTO_INCREMENT PRIMARY KEY,
    CustomerName    VARCHAR(10)     NOT NULL,          -- WK | TP | LDI
    ProjectName     VARCHAR(300)    NOT NULL,
    EmployeeName    VARCHAR(200)    NOT NULL,
    InvoiceId       VARCHAR(100)    DEFAULT NULL,
    RateType        VARCHAR(20)     NOT NULL DEFAULT 'Hourly',  -- Hourly | Monthly
    Rate            DECIMAL(10,2)   NOT NULL DEFAULT 0,
    ResourceId      INT             NOT NULL,
    ProjectId       INT             NOT NULL,
    StartDate       DATE            NOT NULL,
    EndDate         DATE            DEFAULT NULL,
    UNIQUE KEY uq_cr (ResourceId, ProjectId, InvoiceId)
)
"""

DDL_TIMESHEETS = """
CREATE TABLE IF NOT EXISTS ResourceTimesheets (
    Id              INT AUTO_INCREMENT PRIMARY KEY,
    ResourceId      INT             NOT NULL,
    ProjectId       INT             NOT NULL,
    TimesheetYear   SMALLINT        NOT NULL,
    TimesheetMonth  TINYINT         NOT NULL,
    WorkDuration    SMALLINT        NOT NULL DEFAULT 0,  -- hours
    UNIQUE KEY uq_ts (ResourceId, ProjectId, TimesheetYear, TimesheetMonth)
)
"""

# ---------------------------------------------------------------------------
# Resource master data  (CustomerName, ProjectName, EmployeeName, InvoiceId,
#                        RateType, Rate, ResourceId, ProjectId, Start, End)
# ---------------------------------------------------------------------------

_H  = "Hourly"
_M  = "Monthly"

RESOURCES = [
    # ── LDI ──────────────────────────────────────────────────────────────────
    ("LDI", "ADF",                                             "Avinash Kumar Poddar",          "General",  _H, 30.00,  85, 206, "2025-10-01", "2026-01-09"),
    ("LDI", "ADF and LDI-CNS projects",                        "Anil Kumar Sandeboena",          "General",  _H, 31.00,  36, 187, "2025-10-01", None),
    ("LDI", "ADF Projects",                                    "Shaik Jalaluddin",               "General",  _H, 26.60,  22, 175, "2025-10-01", None),
    ("LDI", "ADF Projects",                                    "Tarun Golukonda",                "General",  _H, 28.50,  67, 175, "2025-10-01", None),
    ("LDI", "ADF Web Site, ADF, CPNP Mobile Applications",     "Faeez Saad Tatli",               "General",  _H, 31.00,  35, 180, "2025-10-01", "2026-03-13"),
    ("LDI", "ADF Web Site, ADF, CPNP Mobile Applications",     "Sandeep Dakoju",                 "General",  _H, 29.45,  27, 180, "2025-10-01", "2026-04-17"),
    ("LDI", "ADF Web Site, ADF, CPNP Mobile Applications,Meridian", "Rajkumar Duvva",           "General",  _H, 31.00,  19, 172, "2025-10-01", None),
    ("LDI", "ADF, CNS Projects, Meridian",                     "Nagulameera Shaik",              "General",  _H, 28.50,  68, 201, "2025-10-01", None),
    ("LDI", "ADF, CPNP Mobile Applications",                   "Nagamalleswar Maddali",          "General",  _H, 29.45,  66, 177, "2025-10-01", None),
    ("LDI", "ADF, CPNP Mobile Applications",                   "Sandeep Kumar Kallem",           "General",  _H, 29.45,  24, 177, "2025-10-01", None),
    ("LDI", "Cloud Maintainance in ADF and LDI-CNS",           "Ratnakar Vuyyuru",               "General",  _H, 28.50,  52, 165, "2025-10-01", None),
    ("LDI", "Cloud Maintainance in ADF and LDI-CNS",           "Venkatesh Nagabhairava",         "General",  _H, 29.45,   7, 165, "2025-10-01", None),
    ("LDI", "Google Analytics in ADF and LDI projects",        "Raju Kumar",                     "General",  _H, 29.45, 109, 216, "2025-10-01", None),
    ("LDI", "LDI",                                             "Nithin Thundiyil Narayanan",     "General",  _H, 29.45,  65, 215, "2025-10-01", None),
    ("LDI", "Meridian",                                        "Sagar Charde",                   "General",  _H, 29.45,  71, 202, "2025-10-01", "2026-04-17"),
    ("LDI", "Meridian",                                        "Swathi Thammishetti",            "General",  _H, 29.00,  72, 202, "2025-10-01", "2026-01-09"),
    ("LDI", "Orders Checkout, Evaluation, CNS API, Meridian",  "Kambhammettu Durga Vara Prasad", "General",  _H, 31.00,  25, 178, "2025-10-01", None),

    # ── TradePending ─────────────────────────────────────────────────────────
    ("TP",  "Infra",                          "Suvarna Gajjala",           "QA",  _M, 4000,  93, 208, "2025-10-01", None),
    ("TP",  "Infra",                          "Thulasiram Gummalla",       "QA",  _M, 3500,  88, 208, "2025-10-01", "2026-03-31"),
    ("TP",  "Mobi-disk",                      "Durga Rao Raghavapurapu",   "Dev", _M, 4500, 110, 194, "2025-10-01", "2026-03-31"),
    ("TP",  "Mobi-disk",                      "Jaymin Patel",              "Dev", _M, 5000,  47, 194, "2025-10-01", "2026-03-31"),
    ("TP",  "Mobi-disk",                      "Mukthahar Shaik",           "Dev", _M, 5000,  45, 194, "2025-10-01", None),
    ("TP",  "Mobile",                         "Johnphilip V",              "QA",  _M, 4500,  87, 207, "2025-10-01", None),
    ("TP",  "OEM",                            "Barkha James",              "QA",  _M, 3500,   9, 167, "2025-10-01", None),
    ("TP",  "QA Automation",                  "Gautham Manda",             "QA",  _M, 3500,  83, 205, "2025-10-01", None),
    ("TP",  "So Sweet (SOS)",                 "Laxmikanth Gurram",         "Dev", _M, 4500,  13, 168, "2025-10-01", "2026-03-31"),
    ("TP",  "SOS",                            "Atchyut Nagabhairava",      "Dev", _M, 4500, 111, 211, "2025-10-01", "2026-03-31"),
    ("TP",  "SOS",                            "Lubna Shaik",               "QA",  _M, 3500,  94, 211, "2025-10-01", None),
    ("TP",  "Tech Power Syndicate (TPS)",     "Harshita",                  "QA",  _M, 3500,  92, 163, "2025-10-01", None),
    ("TP",  "Tech Power Syndicate (TPS)",     "Jahnavi Guntupalli",        "Dev", _M, 4500, 105, 163, "2025-11-27", None),
    ("TP",  "Tech Power Syndicate (TPS)",     "Pavitra Chitikela",         "QA",  _M, 3500, 113, 163, "2025-10-01", "2026-03-31"),
    ("TP",  "Tech Power Syndicate (TPS)",     "Poorwa Gupta",              "Dev", _M, 5000,   5, 163, "2025-10-01", None),
    ("TP",  "Tech Power Syndicate (TPS)",     "Shaik Hussain Pasha",       None,  _M,   20,   4, 163, "2025-10-01", "2026-04-30"),
    ("TP",  "Tech Power Syndicate (TPS)",     "Srinivas Garimella",        "Dev", _M, 5500,  23, 163, "2025-10-01", None),
    ("TP",  "Tech Power Syndicate (TPS)",     "Suresh Rachabandi",         "Dev", _M, 4500,  17, 163, "2025-10-01", "2026-05-19"),
    ("TP",  "Trade Pending-Internal project", "Rajiv Ejjirothu",           "QA",  _M, 3500,  86, 200, "2025-10-01", "2026-03-31"),
    ("TP",  "Trade Pending-Internal project", "Tharun Aadi R",             "Dev", _M, 4500,  58, 200, "2025-10-01", None),
    ("TP",  "Turbopanthers",                  "Deepika Gorli",             "QA",  _M, 3500,  91, 169, "2025-10-01", "2026-03-31"),
    ("TP",  "Turbopanthers",                  "Karthik Sairam Vasali",     "Dev", _M, 4500,  12, 169, "2025-10-01", "2026-03-31"),
    ("TP",  "Turbopanthers",                  "Ratnam Simha",              "QA",  _M, 4500, 146, 169, "2026-01-01", None),

    # ── WK ───────────────────────────────────────────────────────────────────
    # Sandeep Dakoju moved from LDI (ended 2026-04-17) to WK Ovid Platform
    ("WK",  "Ovid Platform",  "Sandeep Dakoju",            "132766",  _H, 29.45,  27, 161, "2026-04-20", None),
    ("WK",  "CCMS",           "Teja Mucharla",             "113067",  _H, 26.00,  33, 186, "2025-10-01", None),
    ("WK",  "CEC-LNC",       "Sravan Kumar Mitta",        "113067",  _H, 23.00,  20, 173, "2025-10-01", None),
    ("WK",  "DXG-AI/ML",     "Murali Krishna Mogallapu",  "136524",  _H, 32.00,  31, 184, "2025-10-01", None),
    ("WK",  "DXG-AI/ML",     "Murali Krishna Mogallapu",  "116460",  _H, 32.00,  31, 184, "2025-10-01", None),
    ("WK",  "DXG-AI/ML",     "Pradeep Kumar Nara",        "116460",  _H, 32.00,  39, 184, "2025-10-01", None),
    ("WK",  "DXG-AI/ML",     "Pradeep Kumar Nara",        "136524",  _H, 32.00,  39, 184, "2025-10-01", None),
    ("WK",  "HLRP",          "Saba Samdhani",             "129865",  _H, 21.00,   6, 164, "2025-10-01", None),
    ("WK",  "LNS",           "Mahesh Gouru",              "134549",  _H, 35.00,  21, 174, "2025-10-01", None),
    ("WK",  "Marketo",       "Srinivas Garimella",        "Marketo", _H, 31.00,  23, 176, "2025-10-01", None),
    ("WK",  "Orion",         "Ishtyaqe Ahmad",            "133271",  _H, 31.00,  43, 182, "2025-10-01", "2026-03-11"),
    ("WK",  "Orion",         "Lalit Ahuja",               "133271",  _H, 31.00,  29, 182, "2025-10-01", None),
    ("WK",  "Ovid Platform", "Madhu Retineni",            "132766",  _H, 31.00,   1, 161, "2025-10-01", None),
    ("WK",  "Ovid Platform", "Tanuja Goturi",             "132766",  _H, 31.00,  69, 161, "2025-10-01", None),
    ("WK",  "OVIDSP",        "Sriram Cherukuvada",        "119606",  _H, 32.00, 144, 171, "2025-09-01", None),
    ("WK",  "OVIDSP",        "Sriram Cherukuvada",        "136524",  _H, 16.00, 144, 171, "2026-02-06", None),
    ("WK",  "OVIDSP",        "Suresh Rachabandi",         "136524",  _H, 31.00,  17, 171, "2025-10-01", None),
    ("WK",  "OVIDSP",        "Suresh Rachabandi",         "119606",  _H, 31.00,  17, 171, "2025-09-02", None),
    ("WK",  "WK",            "Ashok Pasupuleti",          "136524",  _H, 31.00, 148, 170, "2026-01-29", "2026-02-28"),
    ("WK",  "WK",            "Birju Shah",                "136524",  _H, 31.00,  14, 170, "2025-10-01", "2026-02-28"),
    ("WK",  "WK",            "Praveen Kumar Duta",        None,      _H,300.00, 151, 170, "2026-02-17", "2026-02-28"),
]

# ---------------------------------------------------------------------------
# Timesheet data  (ResourceId, ProjectId, Year, Month, Hours)
# Sourced row-by-row from pages 5–8 of ClientResourceList.pdf
# ---------------------------------------------------------------------------

TIMESHEETS = [
    # ── LDI ──────────────────────────────────────────────────────────────────
    (85,  206, 2026, 1,  16),   # Avinash Kumar Poddar  (partial Jan – ended 9 Jan)
    (36,  187, 2026, 1, 136),   # Anil Kumar Sandeboena
    (36,  187, 2026, 2, 160),
    (36,  187, 2026, 3, 160),
    (36,  187, 2026, 5, 152),
    (22,  175, 2026, 1, 160),   # Shaik Jalaluddin
    (22,  175, 2026, 2, 160),
    (22,  175, 2026, 3, 152),
    (22,  175, 2026, 5, 160),
    (67,  175, 2026, 1, 136),   # Tarun Golukonda
    (67,  175, 2026, 2, 144),
    (67,  175, 2026, 3, 147),
    (67,  175, 2026, 5, 160),
    (35,  180, 2026, 1, 144),   # Faeez Saad Tatli  (ended 13 Mar)
    (35,  180, 2026, 2, 160),
    (35,  180, 2026, 3, 112),
    (27,  180, 2026, 1, 128),   # Sandeep Dakoju  (ended 17 Apr)
    (27,  180, 2026, 2, 160),
    (27,  180, 2026, 3, 152),
    (19,  172, 2026, 1, 104),   # Rajkumar Duvva
    (19,  172, 2026, 2, 160),
    (19,  172, 2026, 3, 160),
    (19,  172, 2026, 5, 168),
    (68,  201, 2026, 1, 136),   # Nagulameera Shaik
    (68,  201, 2026, 2, 160),
    (68,  201, 2026, 3, 160),
    (68,  201, 2026, 5, 160),
    (66,  177, 2026, 1, 136),   # Nagamalleswar Maddali
    (66,  177, 2026, 2, 152),
    (66,  177, 2026, 3, 152),
    (66,  177, 2026, 5, 160),
    (24,  177, 2026, 1, 136),   # Sandeep Kumar Kallem
    (24,  177, 2026, 2, 160),
    (24,  177, 2026, 3, 160),
    (24,  177, 2026, 5, 152),
    (52,  165, 2026, 1, 128),   # Ratnakar Vuyyuru
    (52,  165, 2026, 2, 160),
    (52,  165, 2026, 3, 160),
    (52,  165, 2026, 5, 168),
    (7,   165, 2026, 1, 128),   # Venkatesh Nagabhairava
    (7,   165, 2026, 2, 152),
    (7,   165, 2026, 3, 160),
    (7,   165, 2026, 5, 168),
    (109, 216, 2026, 1,  72),   # Raju Kumar  (part-time engagement)
    (109, 216, 2026, 2,  72),
    (109, 216, 2026, 3,  76),
    (109, 216, 2026, 5,  80),
    (65,  215, 2026, 1, 144),   # Nithin Thundiyil Narayanan
    (65,  215, 2026, 2, 160),
    (65,  215, 2026, 3, 160),
    (65,  215, 2026, 5, 168),
    (71,  202, 2026, 1, 136),   # Sagar Charde  (ended 17 Apr)
    (71,  202, 2026, 2, 144),
    (71,  202, 2026, 3, 160),
    (72,  202, 2026, 1,  24),   # Swathi Thammishetti  (partial Jan – ended 9 Jan)
    (25,  178, 2026, 1, 144),   # Kambhammettu Durga Vara Prasad
    (25,  178, 2026, 2, 160),
    (25,  178, 2026, 3, 160),
    (25,  178, 2026, 5, 168),

    # ── TradePending ─────────────────────────────────────────────────────────
    (93,  208, 2026, 1, 128),   # Suvarna Gajjala
    (93,  208, 2026, 2, 160),
    (93,  208, 2026, 3, 144),
    (93,  208, 2026, 5, 152),
    (88,  208, 2026, 1, 120),   # Thulasiram Gummalla  (ended 31 Mar)
    (88,  208, 2026, 2, 144),
    (88,  208, 2026, 3, 144),
    (110, 194, 2026, 1, 144),   # Durga Rao Raghavapurapu  (ended 31 Mar)
    (110, 194, 2026, 2, 152),
    (110, 194, 2026, 3, 160),
    (47,  194, 2026, 1, 128),   # Jaymin Patel  (ended 31 Mar)
    (47,  194, 2026, 2, 160),
    (47,  194, 2026, 3, 158),
    (45,  194, 2026, 1, 136),   # Mukthahar Shaik
    (45,  194, 2026, 2, 152),
    (45,  194, 2026, 3, 144),
    (45,  194, 2026, 5, 168),
    (87,  207, 2026, 1, 128),   # Johnphilip V
    (87,  207, 2026, 2, 136),
    (87,  207, 2026, 3, 152),
    (87,  207, 2026, 5, 160),
    (9,   167, 2026, 1, 128),   # Barkha James
    (9,   167, 2026, 2, 160),
    (9,   167, 2026, 3, 152),
    (9,   167, 2026, 5, 152),
    (83,  205, 2026, 1, 120),   # Gautham Manda
    (83,  205, 2026, 2, 152),
    (83,  205, 2026, 3, 160),
    (83,  205, 2026, 5, 168),
    (13,  168, 2026, 1, 144),   # Laxmikanth Gurram  (ended 31 Mar)
    (13,  168, 2026, 2, 160),
    (13,  168, 2026, 3, 160),
    (111, 211, 2026, 1, 136),   # Atchyut Nagabhairava  (ended 31 Mar)
    (111, 211, 2026, 2, 160),
    (111, 211, 2026, 3, 160),
    (94,  211, 2026, 1, 128),   # Lubna Shaik
    (94,  211, 2026, 2, 160),
    (94,  211, 2026, 3, 152),
    (94,  211, 2026, 5, 136),
    (92,  163, 2026, 1, 144),   # Harshita
    (92,  163, 2026, 2, 160),
    (92,  163, 2026, 3, 152),
    (92,  163, 2026, 5, 152),
    (105, 163, 2026, 1, 136),   # Jahnavi Guntupalli  (started Nov 2025)
    (105, 163, 2026, 2, 160),
    (105, 163, 2026, 3, 152),
    (105, 163, 2026, 5, 160),
    (113, 163, 2026, 1, 136),   # Pavitra Chitikela  (ended 31 Mar)
    (113, 163, 2026, 2, 160),
    (113, 163, 2026, 3, 144),
    (5,   163, 2026, 1, 144),   # Poorwa Gupta
    (5,   163, 2026, 2, 128),
    (5,   163, 2026, 3, 152),
    (5,   163, 2026, 5, 144),
    (4,   163, 2026, 1, 136),   # Shaik Hussain Pasha  (ended 30 Apr)
    (4,   163, 2026, 2, 152),
    (4,   163, 2026, 3, 144),
    (23,  163, 2026, 1, 144),   # Srinivas Garimella  (TP project)
    (23,  163, 2026, 2, 160),
    (23,  163, 2026, 3, 160),
    (23,  163, 2026, 5, 160),
    (17,  163, 2026, 1, 136),   # Suresh Rachabandi  (TP TPS, ended 19 May)
    (17,  163, 2026, 2, 160),
    (17,  163, 2026, 3, 160),
    (17,  163, 2026, 5, 136),
    (86,  200, 2026, 1, 128),   # Rajiv Ejjirothu  (ended 31 Mar)
    (86,  200, 2026, 2, 160),
    (86,  200, 2026, 3, 152),
    (58,  200, 2026, 1, 136),   # Tharun Aadi R
    (58,  200, 2026, 2, 156),
    (58,  200, 2026, 3, 152),
    (58,  200, 2026, 5, 160),
    (91,  169, 2026, 1, 136),   # Deepika Gorli  (ended 31 Mar)
    (91,  169, 2026, 2, 160),
    (91,  169, 2026, 3, 152),
    (12,  169, 2026, 1, 136),   # Karthik Sairam Vasali  (ended 31 Mar)
    (12,  169, 2026, 2, 160),
    (12,  169, 2026, 3, 152),
    (146, 169, 2026, 1, 136),   # Ratnam Simha  (started 1 Jan 2026)
    (146, 169, 2026, 2, 152),
    (146, 169, 2026, 3, 152),
    (146, 169, 2026, 5, 160),

    # ── WK ───────────────────────────────────────────────────────────────────
    (33,  186, 2026, 1, 136),   # Teja Mucharla
    (33,  186, 2026, 2, 144),
    (20,  173, 2026, 1, 136),   # Sravan Kumar Mitta
    (31,  184, 2026, 1, 136),   # Murali Krishna Mogallapu (InvID 136524)
    (31,  184, 2026, 2, 160),
    (31,  184, 2026, 3, 160),
    (31,  184, 2026, 5, 160),
    (31,  184, 2026, 1, 160),   # Murali (InvID 116460) — duplicate key handled by ON DUPLICATE
    (31,  184, 2026, 2, 160),
    (31,  184, 2026, 3, 136),
    (31,  184, 2026, 5, 144),
    (39,  184, 2026, 1, 144),   # Pradeep Kumar Nara (InvID 116460)
    (39,  184, 2026, 2, 160),
    (39,  184, 2026, 3, 158),
    (39,  184, 2026, 1, 144),   # Pradeep (InvID 136524)
    (39,  184, 2026, 2, 160),
    (39,  184, 2026, 3, 144),
    (39,  184, 2026, 5, 168),
    (6,   164, 2026, 1, 136),   # Saba Samdhani
    (6,   164, 2026, 2, 152),
    (6,   164, 2026, 3, 160),
    (6,   164, 2026, 5, 168),
    (21,  174, 2026, 1, 144),   # Mahesh Gouru
    (21,  174, 2026, 2, 152),
    (21,  174, 2026, 3, 160),
    (21,  174, 2026, 5, 168),
    (23,  176, 2026, 1, 144),   # Srinivas Garimella (WK Marketo)
    (23,  176, 2026, 2, 160),
    (23,  176, 2026, 3, 156),
    (23,  176, 2026, 5, 168),
    (43,  182, 2026, 1, 136),   # Ishtyaqe Ahmad  (ended 11 Mar)
    (43,  182, 2026, 2, 152),
    (43,  182, 2026, 3, 152),
    (43,  182, 2026, 5, 160),   # billed through Mar but left 11 Mar; May row from PDF
    (29,  182, 2026, 1, 144),   # Lalit Ahuja
    (29,  182, 2026, 5, 168),
    (1,   161, 2026, 1, 144),   # Madhu Retineni
    (1,   161, 2026, 2, 160),
    (1,   161, 2026, 3, 144),
    (1,   161, 2026, 5, 168),
    (69,  161, 2026, 1, 136),   # Tanuja Goturi
    (69,  161, 2026, 2, 152),
    (69,  161, 2026, 3, 128),
    (69,  161, 2026, 5, 160),
    (144, 171, 2026, 1, 136),   # Sriram Cherukuvada (InvID 119606)
    (144, 171, 2026, 2, 152),
    (144, 171, 2026, 3, 128),   # InvID 136524 started Feb; both contribute
    (144, 171, 2026, 5, 160),
    (17,  171, 2026, 1, 136),   # Suresh Rachabandi (WK OVIDSP, InvID 136524)
    (17,  171, 2026, 2, 152),
    (17,  171, 2026, 3, 128),
    (17,  171, 2026, 5, 160),
    (148, 170, 2026, 1, 104),   # Ashok Pasupuleti  (started 29 Jan, ended 28 Feb)
    (148, 170, 2026, 2, 136),
    (14,  170, 2026, 2,  72),   # Birju Shah  (ended 28 Feb)
    (14,  170, 2026, 3, 160),
    (151, 170, 2026, 2, 160),   # Praveen Kumar Duta  (Feb only, started 17 Feb)
]


# ---------------------------------------------------------------------------
# DB helpers
# ---------------------------------------------------------------------------

def get_conn(cfg):
    return mysql.connector.connect(
        host     = cfg.get("db", "DB_SERVER"),
        database = cfg.get("db", "DB_DATABASE"),
        user     = cfg.get("db", "DB_USERNAME"),
        password = cfg.get("db", "DB_PASSWORD"),
        port     = cfg.getint("db", "DB_PORT", fallback=3306),
    )


def ensure_tables(conn):
    cur = conn.cursor()
    cur.execute(DDL_RESOURCES)
    cur.execute(DDL_TIMESHEETS)
    conn.commit()
    cur.close()
    print("✅ Tables ready: ClientResources, ResourceTimesheets")


def load_resources(conn):
    cur = conn.cursor()
    inserted = updated = 0
    for row in RESOURCES:
        customer, project, employee, invoice_id, rate_type, rate, rid, pid, start, end = row
        cur.execute("""
            INSERT INTO ClientResources
                (CustomerName, ProjectName, EmployeeName, InvoiceId, RateType, Rate,
                 ResourceId, ProjectId, StartDate, EndDate)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            ON DUPLICATE KEY UPDATE
                CustomerName=VALUES(CustomerName), ProjectName=VALUES(ProjectName),
                EmployeeName=VALUES(EmployeeName), RateType=VALUES(RateType),
                Rate=VALUES(Rate), StartDate=VALUES(StartDate), EndDate=VALUES(EndDate)
        """, (customer, project, employee, invoice_id, rate_type, rate, rid, pid, start, end))
        if cur.rowcount == 1:
            inserted += 1
        elif cur.rowcount == 2:
            updated += 1
    conn.commit()
    cur.close()
    print(f"✅ ClientResources: {inserted} inserted, {updated} updated")


def load_timesheets(conn):
    cur = conn.cursor()
    inserted = updated = 0
    for rid, pid, year, month, hours in TIMESHEETS:
        cur.execute("""
            INSERT INTO ResourceTimesheets (ResourceId, ProjectId, TimesheetYear, TimesheetMonth, WorkDuration)
            VALUES (%s,%s,%s,%s,%s)
            ON DUPLICATE KEY UPDATE WorkDuration=VALUES(WorkDuration)
        """, (rid, pid, year, month, hours))
        if cur.rowcount == 1:
            inserted += 1
        elif cur.rowcount == 2:
            updated += 1
    conn.commit()
    cur.close()
    print(f"✅ ResourceTimesheets: {inserted} inserted, {updated} updated")


def print_summary(conn):
    cur = conn.cursor()
    cur.execute("""
        SELECT CustomerName,
               COUNT(DISTINCT ResourceId)              AS Resources,
               SUM(CASE WHEN EndDate IS NULL THEN 1 ELSE 0 END) AS Active,
               SUM(CASE WHEN EndDate IS NOT NULL THEN 1 ELSE 0 END) AS Exited
        FROM ClientResources
        GROUP BY CustomerName
        ORDER BY CustomerName
    """)
    print("\n📋 Resource summary:")
    print(f"  {'Client':<8} {'Total':>8} {'Active':>8} {'Exited':>8}")
    print("  " + "-"*34)
    for row in cur.fetchall():
        print(f"  {row[0]:<8} {row[1]:>8} {row[2]:>8} {row[3]:>8}")

    cur.execute("""
        SELECT CustomerName,
               TimesheetYear AS Year, TimesheetMonth AS Month,
               COUNT(DISTINCT rt.ResourceId) AS Reporting,
               SUM(rt.WorkDuration)          AS TotalHours
        FROM ResourceTimesheets rt
        JOIN ClientResources cr ON rt.ResourceId=cr.ResourceId AND rt.ProjectId=cr.ProjectId
        GROUP BY CustomerName, Year, Month
        ORDER BY CustomerName, Year, Month
    """)
    print("\n📊 Timesheet summary (hours billed):")
    print(f"  {'Client':<8} {'Yr':>4} {'Mo':>4} {'FTEs':>6} {'Hours':>8}")
    print("  " + "-"*34)
    for row in cur.fetchall():
        print(f"  {row[0]:<8} {row[1]:>4} {row[2]:>4} {row[3]:>6} {row[4]:>8}")
    cur.close()


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    reload = "--reload" in sys.argv

    cfg = configparser.ConfigParser()
    cfg.read(CONFIG_PATH)
    conn = get_conn(cfg)

    if reload:
        cur = conn.cursor()
        cur.execute("DROP TABLE IF EXISTS ResourceTimesheets")
        cur.execute("DROP TABLE IF EXISTS ClientResources")
        conn.commit()
        cur.close()
        print("🗑  Dropped existing tables.")

    ensure_tables(conn)
    load_resources(conn)
    load_timesheets(conn)
    print_summary(conn)
    conn.close()
    print("\n✅ Done.")
