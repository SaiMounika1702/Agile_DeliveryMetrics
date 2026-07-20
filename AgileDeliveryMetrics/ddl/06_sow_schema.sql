-- =============================================================================
-- SOW Normalized Schema  —  ACARsh_db
-- Tables: SOWMaster, SOWPosition, SOWPositionResource
-- View:   SOWDetail  (replaces old flat table; backward-compatible with kpi_engine.py)
-- Run order: after 02_seed_data.sql
-- =============================================================================

-- Drop child tables first, then parent
DROP TABLE IF EXISTS ACARsh_db.SOWPositionResource;
DROP TABLE IF EXISTS ACARsh_db.SOWPosition;
DROP TABLE IF EXISTS ACARsh_db.SOWMaster;

-- Drop SOWDetail whether it is a table or a view
DROP TABLE IF EXISTS ACARsh_db.SOWDetail;
DROP VIEW  IF EXISTS ACARsh_db.SOWDetail;

-- -----------------------------------------------------------------------------
-- SOWMaster  — one row per SOW document / contract
-- -----------------------------------------------------------------------------
CREATE TABLE ACARsh_db.SOWMaster (
    SOWId       INT           NOT NULL PRIMARY KEY,   -- from CSV "SOW ID" column
    Client      VARCHAR(30)   NOT NULL,               -- "WK" | "LDI" | "Tradepending"
    SOWFileName VARCHAR(250),
    SOWName     VARCHAR(300)
);

-- -----------------------------------------------------------------------------
-- SOWPosition  — one row per numbered position slot within a SOW
-- A position can host multiple resources over time (replacements) via SOWPositionResource.
-- -----------------------------------------------------------------------------
CREATE TABLE ACARsh_db.SOWPosition (
    SOWPositionId   INT           NOT NULL PRIMARY KEY AUTO_INCREMENT,
    SOWId           INT           NOT NULL,
    PositionNumber  INT           NOT NULL,
    Role            VARCHAR(200),
    UNIQUE  KEY uq_sow_position (SOWId, PositionNumber),
    FOREIGN KEY (SOWId) REFERENCES ACARsh_db.SOWMaster(SOWId)
);

-- -----------------------------------------------------------------------------
-- SOWPositionResource  — one row per resource assignment to a position
-- Supports sequential replacements (same position, different date ranges) and
-- simultaneous co-occupants (same position, overlapping dates).
-- -----------------------------------------------------------------------------
CREATE TABLE ACARsh_db.SOWPositionResource (
    SOWPositionResourceId INT           NOT NULL PRIMARY KEY AUTO_INCREMENT,
    SOWPositionId         INT           NOT NULL,
    Resource              VARCHAR(200),               -- display name
    ResourceId            INT,                        -- internal HR id
    EmployeeCode          VARCHAR(50),                -- e.g. "AH428"
    StartDate             DATE,                       -- engagement start
    EndDate               DATE,                       -- engagement end (NULL = ongoing)
    BillingStartDate      DATE,                       -- billing contract start
    BillingEndDate        DATE,                       -- billing contract end (NULL = ongoing)
    EndReason             VARCHAR(100),               -- "Client Rampdown", "Resignation", etc.
    SOWRate               DECIMAL(10, 2),
    RateType              VARCHAR(20),                -- "Monthly" | "Hourly"
    Currency              VARCHAR(5),
    Location              VARCHAR(50),
    FOREIGN KEY (SOWPositionId) REFERENCES ACARsh_db.SOWPosition(SOWPositionId)
);

-- -----------------------------------------------------------------------------
-- SOWDetail VIEW  — flat projection compatible with all kpi_engine.py queries
-- Exposes: Client, Role, Resource, ResourceId, EmployeeCode,
--          StartDate, EndDate, BillingStartDate, BillingEndDate,
--          EndReason, SOWRate, RateType, Currency, Location,
--          SOWId, SOWFileName, SOWName, SOWPositionID, SOWPositionId
-- -----------------------------------------------------------------------------
CREATE VIEW ACARsh_db.SOWDetail AS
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
    sp.PositionNumber  AS SOWPositionNumber,
    sp.SOWPositionId,
    spr.SOWPositionResourceId
FROM  ACARsh_db.SOWMaster          sm
JOIN  ACARsh_db.SOWPosition        sp  ON sp.SOWId         = sm.SOWId
JOIN  ACARsh_db.SOWPositionResource spr ON spr.SOWPositionId = sp.SOWPositionId;
