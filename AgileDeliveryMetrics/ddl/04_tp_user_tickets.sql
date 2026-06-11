-- =============================================================================
-- AgileDeliveryMetrics — TradePending User-Centric Ticket Tables
-- Run after: 01_create_schema.sql, 02_seed_data.sql
--
-- Mirrors the WK user-centric model (03_wk_user_tickets.sql) for TP.
-- TP is Atlassian Cloud; assignees are identified by accountId in Jira.
-- =============================================================================

DROP VIEW IF EXISTS vw_TPUserSprintMetrics;
DROP VIEW IF EXISTS vw_TPUserWorklogSummary;
DROP VIEW IF EXISTS vw_TPUserTicketSummary;

DROP TABLE IF EXISTS TPTicketWorkLogs;
DROP TABLE IF EXISTS TPTicketAssignments;
DROP TABLE IF EXISTS TPTicketSprints;
DROP TABLE IF EXISTS TPTickets;
DROP TABLE IF EXISTS TPUsers;

-- -----------------------------------------------------------------------------
-- TPUsers — approved assignees with resolved Jira accountIds
-- Cloud uses accountId (not username) for JQL and API operations.
-- -----------------------------------------------------------------------------
CREATE TABLE TPUsers (
    TPUserId           INT          NOT NULL PRIMARY KEY AUTO_INCREMENT,
    ClientId           INT          NOT NULL,
    AccountId          VARCHAR(255) NOT NULL,
    DisplayName        VARCHAR(255),
    EmailAddress       VARCHAR(255),
    IsApprovedAssignee TINYINT(1)   NOT NULL DEFAULT 1,
    LastSyncedAt       DATETIME,
    UNIQUE KEY uq_tpu_account (ClientId, AccountId),
    INDEX idx_tpu_display (DisplayName)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- -----------------------------------------------------------------------------
-- TPTickets — one row per Jira issue key
-- -----------------------------------------------------------------------------
CREATE TABLE TPTickets (
    TPTicketId        INT            NOT NULL PRIMARY KEY AUTO_INCREMENT,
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
    UNIQUE KEY uq_tpt_key  (IssueKey),
    INDEX idx_tpt_client   (ClientId),
    INDEX idx_tpt_status   (CurrentStatus),
    INDEX idx_tpt_assignee (CurrentAssignee),
    INDEX idx_tpt_updated  (IssueUpdatedAt)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- -----------------------------------------------------------------------------
-- TPTicketSprints — sprint + board membership per ticket
-- -----------------------------------------------------------------------------
CREATE TABLE TPTicketSprints (
    TPTicketSprintId  INT          NOT NULL PRIMARY KEY AUTO_INCREMENT,
    TPTicketId        INT          NOT NULL,
    JiraSprintId      BIGINT,
    SprintName        VARCHAR(200),
    SprintState       VARCHAR(50),
    SprintStartDate   DATE,
    SprintEndDate     DATE,
    BoardId           BIGINT,
    BoardName         VARCHAR(200),
    UNIQUE KEY uq_tpts (TPTicketId, JiraSprintId),
    INDEX idx_tpts_ticket (TPTicketId),
    INDEX idx_tpts_sprint (JiraSprintId),
    INDEX idx_tpts_start  (SprintStartDate),
    INDEX idx_tpts_board  (BoardId),
    CONSTRAINT fk_tpts_ticket FOREIGN KEY (TPTicketId)
        REFERENCES TPTickets(TPTicketId) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- -----------------------------------------------------------------------------
-- TPTicketAssignments — full assignment chain (dev=seq1, QA=seq2, …)
-- -----------------------------------------------------------------------------
CREATE TABLE TPTicketAssignments (
    TPAssignmentId      INT          NOT NULL PRIMARY KEY AUTO_INCREMENT,
    TPTicketId          INT          NOT NULL,
    IssueKey            VARCHAR(50)  NOT NULL,
    Assignee            VARCHAR(255) NOT NULL,
    AssignedAt          DATETIME,
    UnassignedAt        DATETIME,
    SequenceNumber      INT          NOT NULL DEFAULT 1,
    IsApprovedAssignee  TINYINT(1)   NOT NULL DEFAULT 0,
    RoleLabel           VARCHAR(20),
    INDEX idx_tpa_ticket   (TPTicketId),
    INDEX idx_tpa_assignee (Assignee),
    INDEX idx_tpa_approved (IsApprovedAssignee),
    CONSTRAINT fk_tpa_ticket FOREIGN KEY (TPTicketId)
        REFERENCES TPTickets(TPTicketId) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- -----------------------------------------------------------------------------
-- TPTicketWorkLogs — raw worklog entries
-- -----------------------------------------------------------------------------
CREATE TABLE TPTicketWorkLogs (
    TPWorkLogId         INT          NOT NULL PRIMARY KEY AUTO_INCREMENT,
    TPTicketId          INT          NOT NULL,
    IssueKey            VARCHAR(50)  NOT NULL,
    Author              VARCHAR(255) NOT NULL,
    TimeSpentSeconds    INT          DEFAULT 0,
    WorkDate            DATETIME,
    Comment             TEXT,
    JiraWorkLogId       VARCHAR(50),
    IsApprovedAssignee  TINYINT(1)   NOT NULL DEFAULT 0,
    UNIQUE KEY uq_tpwl_jira (TPTicketId, JiraWorkLogId),
    INDEX idx_tpwl_ticket (TPTicketId),
    INDEX idx_tpwl_author (Author),
    INDEX idx_tpwl_date   (WorkDate),
    CONSTRAINT fk_tpwl_ticket FOREIGN KEY (TPTicketId)
        REFERENCES TPTickets(TPTicketId) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- =============================================================================
-- VIEWS
-- =============================================================================

CREATE OR REPLACE VIEW vw_TPUserSprintMetrics AS
SELECT
    tpa.Assignee,
    tpa.RoleLabel,
    tpts.BoardName,
    tpts.SprintName,
    tpts.SprintState,
    tpts.SprintStartDate,
    tpts.SprintEndDate,
    COUNT(DISTINCT tpt.TPTicketId)
        AS TicketsAssigned,
    SUM(CASE WHEN tpt.CurrentStatus IN ('Done','Closed','Resolved','Released') THEN 1 ELSE 0 END)
        AS TicketsCompleted,
    COALESCE(SUM(tpt.StoryPoints), 0)
        AS StoryPointsAssigned,
    COALESCE(SUM(CASE WHEN tpt.CurrentStatus IN ('Done','Closed','Resolved','Released')
                      THEN tpt.StoryPoints ELSE 0 END), 0)
        AS StoryPointsCompleted,
    ROUND(
        CASE WHEN COUNT(DISTINCT tpt.TPTicketId) > 0
             THEN SUM(CASE WHEN tpt.CurrentStatus IN ('Done','Closed','Resolved','Released') THEN 1 ELSE 0 END)
                  / COUNT(DISTINCT tpt.TPTicketId) * 100
             ELSE 0 END, 2
    ) AS TicketCompletionPct,
    ROUND(
        CASE WHEN COALESCE(SUM(tpt.StoryPoints), 0) > 0
             THEN COALESCE(SUM(CASE WHEN tpt.CurrentStatus IN ('Done','Closed','Resolved','Released')
                                    THEN tpt.StoryPoints ELSE 0 END), 0)
                  / SUM(tpt.StoryPoints) * 100
             ELSE 0 END, 2
    ) AS SPCompletionPct,
    CASE
        WHEN COUNT(DISTINCT tpt.TPTicketId) = 0 THEN 'N/A'
        WHEN SUM(CASE WHEN tpt.CurrentStatus IN ('Done','Closed','Resolved','Released') THEN 1 ELSE 0 END)
             / COUNT(DISTINCT tpt.TPTicketId) >= 0.80 THEN 'Green'
        WHEN SUM(CASE WHEN tpt.CurrentStatus IN ('Done','Closed','Resolved','Released') THEN 1 ELSE 0 END)
             / COUNT(DISTINCT tpt.TPTicketId) >= 0.50 THEN 'Amber'
        ELSE 'Red'
    END AS RAGStatus
FROM TPTicketAssignments tpa
JOIN TPTickets      tpt  ON tpa.TPTicketId = tpt.TPTicketId
JOIN TPTicketSprints tpts ON tpt.TPTicketId = tpts.TPTicketId
WHERE tpa.IsApprovedAssignee = 1
  AND tpts.SprintStartDate IS NOT NULL
GROUP BY
    tpa.Assignee, tpa.RoleLabel,
    tpts.BoardName, tpts.SprintName, tpts.SprintState,
    tpts.SprintStartDate, tpts.SprintEndDate
ORDER BY tpts.SprintStartDate, tpa.Assignee;

CREATE OR REPLACE VIEW vw_TPUserWorklogSummary AS
SELECT
    tpwl.Author,
    tpwl.IsApprovedAssignee,
    DATE_FORMAT(tpwl.WorkDate, '%Y-%m')         AS WorkMonth,
    ROUND(SUM(tpwl.TimeSpentSeconds) / 3600, 2) AS HoursLogged,
    COUNT(DISTINCT tpwl.TPTicketId)              AS DistinctTickets
FROM TPTicketWorkLogs tpwl
WHERE tpwl.WorkDate IS NOT NULL
GROUP BY tpwl.Author, tpwl.IsApprovedAssignee, DATE_FORMAT(tpwl.WorkDate, '%Y-%m')
ORDER BY WorkMonth, tpwl.Author;

CREATE OR REPLACE VIEW vw_TPUserTicketSummary AS
SELECT
    tpa.Assignee,
    tpa.SequenceNumber,
    tpa.RoleLabel,
    tpt.IssueType,
    tpt.CurrentStatus,
    tpt.Priority,
    COUNT(DISTINCT tpt.TPTicketId)    AS TicketCount,
    COALESCE(SUM(tpt.StoryPoints), 0) AS TotalStoryPoints
FROM TPTicketAssignments tpa
JOIN TPTickets tpt ON tpa.TPTicketId = tpt.TPTicketId
WHERE tpa.IsApprovedAssignee = 1
GROUP BY
    tpa.Assignee, tpa.SequenceNumber, tpa.RoleLabel,
    tpt.IssueType, tpt.CurrentStatus, tpt.Priority
ORDER BY tpa.Assignee, tpa.SequenceNumber;
