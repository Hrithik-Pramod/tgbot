-- ===========================================================================
-- An introducer can be paused, and trades opened while they are get nothing.
--
--   docker compose exec -T db psql -U settlement -d settlement \
--     -v ON_ERROR_STOP=1 -f - < deploy/migrate-021-introducer-pause.sql
--
-- THE REQUEST (Bridge, 29-30 November 2026)
--
--     im looking for a pause but on recording on the introducer side, so
--     they do not receive the comms or notification on chosen trades
--     ideally system runs same but on the trade thats happened during the
--     pause, this is not recorded to them
--
--     does the introducer simply not see it and not get paid for it, so the
--     full margin stays with you? - yes
--
-- TWO COLUMNS, AND WHY THEY ARE ON DIFFERENT TABLES
--
--   parties.introducer_paused_at   the switch. NULL is running.
--   trades.introducer_excluded     what that switch decided, per trade.
--
--   The second is not derivable from the first, and that is the whole
--   design. Asking "is this introducer paused?" when the commission report
--   runs would mean resuming them retroactively reveals every trade that
--   was hidden, and re-earns commission on deals already settled without it.
--   A figure that changes after it has been paid is worse than a wrong one.
--
--   So the pause is read ONCE, when the order opens, and the answer is
--   stamped on the order. Resuming changes what happens next and nothing
--   that has already happened.
--
-- THE MONEY IS CLOSED THE SAME WAY, THROUGH buy_rate
--
--   An excluded trade is opened with buy_rate = supply_rate. core.money's
--   split_three_ways then yields an introducer share of exactly zero and
--   hands the whole difference to the desk — which is what the two rates
--   meant before the introducer feature existed.
--
--   Not a special case in the arithmetic, deliberately. One division
--   serves both, so an excluded trade cannot drift from an ordinary one,
--   and a second deposit merging into it later is priced from the trade's
--   own stored rates and stays excluded without anybody remembering to
--   check.
--
-- WHAT IT DOES NOT TOUCH
--
--   Trades already open when the pause goes on. They were struck with the
--   introducer in them and they settle that way. Only orders opened after
--   the pause are excluded, the same rule the vendor split follows.
-- ===========================================================================

BEGIN;

ALTER TABLE parties
    ADD COLUMN IF NOT EXISTS introducer_paused_at TIMESTAMPTZ;

-- Only an introducer can be paused. A paused vendor or client would read as
-- something this column does not do, and somebody would eventually set it
-- expecting the group to go quiet.
ALTER TABLE parties
    DROP CONSTRAINT IF EXISTS parties_pause_is_for_introducers;
ALTER TABLE parties
    ADD CONSTRAINT parties_pause_is_for_introducers
    CHECK (introducer_paused_at IS NULL OR role = 'introducer');

ALTER TABLE trades
    ADD COLUMN IF NOT EXISTS introducer_excluded BOOLEAN NOT NULL DEFAULT FALSE;

-- An excluded trade must carry no commission. The two are set together when
-- the order opens; this is what stops them being set apart later.
ALTER TABLE trades
    DROP CONSTRAINT IF EXISTS trades_excluded_pays_no_commission;
ALTER TABLE trades
    ADD CONSTRAINT trades_excluded_pays_no_commission
    CHECK (NOT introducer_excluded OR COALESCE(introducer_usdt, 0) = 0);

-- The introducer's screens filter on it on every read.
CREATE INDEX IF NOT EXISTS trades_introducer_visible
    ON trades (supplier_id, opened_at)
    WHERE NOT introducer_excluded;

COMMIT;

\echo
SELECT label, role,
       introducer_paused_at AT TIME ZONE 'Asia/Kolkata' AS paused_ist
  FROM parties WHERE role = 'introducer' ORDER BY id;

SELECT count(*) FILTER (WHERE introducer_excluded) AS excluded_trades,
       count(*)                                    AS trades_total
  FROM trades;
\echo
