-- Optional lightweight preflight condition per schedule (P1-2 follow-up).
-- A schedule without a spec behaves exactly as before.
ALTER TABLE schedules ADD COLUMN preflight_json TEXT;
ALTER TABLE schedules ADD COLUMN preflight_state_json TEXT;
ALTER TABLE schedules ADD COLUMN last_preflight_at TEXT;
