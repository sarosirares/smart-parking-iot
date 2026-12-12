CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    username TEXT COLLATE NOCASE NOT NULL UNIQUE CHECK (length(trim(username)) > 0),
    email TEXT COLLATE NOCASE NOT NULL UNIQUE CHECK (length(trim(email)) > 0),
    password_hash TEXT NOT NULL CHECK (length(trim(password_hash)) > 0),
    role TEXT NOT NULL DEFAULT 'user' CHECK (role IN ('user', 'admin')),
    created_at INTEGER NOT NULL CHECK (typeof(created_at) = 'integer')
);

CREATE TABLE IF NOT EXISTS vehicles (
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON UPDATE RESTRICT ON DELETE RESTRICT,
    license_plate TEXT NOT NULL CHECK (
        length(license_plate) > 0
        AND instr(license_plate, char(0)) = 0
        AND license_plate NOT GLOB '*[^A-Z0-9]*'
    ),
    created_at INTEGER NOT NULL CHECK (typeof(created_at) = 'integer'),
    is_archived INTEGER NOT NULL DEFAULT 0 CHECK (is_archived IN (0, 1)),
    UNIQUE (user_id, license_plate),
    UNIQUE (id, user_id)
);

CREATE TABLE IF NOT EXISTS parking_spots (
    id INTEGER PRIMARY KEY,
    spot_number TEXT NOT NULL UNIQUE CHECK (length(trim(spot_number)) > 0),
    is_occupied INTEGER,
    updated_at INTEGER,
    -- CHECK accepts NULL, so explicitly require both fields for a known reading.
    CHECK (
        (is_occupied IS NULL AND updated_at IS NULL)
        OR (
            is_occupied IS NOT NULL AND updated_at IS NOT NULL
            AND typeof(is_occupied) = 'integer' AND is_occupied IN (0, 1)
            AND typeof(updated_at) = 'integer'
        )
    )
);

CREATE TABLE IF NOT EXISTS reservations (
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL,
    vehicle_id INTEGER NOT NULL,
    spot_id INTEGER NOT NULL REFERENCES parking_spots(id) ON UPDATE RESTRICT ON DELETE RESTRICT,
    created_at INTEGER NOT NULL CHECK (typeof(created_at) = 'integer'),
    expires_at INTEGER NOT NULL CHECK (typeof(expires_at) = 'integer' AND expires_at > created_at),
    status TEXT NOT NULL CHECK (status IN ('active', 'used', 'expired', 'cancelled')),
    FOREIGN KEY (vehicle_id, user_id)
        REFERENCES vehicles(id, user_id) ON UPDATE RESTRICT ON DELETE RESTRICT,
    UNIQUE (id, user_id, vehicle_id, spot_id)
);

CREATE TABLE IF NOT EXISTS parking_sessions (
    id INTEGER PRIMARY KEY,
    user_id INTEGER,
    vehicle_id INTEGER,
    license_plate TEXT NOT NULL CHECK (
        instr(license_plate, char(0)) = 0 AND (
            license_plate GLOB '[A-Z][A-Z][0-9][0-9][A-Z][A-Z][A-Z]'
            OR license_plate GLOB 'B[0-9][0-9][A-Z][A-Z][A-Z]'
            OR license_plate GLOB 'B[0-9][0-9][0-9][A-Z][A-Z][A-Z]'
        )
    ),
    spot_id INTEGER NOT NULL REFERENCES parking_spots(id) ON UPDATE RESTRICT ON DELETE RESTRICT,
    reservation_id INTEGER UNIQUE,
    entry_time INTEGER NOT NULL CHECK (typeof(entry_time) = 'integer'),
    exit_time INTEGER,
    status TEXT NOT NULL CHECK (status IN ('active', 'paid', 'completed')),
    CHECK (
        (status IN ('active', 'paid') AND exit_time IS NULL)
        OR (status = 'completed' AND typeof(exit_time) = 'integer' AND exit_time >= entry_time)
    ),
    CHECK (
        (user_id IS NULL AND vehicle_id IS NULL AND reservation_id IS NULL)
        OR (user_id IS NOT NULL AND vehicle_id IS NOT NULL)
    ),
    FOREIGN KEY (vehicle_id, user_id, license_plate)
        REFERENCES vehicles(id, user_id, license_plate) ON UPDATE RESTRICT ON DELETE RESTRICT,
    -- A linked reservation must match the session's account, vehicle and spot.
    FOREIGN KEY (reservation_id, user_id, vehicle_id, spot_id)
        REFERENCES reservations(id, user_id, vehicle_id, spot_id)
        ON UPDATE RESTRICT ON DELETE RESTRICT
);

CREATE TABLE IF NOT EXISTS payments (
    id INTEGER PRIMARY KEY,
    session_id INTEGER NOT NULL REFERENCES parking_sessions(id) ON UPDATE RESTRICT ON DELETE RESTRICT,
    amount INTEGER NOT NULL CHECK (typeof(amount) = 'integer' AND amount >= 0),
    paid_at INTEGER NOT NULL CHECK (typeof(paid_at) = 'integer'),
    valid_until INTEGER NOT NULL CHECK (typeof(valid_until) = 'integer' AND valid_until >= paid_at)
);

CREATE UNIQUE INDEX IF NOT EXISTS one_active_reservation_per_spot
    ON reservations(spot_id) WHERE status = 'active';

CREATE UNIQUE INDEX IF NOT EXISTS one_unfinished_session_per_spot
    ON parking_sessions(spot_id) WHERE status IN ('active', 'paid');

-- A trigger also installs the format rule on databases with the original vehicles table.
CREATE TRIGGER IF NOT EXISTS vehicles_check_plate_format
BEFORE INSERT ON vehicles
WHEN instr(NEW.license_plate, char(0)) <> 0 OR NOT (
    NEW.license_plate GLOB '[A-Z][A-Z][0-9][0-9][A-Z][A-Z][A-Z]'
    OR NEW.license_plate GLOB 'B[0-9][0-9][A-Z][A-Z][A-Z]'
    OR NEW.license_plate GLOB 'B[0-9][0-9][0-9][A-Z][A-Z][A-Z]'
)
BEGIN
    SELECT RAISE(ABORT, 'Invalid Romanian license plate format');
END;

-- A saved plate and its account identify the vehicle in current and historical rows.
CREATE TRIGGER IF NOT EXISTS preserve_vehicle_identity
BEFORE UPDATE OF user_id, license_plate ON vehicles
WHEN NEW.user_id IS NOT OLD.user_id
    OR NEW.license_plate COLLATE BINARY IS NOT OLD.license_plate
BEGIN
    SELECT RAISE(ABORT, 'Vehicle account and license plate are immutable');
END;

-- Resolve the normalized plate through vehicles so claims also conflict across accounts.
CREATE TRIGGER IF NOT EXISTS reservations_check_allocation_on_insert
BEFORE INSERT ON reservations
WHEN NEW.status = 'active'
BEGIN
    SELECT RAISE(ABORT, 'License plate already has an active reservation')
    WHERE EXISTS (
        SELECT 1
        FROM reservations AS claim
        JOIN vehicles AS existing_vehicle ON existing_vehicle.id = claim.vehicle_id
        JOIN vehicles AS new_vehicle ON new_vehicle.id = NEW.vehicle_id
        WHERE claim.status = 'active'
          AND existing_vehicle.license_plate = new_vehicle.license_plate
    );

    SELECT RAISE(ABORT, 'Spot or license plate already has an unfinished parking session')
    WHERE EXISTS (
        SELECT 1
        FROM parking_sessions AS claim
        JOIN vehicles AS new_vehicle ON new_vehicle.id = NEW.vehicle_id
        WHERE claim.status IN ('active', 'paid')
          AND (claim.spot_id = NEW.spot_id OR claim.license_plate = new_vehicle.license_plate)
    );

    SELECT RAISE(ABORT, 'Spot or license plate already has a live entry authorization')
    WHERE EXISTS (
        SELECT 1 FROM entry_authorizations AS a JOIN vehicles AS v ON v.id = NEW.vehicle_id
        WHERE a.closed_at IS NULL AND a.expires_at > unixepoch()
          AND (a.spot_id = NEW.spot_id OR a.license_plate = v.license_plate)
    );
END;

CREATE TRIGGER IF NOT EXISTS reservations_check_allocation_on_update
BEFORE UPDATE ON reservations
WHEN NEW.status = 'active'
BEGIN
    SELECT RAISE(ABORT, 'License plate already has an active reservation')
    WHERE EXISTS (
        SELECT 1
        FROM reservations AS claim
        JOIN vehicles AS existing_vehicle ON existing_vehicle.id = claim.vehicle_id
        JOIN vehicles AS new_vehicle ON new_vehicle.id = NEW.vehicle_id
        WHERE claim.status = 'active'
          AND claim.id <> OLD.id
          AND existing_vehicle.license_plate = new_vehicle.license_plate
    );

    SELECT RAISE(ABORT, 'Spot or license plate already has an unfinished parking session')
    WHERE EXISTS (
        SELECT 1
        FROM parking_sessions AS claim
        JOIN vehicles AS new_vehicle ON new_vehicle.id = NEW.vehicle_id
        WHERE claim.status IN ('active', 'paid')
          AND (claim.spot_id = NEW.spot_id OR claim.license_plate = new_vehicle.license_plate)
    );

    SELECT RAISE(ABORT, 'Spot or license plate already has a live entry authorization')
    WHERE EXISTS (
        SELECT 1 FROM entry_authorizations AS a JOIN vehicles AS v ON v.id = NEW.vehicle_id
        WHERE a.closed_at IS NULL AND a.expires_at > unixepoch() AND a.reservation_id IS NOT NEW.id
          AND (a.spot_id = NEW.spot_id OR a.license_plate = v.license_plate)
    );
END;

CREATE TRIGGER IF NOT EXISTS parking_sessions_check_allocation_on_insert
BEFORE INSERT ON parking_sessions
WHEN NEW.status IN ('active', 'paid')
BEGIN
    SELECT RAISE(ABORT, 'Spot or license plate already has an active reservation')
    WHERE EXISTS (
        SELECT 1
        FROM reservations AS claim
        JOIN vehicles AS v ON v.id = claim.vehicle_id
        WHERE claim.status = 'active'
          AND (claim.spot_id = NEW.spot_id OR v.license_plate = NEW.license_plate)
    );

    SELECT RAISE(ABORT, 'Spot or license plate already has a live entry authorization')
    WHERE EXISTS (
        SELECT 1 FROM entry_authorizations AS a WHERE a.closed_at IS NULL AND a.expires_at > unixepoch()
          AND (a.spot_id = NEW.spot_id OR a.license_plate = NEW.license_plate)
    );
END;

CREATE TRIGGER IF NOT EXISTS parking_sessions_check_allocation_on_update
BEFORE UPDATE ON parking_sessions
WHEN NEW.status IN ('active', 'paid')
BEGIN
    SELECT RAISE(ABORT, 'Spot or license plate already has an active reservation')
    WHERE EXISTS (
        SELECT 1
        FROM reservations AS claim
        JOIN vehicles AS v ON v.id = claim.vehicle_id
        WHERE claim.status = 'active'
          AND (claim.spot_id = NEW.spot_id OR v.license_plate = NEW.license_plate)
    );

    SELECT RAISE(ABORT, 'Spot or license plate already has a live entry authorization')
    WHERE EXISTS (
        SELECT 1 FROM entry_authorizations AS a WHERE a.closed_at IS NULL AND a.expires_at > unixepoch()
          AND (a.spot_id = NEW.spot_id OR a.license_plate = NEW.license_plate)
    );
END;

-- A session can link to a reservation only after it has been consumed.
CREATE TRIGGER IF NOT EXISTS parking_sessions_check_reservation_on_insert
BEFORE INSERT ON parking_sessions
WHEN NEW.reservation_id IS NOT NULL AND NOT EXISTS (
    SELECT 1 FROM reservations
    WHERE id = NEW.reservation_id AND status = 'used'
      AND created_at <= NEW.entry_time AND NEW.entry_time < expires_at
)
BEGIN
    SELECT RAISE(ABORT, 'Linked reservation must be used and cover the entry time');
END;

CREATE TRIGGER IF NOT EXISTS parking_sessions_check_reservation_on_update
BEFORE UPDATE ON parking_sessions
WHEN NEW.reservation_id IS NOT NULL AND NOT EXISTS (
    SELECT 1 FROM reservations
    WHERE id = NEW.reservation_id AND status = 'used'
      AND created_at <= NEW.entry_time AND NEW.entry_time < expires_at
)
BEGIN
    SELECT RAISE(ABORT, 'Linked reservation must be used and cover the entry time');
END;

CREATE TRIGGER IF NOT EXISTS reservations_preserve_linked_entry
BEFORE UPDATE OF status, created_at, expires_at ON reservations
WHEN EXISTS (
    SELECT 1 FROM parking_sessions
    WHERE reservation_id = OLD.id
      AND (NEW.status <> 'used' OR entry_time < NEW.created_at OR entry_time >= NEW.expires_at)
)
BEGIN
    SELECT RAISE(ABORT, 'Reservation update would invalidate a linked session');
END;

-- Vehicle archive guards. Expiry is exclusive: expires_at = now is already expired.
CREATE TRIGGER IF NOT EXISTS vehicles_guard_archiving
BEFORE UPDATE OF is_archived ON vehicles
WHEN OLD.is_archived = 0 AND NEW.is_archived = 1 AND (
    EXISTS (
        SELECT 1 FROM reservations
        WHERE vehicle_id = OLD.id AND status = 'active' AND expires_at > unixepoch()
    )
    OR EXISTS (
        SELECT 1 FROM parking_sessions
        WHERE vehicle_id = OLD.id AND status IN ('active', 'paid')
    )
)
BEGIN
    SELECT RAISE(ABORT, 'Vehicle has a current allocation');
END;

CREATE TRIGGER IF NOT EXISTS reservations_guard_archived_vehicle_on_insert
BEFORE INSERT ON reservations
WHEN NEW.status = 'active' AND NEW.expires_at > unixepoch()
    AND EXISTS (SELECT 1 FROM vehicles WHERE id = NEW.vehicle_id AND is_archived = 1)
BEGIN
    SELECT RAISE(ABORT, 'Archived vehicle cannot receive an allocation');
END;

CREATE TRIGGER IF NOT EXISTS reservations_guard_archived_vehicle_on_update
BEFORE UPDATE OF vehicle_id, status, expires_at ON reservations
WHEN NEW.status = 'active' AND NEW.expires_at > unixepoch()
    AND EXISTS (SELECT 1 FROM vehicles WHERE id = NEW.vehicle_id AND is_archived = 1)
BEGIN
    SELECT RAISE(ABORT, 'Archived vehicle cannot receive an allocation');
END;

CREATE TRIGGER IF NOT EXISTS parking_sessions_guard_archived_vehicle_on_insert
BEFORE INSERT ON parking_sessions
WHEN NEW.status IN ('active', 'paid')
    AND EXISTS (SELECT 1 FROM vehicles WHERE id = NEW.vehicle_id AND is_archived = 1)
BEGIN
    SELECT RAISE(ABORT, 'Archived vehicle cannot receive an allocation');
END;

CREATE TRIGGER IF NOT EXISTS parking_sessions_guard_archived_vehicle_on_update
BEFORE UPDATE OF vehicle_id, status ON parking_sessions
WHEN NEW.status IN ('active', 'paid')
    AND EXISTS (SELECT 1 FROM vehicles WHERE id = NEW.vehicle_id AND is_archived = 1)
BEGIN
    SELECT RAISE(ABORT, 'Archived vehicle cannot receive an allocation');
END;

-- Session plate identity and entry authorization holds.
CREATE UNIQUE INDEX IF NOT EXISTS vehicles_session_identity
    ON vehicles(id, user_id, license_plate);

CREATE UNIQUE INDEX IF NOT EXISTS one_unfinished_session_per_plate
    ON parking_sessions(license_plate) WHERE status IN ('active', 'paid');

CREATE TABLE IF NOT EXISTS entry_authorizations (
    id TEXT NOT NULL PRIMARY KEY,
    license_plate TEXT NOT NULL CHECK (
        instr(license_plate, char(0)) = 0 AND (
            license_plate GLOB '[A-Z][A-Z][0-9][0-9][A-Z][A-Z][A-Z]'
            OR license_plate GLOB 'B[0-9][0-9][A-Z][A-Z][A-Z]'
            OR license_plate GLOB 'B[0-9][0-9][0-9][A-Z][A-Z][A-Z]'
        )
    ),
    spot_id INTEGER NOT NULL REFERENCES parking_spots(id) ON UPDATE RESTRICT ON DELETE RESTRICT,
    reservation_id INTEGER REFERENCES reservations(id) ON UPDATE RESTRICT ON DELETE RESTRICT,
    issued_at INTEGER NOT NULL CHECK (typeof(issued_at) = 'integer'),
    expires_at INTEGER NOT NULL CHECK (typeof(expires_at) = 'integer' AND expires_at > issued_at),
    closed_at INTEGER CHECK (closed_at IS NULL OR (typeof(closed_at) = 'integer' AND closed_at >= issued_at)),
    session_id INTEGER UNIQUE REFERENCES parking_sessions(id) ON UPDATE RESTRICT ON DELETE RESTRICT,
    CHECK (session_id IS NULL OR closed_at IS NOT NULL)
);

-- Expired holds are closed before issuing a new one. Reads use expires_at directly.
CREATE UNIQUE INDEX IF NOT EXISTS one_open_authorization_per_plate
    ON entry_authorizations(license_plate) WHERE closed_at IS NULL;

CREATE UNIQUE INDEX IF NOT EXISTS one_open_authorization_per_spot
    ON entry_authorizations(spot_id) WHERE closed_at IS NULL;

CREATE TRIGGER IF NOT EXISTS entry_authorizations_check_allocation
BEFORE INSERT ON entry_authorizations
WHEN NEW.closed_at IS NULL
BEGIN
    SELECT RAISE(ABORT, 'Entry authorization needs a confirmed free spot')
    WHERE NOT EXISTS (SELECT 1 FROM parking_spots WHERE id = NEW.spot_id AND is_occupied = 0);

    SELECT RAISE(ABORT, 'Entry authorization does not match a valid reservation')
    WHERE NEW.reservation_id IS NOT NULL AND NOT EXISTS (
        SELECT 1 FROM reservations AS r JOIN vehicles AS v ON v.id = r.vehicle_id
        WHERE r.id = NEW.reservation_id AND r.spot_id = NEW.spot_id AND v.license_plate = NEW.license_plate
          AND r.status = 'active' AND r.created_at <= NEW.issued_at AND r.expires_at >= NEW.expires_at
          AND v.is_archived = 0
    );

    SELECT RAISE(ABORT, 'Spot or license plate already has an allocation')
    WHERE EXISTS (
        SELECT 1 FROM reservations AS r JOIN vehicles AS v ON v.id = r.vehicle_id
        WHERE r.status = 'active' AND r.expires_at > unixepoch()
          AND r.id IS NOT NEW.reservation_id
          AND (r.spot_id = NEW.spot_id OR v.license_plate = NEW.license_plate)
    ) OR EXISTS (
        SELECT 1 FROM parking_sessions AS s WHERE s.status IN ('active', 'paid')
          AND (s.spot_id = NEW.spot_id OR s.license_plate = NEW.license_plate)
    );
END;

CREATE TRIGGER IF NOT EXISTS reservations_protect_live_authorization
BEFORE UPDATE OF id, user_id, vehicle_id, spot_id, status, created_at, expires_at ON reservations
WHEN (NEW.id IS NOT OLD.id OR NEW.user_id IS NOT OLD.user_id OR NEW.vehicle_id IS NOT OLD.vehicle_id
      OR NEW.spot_id IS NOT OLD.spot_id OR NEW.status IS NOT OLD.status
      OR NEW.created_at IS NOT OLD.created_at OR NEW.expires_at IS NOT OLD.expires_at)
    AND EXISTS (
        SELECT 1 FROM entry_authorizations AS a WHERE a.reservation_id = OLD.id
          AND a.closed_at IS NULL AND a.expires_at > unixepoch()
    )
BEGIN
    SELECT RAISE(ABORT, 'Reservation has a live entry authorization');
END;

CREATE TRIGGER IF NOT EXISTS entry_authorizations_preserve_identity
BEFORE UPDATE ON entry_authorizations
WHEN NEW.id IS NOT OLD.id OR NEW.license_plate IS NOT OLD.license_plate OR NEW.spot_id IS NOT OLD.spot_id
    OR NEW.reservation_id IS NOT OLD.reservation_id OR NEW.issued_at IS NOT OLD.issued_at
    OR NEW.expires_at IS NOT OLD.expires_at
    OR (OLD.closed_at IS NOT NULL AND NEW.closed_at IS NOT OLD.closed_at)
    OR (OLD.session_id IS NOT NULL AND NEW.session_id IS NOT OLD.session_id)
    OR (NEW.session_id IS NOT NULL AND NOT EXISTS (
        SELECT 1 FROM parking_sessions AS s WHERE s.id = NEW.session_id AND s.spot_id = NEW.spot_id
          AND s.license_plate = NEW.license_plate AND s.reservation_id IS NEW.reservation_id
          AND NEW.issued_at <= s.entry_time AND s.entry_time < NEW.expires_at
    ))
BEGIN
    SELECT RAISE(ABORT, 'Invalid entry authorization update');
END;

CREATE UNIQUE INDEX IF NOT EXISTS payments_exit_identity ON payments(id, session_id);

CREATE TABLE IF NOT EXISTS exit_authorizations (
    id TEXT NOT NULL PRIMARY KEY,
    session_id INTEGER NOT NULL REFERENCES parking_sessions(id) ON UPDATE RESTRICT ON DELETE RESTRICT,
    payment_id INTEGER NOT NULL,
    issued_at INTEGER NOT NULL CHECK (typeof(issued_at) = 'integer'),
    expires_at INTEGER NOT NULL CHECK (typeof(expires_at) = 'integer' AND expires_at > issued_at),
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'expired', 'confirmed')),
    confirmed_at INTEGER,
    CHECK (
        (status IN ('pending', 'expired') AND confirmed_at IS NULL)
        OR (status = 'confirmed' AND typeof(confirmed_at) = 'integer'
            AND issued_at <= confirmed_at AND confirmed_at < expires_at)
    ),
    FOREIGN KEY (payment_id, session_id) REFERENCES payments(id, session_id)
        ON UPDATE RESTRICT ON DELETE RESTRICT
);

CREATE UNIQUE INDEX IF NOT EXISTS one_pending_exit_per_session
    ON exit_authorizations(session_id) WHERE status = 'pending';

CREATE TABLE IF NOT EXISTS hardware_status (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    worker_online INTEGER NOT NULL DEFAULT 0 CHECK (worker_online IN (0, 1)),
    supervised INTEGER NOT NULL DEFAULT 0 CHECK (supervised IN (0, 1)),
    armed INTEGER NOT NULL DEFAULT 0 CHECK (armed IN (0, 1)),
    mega_connected INTEGER NOT NULL DEFAULT 0 CHECK (mega_connected IN (0, 1)),
    uno_connected INTEGER NOT NULL DEFAULT 0 CHECK (uno_connected IN (0, 1)),
    entry_sensor INTEGER CHECK (entry_sensor IS NULL OR entry_sensor IN (0, 1)),
    entry_phase TEXT NOT NULL DEFAULT 'idle',
    entry_fault TEXT,
    exit_sensor INTEGER CHECK (exit_sensor IS NULL OR exit_sensor IN (0, 1)),
    exit_phase TEXT NOT NULL DEFAULT 'idle',
    exit_fault TEXT,
    last_event TEXT,
    updated_at INTEGER NOT NULL CHECK (typeof(updated_at) = 'integer')
);

CREATE TABLE IF NOT EXISTS hardware_commands (
    id INTEGER PRIMARY KEY,
    command TEXT NOT NULL CHECK (
        command IN (
            'rearm', 'rearm_entry', 'rearm_exit',
            'barrier_open', 'barrier_close',
            'lcd_message', 'submit_plate', 'confirm_passage'
        )
    ),
    payload TEXT,
    requested_by INTEGER REFERENCES users(id) ON UPDATE RESTRICT ON DELETE SET NULL,
    created_at INTEGER NOT NULL CHECK (typeof(created_at) = 'integer'),
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'executed', 'failed', 'expired')),
    result_message TEXT,
    processed_at INTEGER CHECK (
        (status = 'pending' AND processed_at IS NULL)
        OR (status IN ('executed', 'failed', 'expired') AND typeof(processed_at) = 'integer' AND processed_at >= created_at)
    )
);

CREATE INDEX IF NOT EXISTS pending_hardware_commands
    ON hardware_commands(id) WHERE status = 'pending';

INSERT INTO parking_spots (spot_number)
VALUES ('P1'), ('P2'), ('P3'), ('P4')
ON CONFLICT (spot_number) DO NOTHING;
