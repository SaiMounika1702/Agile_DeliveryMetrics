-- =============================================================================
-- AgileDeliveryMetrics — Schema DDL
-- Database: DeliveryMetrics
-- Run order: 01_create_schema.sql → 02_seed_data.sql
-- =============================================================================

-- Drop in reverse FK order
DROP TABLE IF EXISTS JiraSprintCapacity;
DROP TABLE IF EXISTS JiraIssues;
DROP TABLE IF EXISTS JiraSprints;
DROP TABLE IF EXISTS JiraBoards;
DROP TABLE IF EXISTS Clients;

-- -----------------------------------------------------------------------------
-- Clients
-- -----------------------------------------------------------------------------
CREATE TABLE Clients (
    ClientId    INT          NOT NULL PRIMARY KEY AUTO_INCREMENT,
    ClientKey   VARCHAR(20)  NOT NULL UNIQUE,   -- e.g. 'WK', 'TP', 'LDI'
    ClientName  VARCHAR(100) NOT NULL,
    IsActive    TINYINT(1)   NOT NULL DEFAULT 1
);

-- -----------------------------------------------------------------------------
-- JiraBoards
-- -----------------------------------------------------------------------------
CREATE TABLE JiraBoards (
    JiraBoardId  INT          NOT NULL PRIMARY KEY AUTO_INCREMENT,
    ClientId     INT          NOT NULL REFERENCES Clients(ClientId),
    ProjectId    INT,
    ProjectName  VARCHAR(100),
    BoardId      INT,
    BoardName    VARCHAR(100)
);

-- -----------------------------------------------------------------------------
-- JiraSprints
-- -----------------------------------------------------------------------------
CREATE TABLE JiraSprints (
    JiraSprintId  INT          NOT NULL PRIMARY KEY AUTO_INCREMENT,
    JiraBoardId   INT          NOT NULL REFERENCES JiraBoards(JiraBoardId),
    SprintId      VARCHAR(100),
    SprintName    VARCHAR(100),
    SprintState   VARCHAR(50),
    SprintStart   VARCHAR(50),
    SprintEnd     VARCHAR(50)
);

-- -----------------------------------------------------------------------------
-- JiraIssues
-- -----------------------------------------------------------------------------
CREATE TABLE JiraIssues (
    JiraIssueId       INT            NOT NULL PRIMARY KEY AUTO_INCREMENT,
    JiraSprintId      INT            NOT NULL REFERENCES JiraSprints(JiraSprintId),
    IssueKey          VARCHAR(50),
    IssueType         VARCHAR(50),
    IssueSummary      VARCHAR(2000),
    IssueAssignee     VARCHAR(100),
    OriginalAssignee  VARCHAR(100),
    IssueStatus       VARCHAR(50),
    IssueStoryPoints  DECIMAL(5, 2)  DEFAULT 0.0,
    IssuePriority     VARCHAR(50),
    IssueCriticality  VARCHAR(50)
);

-- -----------------------------------------------------------------------------
-- JiraSprintCapacity
-- -----------------------------------------------------------------------------
CREATE TABLE JiraSprintCapacity (
    JiraSprintCapacityId  INT          NOT NULL PRIMARY KEY AUTO_INCREMENT,
    JiraIssueId           INT          NOT NULL REFERENCES JiraIssues(JiraIssueId),
    Assignee              VARCHAR(100),
    HoursBudgeted         DECIMAL(6, 2),
    HoursSpent            DECIMAL(6, 2),
    HoursAvailable        DECIMAL(6, 2),
    FOREIGN KEY (JiraIssueId) REFERENCES JiraIssues(JiraIssueId)
);
