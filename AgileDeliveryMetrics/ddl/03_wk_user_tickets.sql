-- =============================================================================
-- AgileDeliveryMetrics — WK User-Centric Ticket Tables
-- Run after: 01_create_schema.sql, 02_seed_data.sql
--
-- Purpose:
--   Track all Jira tickets ever assigned to an approved WK team member,
--   capturing the full developer→QA assignment chain so both roles are
--   credited for the same ticket in metrics queries.
--
-- Tables:
--   WKTickets            — master issue record (one row per Jira issue)
--   WKTicketSprints      — sprint membership (ticket can span multiple sprints)
--   WKTicketAssignments  — full assignment history chain (dev=seq 1, QA=seq 2 …)
--   WKTicketWorkLogs     — raw worklog entries from Jira
--
-- Views:
--   vw_WKUserSprintMetrics   — per-user per-sprint tickets/SP counts + RAG
--   vw_WKUserWorklogSummary  — hours logged per user per month
--   vw_WKUserTicketSummary   — ticket counts by role/status/type
-- =============================================================================

-- Drop views first (no FK deps)
DROP VIEW IF EXISTS vw_WKUserSprintMetrics;
DROP VIEW IF EXISTS vw_WKUserWorklogSummary;
DROP VIEW IF EXISTS vw_WKUserTicketSummary;

-- Drop tables in reverse FK order
DROP TABLE IF EXISTS WKTicketWorkLogs;
DROP TABLE IF EXISTS WKTicketAssignments;
DROP TABLE IF EXISTS WKTicketSprints;
DROP TABLE IF EXISTS WKTickets;
DROP TABLE IF EXISTS WKUsers;

-- -----------------------------------------------------------------------------
-- WKUsers — approved assignees resolved to Jira usernames
-- Display names (from config) are looked up via the Jira user-search API so
-- JQL uses the reliable internal username rather than the human-readable name.
-- -----------------------------------------------------------------------------
CREATE TABLE WKUsers (
    WKUserId          INT          NOT NULL PRIMARY KEY AUTO_INCREMENT,
    ClientId          INT          NOT NULL,
    JiraUsername      VARCHAR(255) NOT NULL,
    DisplayName       VARCHAR(255),
    EmailAddress      VARCHAR(255),
    IsApprovedAssignee TINYINT(1)  NOT NULL DEFAULT 1,
    LastSyncedAt      DATETIME,
    UNIQUE KEY uq_wku_user (ClientId, JiraUsername),
    INDEX idx_wku_display (DisplayName)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- -----------------------------------------------------------------------------
-- WKTickets — one row per Jira issue key
-- -----------------------------------------------------------------------------
CREATE TABLE WKTickets (
    WKTicketId        INT            NOT NULL PRIMARY KEY AUTO_INCREMENT,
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
    UNIQUE KEY uq_wkt_key (IssueKey),
    INDEX idx_wkt_client   (ClientId),
    INDEX idx_wkt_status   (CurrentStatus),
    INDEX idx_wkt_assignee (CurrentAssignee),
    INDEX idx_wkt_updated  (IssueUpdatedAt)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- -----------------------------------------------------------------------------
-- WKTicketSprints — sprint membership per ticket (many-to-many)
-- A ticket can appear in more than one sprint (e.g. carried over sprints).
-- -----------------------------------------------------------------------------
CREATE TABLE WKTicketSprints (
    WKTicketSprintId  INT          NOT NULL PRIMARY KEY AUTO_INCREMENT,
    WKTicketId        INT          NOT NULL,
    JiraSprintId      BIGINT,
    SprintName        VARCHAR(200),
    SprintState       VARCHAR(50),
    SprintStartDate   DATE,
    SprintEndDate     DATE,
    BoardId           BIGINT,
    BoardName         VARCHAR(200),
    UNIQUE KEY uq_wkts (WKTicketId, JiraSprintId),
    INDEX idx_wkts_ticket (WKTicketId),
    INDEX idx_wkts_sprint (JiraSprintId),
    INDEX idx_wkts_start  (SprintStartDate),
    INDEX idx_wkts_board  (BoardId),
    CONSTRAINT fk_wkts_ticket FOREIGN KEY (WKTicketId)
        REFERENCES WKTickets(WKTicketId) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- -----------------------------------------------------------------------------
-- WKTicketAssignments — full assignment chain per ticket
--   SequenceNumber = 1 → first assignee (developer)
--   SequenceNumber = 2 → second assignee (QA / reviewer)
--   SequenceNumber = 3+ → subsequent reassignments
--   IsApprovedAssignee = 1 → person is in config APPROVED_ASSIGNEES
-- Both developer and QA rows for the same ticket let metrics count the ticket
-- for both roles independently.
-- -----------------------------------------------------------------------------
CREATE TABLE WKTicketAssignments (
    WKAssignmentId      INT          NOT NULL PRIMARY KEY AUTO_INCREMENT,
    WKTicketId          INT          NOT NULL,
    IssueKey            VARCHAR(50)  NOT NULL,
    Assignee            VARCHAR(255) NOT NULL,
    AssignedAt          DATETIME,
    UnassignedAt        DATETIME,
    SequenceNumber      INT          NOT NULL DEFAULT 1,
    IsApprovedAssignee  TINYINT(1)   NOT NULL DEFAULT 0,
    RoleLabel           VARCHAR(20),           -- 'Dev', 'QA', 'Other'
    INDEX idx_wka_ticket   (WKTicketId),
    INDEX idx_wka_assignee (Assignee),
    INDEX idx_wka_approved (IsApprovedAssignee),
    INDEX idx_wka_seq      (SequenceNumber),
    CONSTRAINT fk_wka_ticket FOREIGN KEY (WKTicketId)
        REFERENCES WKTickets(WKTicketId) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- -----------------------------------------------------------------------------
-- WKTicketWorkLogs — raw work log entries from Jira
-- -----------------------------------------------------------------------------
CREATE TABLE WKTicketWorkLogs (
    WKWorkLogId         INT          NOT NULL PRIMARY KEY AUTO_INCREMENT,
    WKTicketId          INT          NOT NULL,
    IssueKey            VARCHAR(50)  NOT NULL,
    Author              VARCHAR(255) NOT NULL,
    TimeSpentSeconds    INT          DEFAULT 0,
    WorkDate            DATETIME,
    Comment             TEXT,
    JiraWorkLogId       VARCHAR(50),
    IsApprovedAssignee  TINYINT(1)   NOT NULL DEFAULT 0,
    UNIQUE KEY uq_wkwl_jira (WKTicketId, JiraWorkLogId),
    INDEX idx_wkwl_ticket (WKTicketId),
    INDEX idx_wkwl_author (Author),
    INDEX idx_wkwl_date   (WorkDate),
    CONSTRAINT fk_wkwl_ticket FOREIGN KEY (WKTicketId)
        REFERENCES WKTickets(WKTicketId) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- =============================================================================
-- VIEWS — derived metrics (no stored data; always live from raw tables)
-- =============================================================================

-- -----------------------------------------------------------------------------
-- vw_WKUserSprintMetrics
-- Per approved-assignee, per sprint: ticket counts, story points, RAG status.
-- Both developer and QA rows for the same ticket produce separate rows in this
-- view, so a ticket contributes to the metrics of every approved person who
-- touched it.
-- RAG thresholds (ticket completion rate):
--   Green  ≥ 80 %
--   Amber  50 – 79 %
--   Red    < 50 %
-- -----------------------------------------------------------------------------
CREATE OR REPLACE VIEW vw_WKUserSprintMetrics AS
SELECT
    wka.Assignee,
    wka.RoleLabel,
    wkts.SprintName,
    wkts.SprintState,
    wkts.SprintStartDate,
    wkts.SprintEndDate,
    COUNT(DISTINCT wkt.WKTicketId)                                                          AS TicketsAssigned,
    SUM(CASE WHEN wkt.CurrentStatus IN ('Done','Closed','Resolved') THEN 1 ELSE 0 END)      AS TicketsCompleted,
    COALESCE(SUM(wkt.StoryPoints), 0)                                                       AS StoryPointsAssigned,
    COALESCE(SUM(CASE WHEN wkt.CurrentStatus IN ('Done','Closed','Resolved')
                      THEN wkt.StoryPoints ELSE 0 END), 0)                                  AS StoryPointsCompleted,
    ROUND(
        CASE WHEN COUNT(DISTINCT wkt.WKTicketId) > 0
             THEN SUM(CASE WHEN wkt.CurrentStatus IN ('Done','Closed','Resolved') THEN 1 ELSE 0 END)
                  / COUNT(DISTINCT wkt.WKTicketId) * 100
             ELSE 0 END, 2
    )                                                                                       AS TicketCompletionPct,
    ROUND(
        CASE WHEN COALESCE(SUM(wkt.StoryPoints), 0) > 0
             THEN COALESCE(SUM(CASE WHEN wkt.CurrentStatus IN ('Done','Closed','Resolved')
                                    THEN wkt.StoryPoints ELSE 0 END), 0)
                  / SUM(wkt.StoryPoints) * 100
             ELSE 0 END, 2
    )                                                                                       AS SPCompletionPct,
    CASE
        WHEN COUNT(DISTINCT wkt.WKTicketId) = 0 THEN 'N/A'
        WHEN SUM(CASE WHEN wkt.CurrentStatus IN ('Done','Closed','Resolved') THEN 1 ELSE 0 END)
             / COUNT(DISTINCT wkt.WKTicketId) >= 0.80 THEN 'Green'
        WHEN SUM(CASE WHEN wkt.CurrentStatus IN ('Done','Closed','Resolved') THEN 1 ELSE 0 END)
             / COUNT(DISTINCT wkt.WKTicketId) >= 0.50 THEN 'Amber'
        ELSE 'Red'
    END                                                                                     AS RAGStatus
FROM WKTicketAssignments wka
JOIN WKTickets      wkt  ON wka.WKTicketId  = wkt.WKTicketId
JOIN WKTicketSprints wkts ON wkt.WKTicketId = wkts.WKTicketId
WHERE wka.IsApprovedAssignee = 1
  AND wkts.SprintStartDate IS NOT NULL
GROUP BY
    wka.Assignee, wka.RoleLabel,
    wkts.SprintName, wkts.SprintState, wkts.SprintStartDate, wkts.SprintEndDate
ORDER BY wkts.SprintStartDate, wka.Assignee;

-- -----------------------------------------------------------------------------
-- vw_WKUserWorklogSummary — hours logged per approved user per calendar month
-- -----------------------------------------------------------------------------
CREATE OR REPLACE VIEW vw_WKUserWorklogSummary AS
SELECT
    wkwl.Author,
    wkwl.IsApprovedAssignee,
    DATE_FORMAT(wkwl.WorkDate, '%Y-%m')         AS WorkMonth,
    ROUND(SUM(wkwl.TimeSpentSeconds) / 3600, 2) AS HoursLogged,
    COUNT(DISTINCT wkwl.WKTicketId)              AS DistinctTickets
FROM WKTicketWorkLogs wkwl
WHERE wkwl.WorkDate IS NOT NULL
GROUP BY wkwl.Author, wkwl.IsApprovedAssignee, DATE_FORMAT(wkwl.WorkDate, '%Y-%m')
ORDER BY WorkMonth, wkwl.Author;

-- -----------------------------------------------------------------------------
-- vw_WKUserTicketSummary — ticket counts by user role, status, and issue type
-- Useful for building assignment vs completion breakdown tables.
-- -----------------------------------------------------------------------------
CREATE OR REPLACE VIEW vw_WKUserTicketSummary AS
SELECT
    wka.Assignee,
    wka.SequenceNumber,
    wka.RoleLabel,
    wkt.IssueType,
    wkt.CurrentStatus,
    wkt.Priority,
    COUNT(DISTINCT wkt.WKTicketId)     AS TicketCount,
    COALESCE(SUM(wkt.StoryPoints), 0)  AS TotalStoryPoints
FROM WKTicketAssignments wka
JOIN WKTickets wkt ON wka.WKTicketId = wkt.WKTicketId
WHERE wka.IsApprovedAssignee = 1
GROUP BY
    wka.Assignee, wka.SequenceNumber, wka.RoleLabel,
    wkt.IssueType, wkt.CurrentStatus, wkt.Priority
ORDER BY wka.Assignee, wka.SequenceNumber;
