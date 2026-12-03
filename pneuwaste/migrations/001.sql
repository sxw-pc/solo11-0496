CREATE TABLE events (
    seq INTEGER PRIMARY KEY,
    id TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL,
    object_id TEXT NOT NULL,
    generation INTEGER NOT NULL,
    occurred_at TEXT NOT NULL,
    digest TEXT NOT NULL,
    rule INTEGER NOT NULL,
    payload TEXT NOT NULL,
    receipt TEXT NOT NULL
);
CREATE TRIGGER events_no_update BEFORE UPDATE ON events BEGIN
    SELECT RAISE(ABORT, '事件不可修改');
END;
CREATE TRIGGER events_no_delete BEFORE DELETE ON events BEGIN
    SELECT RAISE(ABORT, '事件不可删除');
END;
CREATE TABLE objects (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    version INTEGER NOT NULL CHECK(version > 0),
    data TEXT NOT NULL,
    evidence TEXT NOT NULL REFERENCES events(id) DEFERRABLE INITIALLY DEFERRED
);
CREATE INDEX objects_evidence ON objects(evidence);
CREATE TABLE holdings (
    id TEXT PRIMARY KEY,
    batch TEXT NOT NULL REFERENCES objects(id),
    place TEXT NOT NULL,
    grams INTEGER NOT NULL CHECK(grams >= 0),
    liters INTEGER NOT NULL CHECK(liters >= 0),
    state TEXT NOT NULL,
    cycle TEXT REFERENCES objects(id),
    scope TEXT,
    parent TEXT REFERENCES holdings(id),
    compact TEXT REFERENCES objects(id),
    evidence TEXT NOT NULL REFERENCES events(id) DEFERRABLE INITIALLY DEFERRED,
    CHECK(grams > 0 OR liters = 0)
);
CREATE INDEX holdings_place ON holdings(place);
CREATE INDEX holdings_batch ON holdings(batch);
CREATE INDEX holdings_cycle ON holdings(cycle);
CREATE TABLE movements (
    seq INTEGER PRIMARY KEY,
    event TEXT NOT NULL REFERENCES events(id) DEFERRABLE INITIALLY DEFERRED,
    batch TEXT NOT NULL REFERENCES objects(id),
    share TEXT NOT NULL REFERENCES holdings(id),
    place TEXT NOT NULL,
    grams INTEGER NOT NULL,
    liters INTEGER NOT NULL
);
CREATE TABLE locks (
    resource TEXT PRIMARY KEY,
    cycle TEXT NOT NULL REFERENCES objects(id)
);
CREATE TABLE reservations (
    cycle TEXT PRIMARY KEY REFERENCES objects(id),
    stage TEXT NOT NULL REFERENCES objects(id),
    liters INTEGER NOT NULL CHECK(liters >= 0)
);
CREATE TABLE assessment_targets (
    order_id TEXT NOT NULL REFERENCES objects(id),
    share TEXT NOT NULL,
    target TEXT NOT NULL REFERENCES objects(id),
    PRIMARY KEY (order_id, share, target)
);
CREATE TABLE assessment_steps (
    seq INTEGER PRIMARY KEY,
    order_id TEXT NOT NULL REFERENCES objects(id),
    ordinal INTEGER NOT NULL,
    share TEXT NOT NULL,
    source TEXT NOT NULL,
    target TEXT NOT NULL REFERENCES objects(id),
    grams INTEGER NOT NULL CHECK(grams >= 0),
    liters INTEGER NOT NULL CHECK(liters >= 0),
    done_event TEXT REFERENCES events(id),
    UNIQUE (order_id, ordinal)
);
