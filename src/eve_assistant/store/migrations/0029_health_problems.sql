-- What is wrong now with the tool, or with EVE's servers (design 4.7). It is
-- kept here so that a restart neither repeats a message nor forgets one that
-- is owed. One row per problem, deleted once it's over: this is the present,
-- and sent_alerts (append-only) is the record of what was sent.
CREATE TABLE health_problems (
    key         TEXT PRIMARY KEY,   -- outage, login:<character>, data:<character>:<kind>, app:<what>
    kind        TEXT NOT NULL CHECK (kind IN ('outage', 'recovered', 'login', 'data', 'app')),
    what        TEXT NOT NULL,      -- in words
    characters  TEXT NOT NULL,      -- JSON: names of the characters affected
    causes      TEXT NOT NULL,      -- JSON: e.g. ["esi:503", "login:504"]
    since       TEXT NOT NULL,      -- its first failure
    last_failed TEXT NOT NULL,
    tries       INTEGER NOT NULL,   -- failures in a row
    reported_at TEXT                -- when its message was sent, if it was
);
