-- =============================================================================
-- AgileDeliveryMetrics — Seed Data
-- Run after: 01_create_schema.sql
-- =============================================================================

-- Client IDs must match the values in config/config.ini [clients]
INSERT INTO Clients (ClientId, ClientKey, ClientName) VALUES
    (1, 'Adroitent', 'Adroitent'),
    (2, 'WK',        'Wolters Kluwer'),
    (3, 'LDI',       'Learners Digest'),
    (5, 'TP',        'TradePending');
