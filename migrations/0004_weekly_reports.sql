CREATE TABLE weekly_staff_reports (
    id BIGSERIAL PRIMARY KEY,
    guild_id BIGINT NOT NULL,
    user_id BIGINT NOT NULL,
    username TEXT NOT NULL,
    display_name TEXT NOT NULL,
    area TEXT NOT NULL CHECK (area IN ('eventos', 'feedback', 'reportes')),
    week_start DATE NOT NULL,
    submitted_at TIMESTAMPTZ NOT NULL,
    payload JSONB NOT NULL,
    UNIQUE (guild_id, user_id, area, week_start)
);
CREATE INDEX weekly_staff_reports_period ON weekly_staff_reports (guild_id, week_start);

CREATE TABLE weekly_report_schedule (
    guild_id BIGINT PRIMARY KEY,
    next_due TIMESTAMPTZ NOT NULL
);

CREATE TABLE weekly_report_deliveries (
    guild_id BIGINT NOT NULL,
    due_at TIMESTAMPTZ NOT NULL,
    attempted_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    message_id BIGINT,
    PRIMARY KEY (guild_id, due_at)
);
