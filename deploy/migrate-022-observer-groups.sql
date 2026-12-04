-- ===========================================================================
-- A vendor's collections, visible to people who may see nothing else.
--
--   docker compose exec -T db psql -U settlement -d settlement \
--     -v ON_ERROR_STOP=1 -f - < deploy/migrate-022-observer-groups.sql
--
-- THE REQUEST (Bridge, 3 December 2026)
--
--     can we set up a group that only allows them to see notifications of
--     UTRS and when completed these are created under vendor group, so run
--     offs
--
-- WHO THEY ARE
--
--   The people running a vendor's collections. They need to see the rupees
--   arriving and nothing else — not what the deal is worth, not what is
--   still outstanding, not a rate, not a USDT figure, not who the client is.
--
-- WHY THE BOUNDARY IS THE POINT
--
--   Outstanding and expected are the two figures that give away the size of
--   the deal, and the size of the deal plus the UTRs is most of the vendor's
--   position. On 11 September 2026 a list that named "Supplier A — ..." told
--   a counterparty the shape of the book, and every disclosure rule in this
--   project dates from that.
--
--   So the role exists to be given LESS than a supplier, not a supplier with
--   some screens hidden. A reader whose permissions are "the vendor's, minus
--   things" drifts back towards the vendor's as features are added.
--
-- ONE OBSERVER GROUP PER VENDOR
--
--   observes_supplier_id points at the vendor whose collections they watch.
--   On the observer, not the vendor, so one vendor may later have more than
--   one such group without changing anything, and a vendor with none is the
--   ordinary case rather than a null to interpret.
--
-- WHY A FIFTH BOT AND NOT A FLAG ON THE FOURTH
--
--   bot/auth.py gives each bot exactly one role and refuses every chat
--   registered as anything else. That refusal is a fact of the wiring, not a
--   check somebody has to remember in a handler. Serving two roles from one
--   bot would move the boundary into the handlers, where a missed branch is
--   a reader with a vendor's powers.
--
--   The cost is another handle to add to the right group, and four bots have
--   already caused three silent dead groups this week. That is paid for
--   separately: every bot now says which bot a group needs instead of going
--   quiet. See bot/auth.py.
-- ===========================================================================

BEGIN;

-- Postgres will not add an enum value inside a transaction that then uses
-- it, so this migration only adds the value and the column. Nothing here
-- inserts an observer.
ALTER TYPE party_role ADD VALUE IF NOT EXISTS 'observer';

COMMIT;

BEGIN;

ALTER TABLE parties
    ADD COLUMN IF NOT EXISTS observes_supplier_id BIGINT REFERENCES parties(id);

-- Only an observer watches. The mirror half — that an observer always
-- watches somebody — cannot live here: add_party inserts the row and the
-- column is set immediately after, so an all-at-once rule would make an
-- observer impossible to create, and Postgres cannot defer a CHECK.
--
-- It fails closed. Every query behind the role joins ON
-- observes_supplier_id, so a row without one sees nothing at all.
ALTER TABLE parties
    DROP CONSTRAINT IF EXISTS parties_observer_shape;
ALTER TABLE parties
    ADD CONSTRAINT parties_observer_shape
    CHECK (observes_supplier_id IS NULL OR role = 'observer');

CREATE INDEX IF NOT EXISTS parties_observes_supplier
    ON parties (observes_supplier_id)
    WHERE observes_supplier_id IS NOT NULL;

-- The other half, which a CHECK cannot do because it cannot see another
-- row: the party being watched must actually BE a supplier.
--
-- Without it an observer could be pointed at the client, or at the Bridge,
-- and would then be sent collections belonging to whoever that was. The
-- introducer column needed exactly this and for exactly this reason — see
-- migrate-017.
CREATE OR REPLACE FUNCTION observed_must_be_a_supplier()
RETURNS trigger AS $$
DECLARE
    watched_role party_role;
BEGIN
    IF NEW.observes_supplier_id IS NULL THEN
        RETURN NEW;
    END IF;
    IF NEW.observes_supplier_id = NEW.id THEN
        RAISE EXCEPTION 'a group cannot observe itself';
    END IF;
    SELECT role INTO watched_role
      FROM parties WHERE id = NEW.observes_supplier_id;
    IF watched_role IS DISTINCT FROM 'supplier' THEN
        RAISE EXCEPTION 'party % is %, not a supplier',
            NEW.observes_supplier_id, watched_role;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS parties_observed_is_a_supplier ON parties;
CREATE TRIGGER parties_observed_is_a_supplier
    BEFORE INSERT OR UPDATE OF observes_supplier_id ON parties
    FOR EACH ROW EXECUTE FUNCTION observed_must_be_a_supplier();

-- WHAT HAS BEEN TOLD, AND WHAT HAS NOT.
--
-- A payment reaches the ledger from six different places — the client's
-- group, the shared-account branch, /correct, the Bridge's own entry, and
-- two more. Pushing from each of them means every future author has to
-- remember, which is the mistake _close_covered_trades was written to end:
--
--     So the claim stops depending on every author remembering. The sweep
--     asks the same question of every open trade, once a cycle.
--
-- So the monitor sweeps for anything not yet sent, and these two columns
-- are what "not yet sent" means. NULL is outstanding.
--
-- They also make the push survive a restart. A notification sent from the
-- recording path and lost to a crash is gone; one the sweep has not
-- stamped is simply still waiting.
ALTER TABLE payments
    ADD COLUMN IF NOT EXISTS observed_at TIMESTAMPTZ;

ALTER TABLE trades
    ADD COLUMN IF NOT EXISTS observer_closed_at TIMESTAMPTZ;

CREATE INDEX IF NOT EXISTS payments_unobserved
    ON payments (trade_id) WHERE observed_at IS NULL;

CREATE INDEX IF NOT EXISTS trades_unobserved_completion
    ON trades (supplier_id) WHERE observer_closed_at IS NULL;

COMMIT;

-- EVERYTHING THAT EXISTS NOW IS ALREADY TOLD.
--
-- Separately, and after the commit above, so it cannot half apply.
--
-- Without this the first sweep would replay months of payments into a group
-- that has just been created — two thousand of them on this desk. The run-
-- offs are being given a live feed, not a history, and the history is not
-- theirs to read anyway.
UPDATE payments SET observed_at = now() WHERE observed_at IS NULL;
UPDATE trades   SET observer_closed_at = now()
 WHERE observer_closed_at IS NULL AND status = 'completed';

\echo
SELECT unnest(enum_range(NULL::party_role)) AS roles;

SELECT o.label AS observer, s.label AS watches
  FROM parties o LEFT JOIN parties s ON s.id = o.observes_supplier_id
 WHERE o.role = 'observer' ORDER BY o.label;
\echo
\echo 'Nothing is registered yet. Use /addobserver in the control group.'
\echo
