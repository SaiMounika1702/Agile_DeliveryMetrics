-- =============================================================================
-- AgileDeliveryMetrics — External / Manual Metric Value Storage
-- Run after: 01_create_schema.sql, 02_seed_data.sql
--
-- Purpose
-- -------
-- Provides structured tables for every KPI sub-metric that cannot be derived
-- directly from Jira.  Data can be populated from:
--   AARAM      — billing, bench, attrition, timesheet
--   ACARSH     — revenue, client retention, referrals, testimonials
--   DevOps     — CI/CD build results, test coverage
--   Devailey   — AI usage rates
--   CSAT       — customer satisfaction surveys
--   Manual     — escalations, resource risk, skill gap, other manual KPIs
--
-- Design
-- ------
-- Three layers:
--   1. Source import tables — raw data as received from each system
--   2. ClientMetricValues   — normalised, period-tagged actual values for every
--                             KPI parameter key (matches KPI_CATALOG keys in
--                             kpi_engine.py); computed from source tables or
--                             entered directly
--   3. Computed views       — derive metric values from source import tables
--                             and keep ClientMetricValues up to date
--
-- MetricKey values (must match kpi_engine.py KPI_CATALOG parameter keys)
-- -----------------------------------------------------------------------
-- Sprint  : velocity_variance, planned_vs_completed, defect_density,
--           test_coverage, milestone_slippage, cicd_success, ai_usage
-- Team    : monthly_attrition, critical_resource_risk, skill_gap,
--           new_joiner_attrition, involuntary_attrition
-- Process : sp_estimation_coverage, effort_logging_rate,
--           unestimated_backlog, timesheet_submission, leave_logging
-- CSAT    : csat_score, escalations
-- Billability: billing_count, bench_rate, bench_duration, billable_hours
-- Growth  : revenue_growth, client_retention, contract_renewal,
--           referrals, testimonials
-- =============================================================================

-- ===========================================================================
-- Layer 1: Source import tables
-- ===========================================================================

-- ---------------------------------------------------------------------------
-- AARAM import — monthly billing, bench, attrition, process data
-- ---------------------------------------------------------------------------
DROP TABLE IF EXISTS AaramImport;
CREATE TABLE AaramImport (
    AaramImportId          INT           NOT NULL PRIMARY KEY AUTO_INCREMENT,
    ClientId               INT           NOT NULL,
    PeriodYear             SMALLINT      NOT NULL,
    PeriodMonth            TINYINT       NOT NULL,  -- 1-12

    -- Billability
    BillingCount           INT,                      -- billable resources this month
    BillingTarget          INT,                      -- expected billable count
    BenchCount             INT,                      -- non-billable / bench resources
    TotalHeadcount         INT,                      -- total active resources
    AvgBenchDurationDays   DECIMAL(8,2), -- average days each bench resource has been on bench
    BillableHoursTotal     DECIMAL(10,2),            -- total hours billed
    BillableFTECount       INT,                      -- number of billable FTEs

    -- Team / attrition
    VoluntaryExits         INT,
    InvoluntaryExits       INT,
    AvgHeadcount           DECIMAL(8,2),
    NewJoinerCount         INT,
    NewJoinerExits3Mo      INT,                      -- new joiners who left within 3 months

    -- Process
    TimesheetSubmissions   INT,                      -- on-time timesheet rows
    TimesheetExpected      INT,                      -- expected timesheet rows
    AbsenceLogged          INT,                      -- absences logged on time
    AbsenceTotal           INT,                      -- total absences

    -- Metadata
    ImportedAt             DATETIME      NOT NULL DEFAULT CURRENT_TIMESTAMP,
    ImportedBy             VARCHAR(100),
    SourceFile             VARCHAR(500),
    Notes                  TEXT,

    UNIQUE KEY uq_aaram (ClientId, PeriodYear, PeriodMonth),
    INDEX idx_aaram_client (ClientId),
    INDEX idx_aaram_period (PeriodYear, PeriodMonth)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- ---------------------------------------------------------------------------
-- ACARSH import — quarterly revenue, retention, growth data
-- ---------------------------------------------------------------------------
DROP TABLE IF EXISTS AcarshImport;
CREATE TABLE AcarshImport (
    AcarshImportId          INT          NOT NULL PRIMARY KEY AUTO_INCREMENT,
    ClientId                INT          NOT NULL,
    PeriodYear              SMALLINT     NOT NULL,
    PeriodQuarter           TINYINT      NOT NULL,  -- 1-4

    -- Revenue growth
    RevenueCurrentPeriod    DECIMAL(15,2),
    RevenuePriorPeriod      DECIMAL(15,2),

    -- Client retention
    ClientsAtStart          INT,
    ClientsAtEnd            INT,
    NewClientsAdded         INT,

    -- Contract renewal
    ContractsDueForRenewal  INT,
    ContractsRenewed        INT,

    -- Relationship
    ReferralsCount          INT,         -- referral leads generated this quarter
    TestimonialsCount       INT,         -- case studies / testimonials secured

    -- Metadata
    ImportedAt              DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
    ImportedBy              VARCHAR(100),
    SourceFile              VARCHAR(500),
    Notes                   TEXT,

    UNIQUE KEY uq_acarsh (ClientId, PeriodYear, PeriodQuarter),
    INDEX idx_acarsh_client (ClientId),
    INDEX idx_acarsh_period (PeriodYear, PeriodQuarter)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- ---------------------------------------------------------------------------
-- DevOps import — CI/CD build results and test coverage per sprint/period
-- ---------------------------------------------------------------------------
DROP TABLE IF EXISTS DevOpsImport;
CREATE TABLE DevOpsImport (
    DevOpsImportId      INT           NOT NULL PRIMARY KEY AUTO_INCREMENT,
    ClientId            INT           NOT NULL,
    PeriodLabel         VARCHAR(100)  NOT NULL, -- 'Sprint 12', '2024-Q1', '2024-03'
    PeriodStart         DATE,
    PeriodEnd           DATE,

    -- CI/CD
    TotalBuilds         INT           DEFAULT 0,
    SuccessfulBuilds    INT           DEFAULT 0,
    FailedBuilds        INT           DEFAULT 0,

    -- Test coverage
    TestCoveragePct     DECIMAL(8,2),            -- covered / total × 100
    TestsTotal          INT,
    TestsCovered        INT,

    -- Defect density (can come from DevOps pipeline too)
    BugsReported        INT,
    StoryPointsDelivered DECIMAL(8,2),

    -- Source system
    Source              VARCHAR(100),            -- 'jenkins', 'github_actions', 'azure_devops', 'manual'
    ImportedAt          DATETIME      NOT NULL DEFAULT CURRENT_TIMESTAMP,
    ImportedBy          VARCHAR(100),
    Notes               TEXT,

    UNIQUE KEY uq_devops (ClientId, PeriodLabel),
    INDEX idx_devops_client (ClientId),
    INDEX idx_devops_period (PeriodLabel)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- ---------------------------------------------------------------------------
-- Devailey / AI usage import — per sprint or monthly
-- ---------------------------------------------------------------------------
DROP TABLE IF EXISTS AiUsageImport;
CREATE TABLE AiUsageImport (
    AiUsageImportId   INT          NOT NULL PRIMARY KEY AUTO_INCREMENT,
    ClientId          INT          NOT NULL,
    PeriodLabel       VARCHAR(100) NOT NULL,
    PeriodStart       DATE,
    PeriodEnd         DATE,

    TotalUsers        INT          DEFAULT 0,  -- total team members in scope
    AiActiveUsers     INT          DEFAULT 0,  -- users who used AI tool at least once
    AiSessionCount    INT          DEFAULT 0,
    AiTokensUsed      BIGINT       DEFAULT 0,

    Source            VARCHAR(100),            -- 'devailey', 'copilot', 'manual'
    ImportedAt        DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
    ImportedBy        VARCHAR(100),
    Notes             TEXT,

    UNIQUE KEY uq_ai (ClientId, PeriodLabel),
    INDEX idx_ai_client (ClientId)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- ---------------------------------------------------------------------------
-- CSAT import — customer satisfaction surveys per period
-- ---------------------------------------------------------------------------
DROP TABLE IF EXISTS CsatImport;
CREATE TABLE CsatImport (
    CsatImportId      INT          NOT NULL PRIMARY KEY AUTO_INCREMENT,
    ClientId          INT          NOT NULL,
    PeriodLabel       VARCHAR(100) NOT NULL,  -- e.g. '2024-Q2', '2024-06'
    SurveyDate        DATE,

    -- CSAT score
    CsatScore         DECIMAL(5,2),           -- 1.00 – 5.00 average
    Respondents       INT          DEFAULT 0,
    MaxScore          DECIMAL(5,2) DEFAULT 5.0,

    -- Escalations
    EscalationCount   INT          DEFAULT 0,

    ImportedAt        DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
    ImportedBy        VARCHAR(100),
    Notes             TEXT,

    UNIQUE KEY uq_csat (ClientId, PeriodLabel),
    INDEX idx_csat_client (ClientId)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- ===========================================================================
-- Layer 2: Normalised metric values table
-- Stores the computed or manually entered actual value for each KPI parameter.
-- MetricKey MUST match parameter keys in kpi_engine.py KPI_CATALOG.
-- ===========================================================================

DROP TABLE IF EXISTS ClientMetricValues;
CREATE TABLE ClientMetricValues (
    MetricValueId   INT           NOT NULL PRIMARY KEY AUTO_INCREMENT,
    ClientId        INT           NOT NULL,
    CategoryKey     VARCHAR(50)   NOT NULL, -- 'sprint','team','process','csat','billability','growth'
    MetricKey       VARCHAR(100)  NOT NULL, -- matches KPI_CATALOG parameter key
    PeriodType      VARCHAR(20)   NOT NULL DEFAULT 'monthly',
                                            -- 'sprint' | 'monthly' | 'quarterly' | 'yearly'
    PeriodLabel     VARCHAR(100)  NOT NULL, -- 'Sprint 12' | '2024-03' | '2024-Q1' | '2024'
    PeriodStart     DATE,
    PeriodEnd       DATE,
    ActualValue     DECIMAL(15,4),          -- the metric value (% / count / score / days)
    DataSource      VARCHAR(100),           -- 'jira' | 'aaram' | 'acarsh' | 'devops'
                                            -- | 'devailey' | 'csat' | 'manual'
    IsManualEntry   TINYINT(1)    NOT NULL DEFAULT 0,
    EnteredBy       VARCHAR(100),
    EnteredAt       DATETIME      NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UpdatedAt       DATETIME      NOT NULL DEFAULT CURRENT_TIMESTAMP
                                  ON UPDATE CURRENT_TIMESTAMP,
    Notes           TEXT,

    UNIQUE KEY uq_cmv (ClientId, CategoryKey, MetricKey, PeriodType, PeriodLabel),
    INDEX idx_cmv_client   (ClientId),
    INDEX idx_cmv_category (CategoryKey, MetricKey),
    INDEX idx_cmv_period   (PeriodType, PeriodLabel),
    INDEX idx_cmv_updated  (UpdatedAt)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- Manual entry table — simplified insert surface for admin forms
-- Rows here are also synced into ClientMetricValues via the application layer.
DROP TABLE IF EXISTS ManualMetricEntry;
CREATE TABLE ManualMetricEntry (
    ManualEntryId   INT           NOT NULL PRIMARY KEY AUTO_INCREMENT,
    ClientId        INT           NOT NULL,
    CategoryKey     VARCHAR(50)   NOT NULL,
    MetricKey       VARCHAR(100)  NOT NULL,
    PeriodLabel     VARCHAR(100)  NOT NULL,
    ActualValue     DECIMAL(15,4),
    EnteredBy       VARCHAR(100),
    EnteredAt       DATETIME      NOT NULL DEFAULT CURRENT_TIMESTAMP,
    Notes           TEXT,

    INDEX idx_mme_client   (ClientId),
    INDEX idx_mme_category (CategoryKey, MetricKey),
    INDEX idx_mme_period   (PeriodLabel)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- ===========================================================================
-- Layer 3: Computed views — derive metric values from source import tables
-- These can be used to populate ClientMetricValues via application logic or
-- event triggers.
-- ===========================================================================

-- ---------------------------------------------------------------------------
-- AARAM-derived metrics (monthly)
-- ---------------------------------------------------------------------------
DROP VIEW IF EXISTS vw_AaramMetrics;
CREATE VIEW vw_AaramMetrics AS
SELECT
    ClientId,
    PeriodYear,
    PeriodMonth,
    CONCAT(PeriodYear, '-', LPAD(PeriodMonth, 2, '0'))           AS PeriodLabel,

    -- Billability
    CASE WHEN BillingTarget  > 0
         THEN ROUND(BillingCount  * 100.0 / BillingTarget,  2)   END AS billing_count,
    CASE WHEN TotalHeadcount > 0
         THEN ROUND(BenchCount    * 100.0 / TotalHeadcount, 2)   END AS bench_rate,
    AvgBenchDurationDays                                              AS bench_duration,
    CASE WHEN BillableFTECount > 0
         THEN ROUND(BillableHoursTotal / BillableFTECount,  2)   END AS billable_hours,

    -- Team attrition (monthly %)
    CASE WHEN AvgHeadcount > 0
         THEN ROUND(VoluntaryExits   * 100.0 / AvgHeadcount, 2)  END AS monthly_attrition,
    CASE WHEN AvgHeadcount > 0
         THEN ROUND(InvoluntaryExits * 100.0 / AvgHeadcount, 2)  END AS involuntary_attrition,
    CASE WHEN NewJoinerCount > 0
         THEN ROUND(NewJoinerExits3Mo * 100.0 / NewJoinerCount, 2) END AS new_joiner_attrition,

    -- Process
    CASE WHEN TimesheetExpected > 0
         THEN ROUND(TimesheetSubmissions * 100.0 / TimesheetExpected, 2) END AS timesheet_submission,
    CASE WHEN AbsenceTotal > 0
         THEN ROUND(AbsenceLogged * 100.0 / AbsenceTotal, 2)     END AS leave_logging

FROM AaramImport;

-- ---------------------------------------------------------------------------
-- ACARSH-derived metrics (quarterly)
-- ---------------------------------------------------------------------------
DROP VIEW IF EXISTS vw_AcarshMetrics;
CREATE VIEW vw_AcarshMetrics AS
SELECT
    ClientId,
    PeriodYear,
    PeriodQuarter,
    CONCAT(PeriodYear, '-Q', PeriodQuarter)                       AS PeriodLabel,

    -- Revenue growth %
    CASE WHEN RevenuePriorPeriod > 0
         THEN ROUND((RevenueCurrentPeriod - RevenuePriorPeriod)
                    / RevenuePriorPeriod * 100, 2)                END AS revenue_growth,

    -- Client retention % = (end - new) / start × 100
    CASE WHEN ClientsAtStart > 0
         THEN ROUND((ClientsAtEnd - NewClientsAdded) * 100.0
                    / ClientsAtStart, 2)                          END AS client_retention,

    -- Contract renewal %
    CASE WHEN ContractsDueForRenewal > 0
         THEN ROUND(ContractsRenewed * 100.0
                    / ContractsDueForRenewal, 2)                  END AS contract_renewal,

    ReferralsCount                                                    AS referrals,
    TestimonialsCount                                                 AS testimonials

FROM AcarshImport;

-- ---------------------------------------------------------------------------
-- DevOps-derived metrics
-- ---------------------------------------------------------------------------
DROP VIEW IF EXISTS vw_DevOpsMetrics;
CREATE VIEW vw_DevOpsMetrics AS
SELECT
    ClientId,
    PeriodLabel,
    PeriodStart,
    PeriodEnd,

    -- CI/CD success rate %
    CASE WHEN TotalBuilds > 0
         THEN ROUND(SuccessfulBuilds * 100.0 / TotalBuilds, 2)   END AS cicd_success,

    -- Test coverage %
    CASE WHEN TestsTotal > 0 AND TestsCovered IS NOT NULL
         THEN ROUND(TestsCovered * 100.0 / TestsTotal, 2)
         ELSE TestCoveragePct                                     END AS test_coverage,

    -- Defect density (bugs / SP delivered)
    CASE WHEN StoryPointsDelivered > 0
         THEN ROUND(BugsReported / StoryPointsDelivered, 4)      END AS defect_density

FROM DevOpsImport;

-- ---------------------------------------------------------------------------
-- AI usage-derived metrics
-- ---------------------------------------------------------------------------
DROP VIEW IF EXISTS vw_AiUsageMetrics;
CREATE VIEW vw_AiUsageMetrics AS
SELECT
    ClientId,
    PeriodLabel,
    PeriodStart,
    PeriodEnd,
    CASE WHEN TotalUsers > 0
         THEN ROUND(AiActiveUsers * 100.0 / TotalUsers, 2)       END AS ai_usage
FROM AiUsageImport;

-- ---------------------------------------------------------------------------
-- CSAT-derived metrics
-- ---------------------------------------------------------------------------
DROP VIEW IF EXISTS vw_CsatMetrics;
CREATE VIEW vw_CsatMetrics AS
SELECT
    ClientId,
    PeriodLabel,
    SurveyDate,
    CsatScore      AS csat_score,
    EscalationCount AS escalations
FROM CsatImport;

-- ===========================================================================
-- Reference: KPI parameter catalogue
-- Documents every parameter key, its category, unit, and data source.
-- Used as a lookup by data-entry UIs and import scripts.
-- ===========================================================================

DROP TABLE IF EXISTS KpiParameterCatalogue;
CREATE TABLE KpiParameterCatalogue (
    ParameterId     INT           NOT NULL PRIMARY KEY AUTO_INCREMENT,
    CategoryKey     VARCHAR(50)   NOT NULL,
    MetricKey       VARCHAR(100)  NOT NULL,
    Label           VARCHAR(200)  NOT NULL,
    Unit            VARCHAR(50),           -- '%', 'count', 'score/5', 'days', 'hours'
    GreenThreshold  VARCHAR(50),
    AmberThreshold  VARCHAR(50),
    RedThreshold    VARCHAR(50),
    Formula         VARCHAR(500),
    DataSource      VARCHAR(100),          -- primary source
    Weight          INT,
    IsJiraComputable TINYINT(1)   NOT NULL DEFAULT 0,
    IsActive        TINYINT(1)   NOT NULL DEFAULT 1,
    UNIQUE KEY uq_kpc (CategoryKey, MetricKey)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- Seed the catalogue from the KPI spec (§7 of requirements doc)
INSERT INTO KpiParameterCatalogue
  (CategoryKey, MetricKey, Label, Unit, GreenThreshold, AmberThreshold, RedThreshold,
   Formula, DataSource, Weight, IsJiraComputable)
VALUES
-- Sprint
('sprint','velocity_variance',    'Velocity Variance',          '%',       '≤10%',    '10–20%',  '>20%',   'Actual − Planned velocity deviation',            'Jira (Sprint Report)', 10, 1),
('sprint','planned_vs_completed', 'Planned vs Completed',       '%',       '≥95%',    '85–94%',  '<85%',   'Completed SP / Planned SP × 100',                'Jira (Sprint Report)', 10, 1),
('sprint','defect_density',       'Defect Density',             'ratio',   '≤0.5',    '0.5–1',   '>1',     'Defects / Story Points delivered',               'Jira / DevOps',        10, 0),
('sprint','test_coverage',        'Test Coverage',              '%',       '≥85%',    '70–84%',  '<70%',   'Covered Code / Total Code × 100',                'DevOps / SonarQube',   10, 0),
('sprint','milestone_slippage',   'Milestone Slippage',         '%',       '0%',      '≤5%',     '>5%',    'Tickets carried to next sprint / Total × 100',   'Jira',                 10, 1),
('sprint','cicd_success',         'CI/CD Success Rate',         '%',       '≥96%',    '85–95%',  '<85%',   'Successful Builds / Total Builds × 100',          'DevOps Tool',           5, 0),
('sprint','ai_usage',             'AI Usage',                   '%',       '>95%',    '85–95%',  '<85%',   'AI tool adoption rate',                           'Devailey',             10, 0),
-- Team
('team','monthly_attrition',      'Monthly Attrition Rate',     '%/mo',    '≤1.5%',   '1.6–2.5%','≥2.5%', 'Voluntary Exits / Avg Headcount × 100',          'AARAM',                20, 0),
('team','critical_resource_risk', 'Critical Resource Risk',     'count',   '0',       '1',       '>1',     'Count of at-risk critical resources',             'Manual Input',         25, 0),
('team','skill_gap',              'Skill Gap in Resources',     'count',   '0',       '1',       '>1',     'Count of identified skill gaps',                  'Manual Input',         10, 0),
('team','new_joiner_attrition',   'New Joiner Attrition',       '%',       '≤5%',     '6–12%',   '>12%',   'Exits within 3mo / Total New Joiners × 100',      'AARAM',                25, 0),
('team','involuntary_attrition',  'Involuntary Attrition Rate', '%',       '≤1%',     '1–2%',    '>2%',    'Involuntary Exits / Avg Headcount × 100',         'Manual Input',         20, 0),
-- Process
('process','sp_estimation_coverage','SP Estimation Coverage',   '%',       '≥95%',    '85–94%',  '<85%',   'Stories with SP / Total Stories × 100',           'Jira',                 30, 1),
('process','effort_logging_rate', 'Hour-Level Effort Logging',  '%',       '≥95%',    '85–94%',  '<85%',   'Tasks with Hours / Total Closed Tasks × 100',     'Jira',                 30, 1),
('process','unestimated_backlog', 'Unestimated Backlog Items',  '%',       '≤5%',     '6–15%',   '>15%',   'Items without SP / Total Backlog × 100',          'Jira',                 20, 1),
('process','timesheet_submission','Timesheet Submission Rate',  '%',       '≥98%',    '90–97%',  '<90%',   'On-time Submissions / Expected × 100',            'AARAM',                10, 0),
('process','leave_logging',       'Leave/Absence Logging',      '%',       '≥95%',    '85–94%',  '<85%',   'On-time Absences / Total Absences × 100',         'AARAM',                10, 0),
-- CSAT
('csat','csat_score',             'CSAT Score',                 'score/5', '≥4.5',    '4.0–4.49','<4.0',   'Direct CSAT survey input',                        'CSAT Survey',          10, 0),
('csat','escalations',            'Customer Escalations',       'count',   '0',       '1',       '>1',     'Count of escalations in period',                  'Manual Input',         10, 0),
-- Billability
('billability','billing_count',   'No. of Billings in Month',   '%',       '≥100%',   '90–99%',  '<90%',   'Actual / Target billable resource count × 100',   'AARAM',                25, 0),
('billability','bench_rate',      'Bench Rate',                 '%',       '≤10%',    '11–20%',  '>20%',   'Non-billable / Total resources × 100',            'AARAM',                25, 0),
('billability','bench_duration',  'Avg Bench Duration',         'days',    '≤30',     '30–60',   '>60',    'Total Bench Days / Bench Resources',               'AARAM',                25, 0),
('billability','billable_hours',  'Billable Hours per FTE',     'hours',   '≥140',    '120–139', '<120',   'Total Billed Hours / Total Billable FTEs',         'AARAM',                25, 0),
-- Growth & Relationship
('growth','revenue_growth',       'Account Revenue Growth Rate','%',       '≥10% QoQ','5–9% QoQ','<5%',   '(Current − Prior) / Prior × 100',                 'ACARSH',               20, 0),
('growth','client_retention',     'Client Retention Rate',      '%',       '≥90%',    '80–89%',  '<80%',   '(End − New) / Start × 100',                       'ACARSH',               20, 0),
('growth','contract_renewal',     'Contract/SOW Renewal Rate',  '%',       '≥95%',    '85–94%',  '<85%',   'Renewed / Due for Renewal × 100',                 'ACARSH',               20, 0),
('growth','referrals',            'Referrals/Introductions',    'count',   '≥2/Qtr',  '1/Qtr',   '0/Qtr',  'Count of referral leads per quarter',              'ACARSH',               20, 0),
('growth','testimonials',         'Testimonials Secured',       'count',   '≥2/Qtr',  '1/Qtr',   '0/Qtr',  'Count of case studies / testimonials',             'ACARSH',               20, 0);
