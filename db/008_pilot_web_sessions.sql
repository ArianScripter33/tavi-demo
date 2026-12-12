ALTER TABLE web_sessions DROP CONSTRAINT web_sessions_status_check;
ALTER TABLE web_sessions ADD CONSTRAINT web_sessions_status_check
    CHECK (status IN ('pending', 'active', 'revoked'));
