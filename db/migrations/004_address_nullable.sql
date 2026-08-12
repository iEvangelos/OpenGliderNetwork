-- 004_address_nullable.sql
--
-- Stop writing ground station callsigns into the hex device address column.
--
-- Receiver and weather beacons (dstcall OGNSDR) carry no device address - they
-- are stations reporting their own position, not aircraft. Because `address`
-- was NOT NULL, the ingester fell back to the station callsign, so values like
-- 'PWOlney' sat alongside 'DDDD77' in a column documented as a hex device id.
-- That was 26,703 rows, 1.5% of a day's capture.
--
-- Three things went wrong as a result:
--   - The device database join (d.device_id = p.address) matches callsigns
--     against hex ids. Harmless today only because no callsign happens to be
--     six hex characters - which is luck, not design.
--   - compress_segmentby = 'address' gives every station its own compression
--     segment, fragmenting chunks for rows that are not aircraft at all.
--   - The column's documented meaning was simply false for those rows.
--
-- Nothing is lost by nulling them: the `name` column already holds the
-- callsign, which is where the fallback was copying it from. `address = name`
-- identifies exactly those rows and no aircraft - verified against real data,
-- where every aircraft address is 6-char hex and never equals its name.

ALTER TABLE aircraft_positions ALTER COLUMN address DROP NOT NULL;

-- Rewrites ~1.5% of rows. Cheap now; do not defer this past the point where
-- chunks start compressing, since updating a compressed chunk is far more
-- expensive than updating an uncompressed one.
UPDATE aircraft_positions SET address = NULL WHERE address = name;

-- Deliberately no CHECK constraint requiring hex. A constraint here could
-- reject an insert if OGN ever emits an address in a shape we did not expect,
-- and the governing rule for this pipeline is that no single beacon may break
-- ingestion. Address shape is a reporting concern, not a storage one - see the
-- non-hex counter in ogn-stats.

COMMENT ON COLUMN aircraft_positions.address IS
    'Hex device id, e.g. DDDD77. NULL for ground station and weather beacons, '
    'which report their own position and have no device address - see name.';
