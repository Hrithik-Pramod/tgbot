-- ============================================================================
-- USDT / INR Settlement Bot - PostgreSQL schema
--
-- Money columns are NUMERIC, never DOUBLE PRECISION. A floating-point column
-- anywhere in this schema would corrupt the ledger silently.
--   - USDT: NUMERIC(20, 6)  stored at chain precision, rounded to 2dp on display
--   - INR:  NUMERIC(20, 2)  values are whole rupees but the scale absorbs
--                           intermediate arithmetic without truncation
--
-- Confirmed decisions referenced by their question number from the
-- requirements clarification document.
-- ============================================================================

BEGIN;

-- ---------------------------------------------------------------- enums

-- 'introducer' added 23 November 2026: the party who brought a vendor in
-- and takes a share of the spread. Same shape as the other three — its own
-- group, its own bot, its own view of the book — so it is a role, not a
-- flag. See migrate-017.
CREATE TYPE party_role AS ENUM ('bridge', 'supplier', 'client',
                               'introducer', 'observer');
CREATE TYPE trade_status AS ENUM ('open', 'awaiting_payment', 'completed', 'cancelled');
CREATE TYPE deposit_status AS ENUM ('detected', 'confirmed', 'unallocated', 'orphaned');


-- ---------------------------------------------------------------- parties
-- D1: parties are added manually by the Bridge.
-- D5: roles are mutually exclusive - enforced by one role column, not a join.
-- D4: `label` is what other parties see ("Supplier A"). `display_name` is
--     internal only and must never appear in a message sent to a counterparty.
--
-- AUTHORISATION MODEL (client decision, 7 Sep 2026):
-- A party is identified by the CHAT its bot sits in, not by individual user
-- ids. Whoever the Bridge adds to a registered group may use that bot as that
-- party. The Bridge controls access by controlling group membership.
--
-- telegram_chat_id is therefore the security boundary and is UNIQUE and NOT
-- NULL. telegram_user_id is retained only as an optional contact reference; it
-- no longer gates anything.

CREATE TABLE parties (
    id              BIGSERIAL PRIMARY KEY,
    role            party_role  NOT NULL,
    label           TEXT        NOT NULL,
    display_name    TEXT,
    telegram_chat_id BIGINT     NOT NULL,
    telegram_user_id BIGINT,
    is_active       BOOLEAN     NOT NULL DEFAULT TRUE,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),

    -- Which introducer brought this vendor in, if any. One per vendor
    -- (Bridge, 23 November 2026), which is why it is a column on the vendor
    -- rather than a table: "one per vendor" becomes a fact of the schema
    -- instead of a rule somebody enforces. Two vendors may still name the
    -- same introducer — not asked for, and free to leave possible.
    introducer_id   BIGINT      REFERENCES parties(id),

    -- The vendor whose collections this group may watch, set on an
    -- OBSERVER row. They see UTRs as they land and a notice when a deal
    -- completes, and nothing else — no USDT, no rate, no margin, no
    -- client, and not what is still outstanding (Bridge, 3 December 2026:
    -- "a group that only allows them to see notifications of UTRS and when
    -- completed ... so run offs").
    --
    -- Held on the observer rather than the vendor so one vendor can have
    -- more than one such group later, and so a vendor with none is simply
    -- a vendor nobody points at. See migrate-022.
    observes_supplier_id BIGINT REFERENCES parties(id),

    -- Set on an INTRODUCER while the Bridge wants them to see nothing.
    -- NULL is running. Orders opened while this is set are stamped
    -- introducer_excluded and are invisible to them for ever; orders
    -- already open are untouched. See migrate-021.
    introducer_paused_at TIMESTAMPTZ,

    CONSTRAINT parties_label_unique UNIQUE (label),
    -- One chat maps to exactly one party. Without this, a chat registered twice
    -- would make the party a command resolves to ambiguous.
    CONSTRAINT parties_chat_unique UNIQUE (telegram_chat_id),
    -- Only a supplier may carry one. That the party NAMED is actually an
    -- introducer is the other half, and a CHECK cannot see another row, so
    -- it is the trigger below. See migrate-017.
    CONSTRAINT parties_introducer_shape
        CHECK (introducer_id IS NULL OR role = 'supplier'),
    -- Only an introducer can be paused. A paused vendor or client would read
    -- as something this column does not do, and somebody would eventually
    -- set it expecting the group to go quiet.
    CONSTRAINT parties_pause_is_for_introducers
        CHECK (introducer_paused_at IS NULL OR role = 'introducer'),
    -- Only an observer watches. The mirror half — that an observer always
    -- watches somebody — cannot be a CHECK: add_party inserts the row and
    -- the column is set immediately after, so an all-at-once rule makes an
    -- observer impossible to create, and Postgres cannot defer a CHECK.
    --
    -- It fails closed rather than open. Every query behind this role joins
    -- ON observes_supplier_id, so a row without one is a group that sees
    -- nothing at all — which is the safe direction for a disclosure
    -- boundary to break in.
    CONSTRAINT parties_observer_shape
        CHECK (observes_supplier_id IS NULL OR role = 'observer')
);

CREATE INDEX parties_chat_idx ON parties (telegram_chat_id) WHERE is_active;

CREATE INDEX parties_introducer_idx
    ON parties (introducer_id) WHERE introducer_id IS NOT NULL;

-- The half of parties_introducer_shape that a CHECK cannot express. Without
-- it any party could be named as an introducer, the Bridge included, which
-- would route commission quietly to the desk.
CREATE OR REPLACE FUNCTION introducer_must_be_an_introducer()
RETURNS trigger AS $$
DECLARE
    named_role party_role;
BEGIN
    IF NEW.introducer_id IS NULL THEN
        RETURN NEW;
    END IF;
    IF NEW.introducer_id = NEW.id THEN
        RAISE EXCEPTION 'a vendor cannot introduce itself';
    END IF;
    SELECT role INTO named_role FROM parties WHERE id = NEW.introducer_id;
    IF named_role IS DISTINCT FROM 'introducer' THEN
        RAISE EXCEPTION
            'party % is %, not an introducer', NEW.introducer_id, named_role;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER parties_introducer_is_an_introducer
    BEFORE INSERT OR UPDATE OF introducer_id ON parties
    FOR EACH ROW EXECUTE FUNCTION introducer_must_be_an_introducer();


-- The same shape for observers, and for the same reason a CHECK cannot do
-- it: an observer pointed at the client or at the Bridge would be sent
-- whoever's collections those were. See migrate-022.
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

CREATE TRIGGER parties_observed_is_a_supplier
    BEFORE INSERT OR UPDATE OF observes_supplier_id ON parties
    FOR EACH ROW EXECUTE FUNCTION observed_must_be_a_supplier();


-- ---------------------------------------------------------------- bank accounts
-- Registered by suppliers via /account. A representative trade shows a single
-- supplier holding several accounts ("Alpha Traders", "Alpha Traders Pvt Ltd") and
-- one trade's INR being split across them.
--
-- Rows are soft-deleted. /account remove must never hard-delete a row that a
-- historic payment references, or old summaries become unreadable.

CREATE TABLE bank_accounts (
    id              BIGSERIAL PRIMARY KEY,
    party_id        BIGINT      NOT NULL REFERENCES parties(id),
    account_name    TEXT        NOT NULL,
    account_number  TEXT        NOT NULL,
    ifsc            TEXT        NOT NULL,
    is_active       BOOLEAN     NOT NULL DEFAULT TRUE,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    removed_at      TIMESTAMPTZ,

    CONSTRAINT bank_accounts_unique UNIQUE (party_id, account_number, ifsc)
);

CREATE INDEX bank_accounts_party_idx ON bank_accounts (party_id) WHERE is_active;


-- ---------------------------------------------------------------- wallets
-- C3: the supplier-client pairing is inferred from which internal wallet
-- received the deposit. One internal wallet per pairing, so the wallet IS the
-- routing key. This table is therefore the heart of the routing logic.

CREATE TABLE wallets (
    id              BIGSERIAL PRIMARY KEY,
    address         TEXT        NOT NULL,
    is_internal     BOOLEAN     NOT NULL,
    owner_party_id  BIGINT      REFERENCES parties(id),
    supplier_id     BIGINT      REFERENCES parties(id),
    client_id       BIGINT      REFERENCES parties(id),
    label           TEXT,
    is_monitored    BOOLEAN     NOT NULL DEFAULT TRUE,

    -- Which of the client's addresses this pairing settles to.
    --
    -- Set only on internal wallets, pointing at a non-internal one owned by
    -- this pairing's client. A client can be paid at more than one address,
    -- and before this nothing recorded which pairing used which — so the
    -- Bridge held it in his head while acting on a deposit notification
    -- (his request, 16 September 2026).
    --
    -- This is a record, not routing: the bot never moves money. It exists so
    -- the destination can be printed on the notification he is already
    -- reading, rather than looked up mid-trade.
    payout_wallet_id BIGINT     REFERENCES wallets(id),

    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),

    -- Retired, not deleted (25 September 2026).
    --
    -- trades.wallet_id and deposits.wallet_id both reference this table and
    -- are NOT NULL — wallet 8 alone carried ALPH1 through ALPH5 — so a
    -- delete either fails on the foreign key or takes settled trades with
    -- it. History has to keep pointing at the wallet it settled through.
    --
    -- The same shape bank_accounts has used since the first build. A
    -- retired row keeps its address and its history and stops reserving
    -- either of the unique constraints below, so the address can be
    -- registered again and the vendor can be given a new wallet.
    retired_at      TIMESTAMPTZ,

    -- An internal wallet defines a pairing and must name both sides.
    -- An external wallet belongs to exactly one party.
    CONSTRAINT wallets_shape CHECK (
        (is_internal AND supplier_id IS NOT NULL AND client_id IS NOT NULL)
        OR
        (NOT is_internal AND owner_party_id IS NOT NULL)
    )
);

-- One internal wallet per supplier-client pairing (C3).
--
-- Briefly dropped on 15 September 2026 on my misreading of a request for "a
-- second wallet" — which turned out to be a second CLIENT payout address,
-- the far end of the transfer, not another place deposits arrive. Restored
-- the same day. A client may have any number of wallets to be paid at; a
-- pairing still has exactly one address that deposits land on, because that
-- address is what identifies the pairing.
-- Both partial on retired_at since 25 September 2026: a retired wallet must
-- not go on reserving the address or the pairing slot, or retiring one
-- would be no better than the is_monitored flag it replaces.
CREATE UNIQUE INDEX wallets_address_live_unique
    ON wallets (address) WHERE retired_at IS NULL;

CREATE UNIQUE INDEX wallets_pairing_unique
    ON wallets (supplier_id, client_id)
    WHERE is_internal AND retired_at IS NULL;

CREATE INDEX wallets_monitored_idx
    ON wallets (address) WHERE is_monitored AND retired_at IS NULL;


-- ---------------------------------------------------------------- rates
-- Set by the Bridge via /setrate. Append-only: a new rate inserts a row rather
-- than updating one, so any historic trade can be re-derived from the rate that
-- was actually in force when it ran.
-- C5: the bot warns when the newest rate for a pairing is over 24h old.

CREATE TABLE rates (
    id              BIGSERIAL PRIMARY KEY,
    supplier_id     BIGINT      NOT NULL REFERENCES parties(id),
    client_id       BIGINT      NOT NULL REFERENCES parties(id),
    supply_rate     NUMERIC(20, 6) NOT NULL CHECK (supply_rate > 0),
    sell_rate       NUMERIC(20, 6) NOT NULL CHECK (sell_rate  > 0),

    -- The introducer's share of the spread, as a rate between the two.
    -- buy = supply means no introducer, and that is the default: the
    -- arithmetic then gives the introducer nothing and the desk the whole
    -- spread, which is what a deal without an introducer has always done.
    -- See core.money.split_three_ways and migrate-016.
    buy_rate        NUMERIC(20, 6) NOT NULL,
    CONSTRAINT rates_buy_between
        CHECK (buy_rate >= supply_rate AND buy_rate <= sell_rate),
    set_by          BIGINT      NOT NULL REFERENCES parties(id),
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX rates_current_idx ON rates (supplier_id, client_id, created_at DESC);

-- "NO INTRODUCER MEANS buy = supply", WRITTEN WHERE IT CANNOT BE BYPASSED.
--
-- A DEFAULT cannot reference another column of the same row, so without
-- this every INSERT into rates and trades would have to remember to name
-- buy_rate. The seed scripts in deploy/ do not, reset-uat does not, and
-- neither did eighty-two existing tests the day the column was added --
-- which is the evidence that "remember to name it" is not a workable rule.
--
-- A BEFORE INSERT trigger runs before the NOT NULL check, so the column
-- stays NOT NULL and no writer has to know about it. See migrate-016 and
-- core.money.split_three_ways.
CREATE OR REPLACE FUNCTION buy_rate_defaults_to_supply()
RETURNS trigger AS $$
BEGIN
    IF NEW.buy_rate IS NULL THEN
        NEW.buy_rate := NEW.supply_rate;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER rates_buy_rate_default
    BEFORE INSERT ON rates
    FOR EACH ROW EXECUTE FUNCTION buy_rate_defaults_to_supply();



-- ---------------------------------------------------------------- trades
-- E2: the reference is a deal number - "SUPA1" = Supplier PA, transaction 1.
-- It runs continuously per supplier and never resets, so the counter lives on
-- the supplier row rather than being derived from a date.

CREATE TABLE trades (
    id              BIGSERIAL PRIMARY KEY,
    reference       TEXT        NOT NULL,
    supplier_id     BIGINT      NOT NULL REFERENCES parties(id),
    client_id       BIGINT      NOT NULL REFERENCES parties(id),
    wallet_id       BIGINT      NOT NULL REFERENCES wallets(id),
    rate_id         BIGINT      NOT NULL REFERENCES rates(id),

    -- Snapshotted at trade creation. Never read the rate through the join for
    -- calculation - a later rate change must not silently rewrite history.
    supply_rate     NUMERIC(20, 6) NOT NULL,
    sell_rate       NUMERIC(20, 6) NOT NULL,
    -- And the buy rate, for the same reason and with more force: commission
    -- is settled daily and signed off, so the day the fee moves from ₹1 to
    -- ₹1.50 every figure already paid must still read as it was paid.
    --
    -- Deliberately WITHOUT the rates_buy_between constraint. A trade is a
    -- historic record and has to stay readable even if a rate was once set
    -- in a way that is no longer permitted. Bad rates are refused where
    -- they are entered, not where they are remembered.
    buy_rate        NUMERIC(20, 6) NOT NULL,

    -- The vendor's name AS IT WAS when the trade was done.
    --
    -- Labels are not stable. sync_labels rewrites every party's label from
    -- its Telegram group title every 30 minutes, so renaming a group renames
    -- the vendor on every trade they have ever done — a settled deal reads
    -- back under a name it was never struck under, and a reconciliation
    -- against a bank statement or an invoice stops lining up.
    --
    -- Bridge, 19 September 2026, after a vendor was renamed mid-book. The
    -- rate is snapshotted for exactly this reason and the name is no
    -- different: both are terms of a deal that has already happened.
    --
    -- NULL on trades opened before this column existed and on nothing else;
    -- readers fall back to the live label, which is what they showed before.
    supplier_label_at_trade TEXT,

    usdt_received   NUMERIC(20, 6) NOT NULL DEFAULT 0,
    inr_expected    NUMERIC(20, 2) NOT NULL DEFAULT 0,
    usdt_owed_client NUMERIC(20, 6) NOT NULL DEFAULT 0,
    margin_usdt     NUMERIC(20, 6) NOT NULL DEFAULT 0,

    -- The introducer's share of the spread, in USDT. Zero when the vendor
    -- has no introducer, which is a real zero and not an unknown — hence
    -- NOT NULL DEFAULT 0, so no sum over this column ever needs a COALESCE
    -- that somebody can forget. margin_usdt is now the DESK's share; the
    -- two together are the whole spread. See migrate-018.
    introducer_usdt NUMERIC(20, 6) NOT NULL DEFAULT 0
        CHECK (introducer_usdt >= 0),

    -- This order was opened while its vendor's introducer was paused, so
    -- the introducer neither sees it nor earns on it and the whole spread
    -- stays with the desk (Bridge, 30 November 2026).
    --
    -- Stamped when the order opens rather than read from the pause flag at
    -- query time. Deriving it live would mean resuming an introducer
    -- retroactively revealed every trade that had been hidden from them,
    -- and re-earned commission on deals already settled without it.
    --
    -- The money is closed through buy_rate — an excluded order is struck
    -- with buy equal to supply, so split_three_ways gives the introducer
    -- exactly nothing without the arithmetic needing to know about this
    -- column at all. See migrate-021.
    introducer_excluded BOOLEAN NOT NULL DEFAULT FALSE,

    -- When the run-off group was told this deal had finished. NULL means
    -- still to send. See migrate-022.
    observer_closed_at TIMESTAMPTZ,

    -- The two are set together when the order opens. This is what stops
    -- them being set apart afterwards.
    CONSTRAINT trades_excluded_pays_no_commission
        CHECK (NOT introducer_excluded OR introducer_usdt = 0),

    -- One account per trade, nominated by the supplier when they send
    -- (client decision, 7 Sep 2026). Null until the supplier runs /send;
    -- the Bridge can still override it at confirmation.
    nominated_account_id BIGINT REFERENCES bank_accounts(id),

    -- Set once, the first time the outstanding balance falls to the
    -- near-completion threshold, so the supplier is told to prepare the next
    -- batch exactly once (client request, 8 Sep 2026). A flag rather than a
    -- recomputation: every subsequent payment is also below the threshold, and
    -- without this the supplier is told on every one of them.
    nearing_completion_notified BOOLEAN NOT NULL DEFAULT FALSE,

    -- When the client was first told what to pay. A trade with this set is
    -- CLOSED TO NEW DEPOSITS: the client is holding an instruction for a
    -- specific figure, and moving the goalposts underneath it means the trade
    -- can never close on the amount actually asked for.
    --
    -- 11 September 2026: 1,859 USDT opened SUPB1, the client was instructed to
    -- pay ₹197,054, and a 3,000 USDT deposit ten minutes later grew the same
    -- trade to ₹515,054. Client rule: "once the trade is issued, any new
    -- deposit is a new trade."
    instructed_at   TIMESTAMPTZ,

    -- When the Bridge was told this trade exists.
    --
    -- Null means a deposit has landed and is recorded, but the message has
    -- not gone out yet because the supplier has not said which account the
    -- INR goes to. Suppliers send the USDT first and run /send afterwards
    -- every time (Bridge, 11 September 2026), so announcing on detection
    -- produced a message he could not act on.
    --
    -- The wait has a floor: the monitor announces anything still unannounced
    -- after ANNOUNCE_AFTER_MINUTES regardless, marked as not yet entered. A
    -- supplier who sends and goes quiet must never be invisible.
    announced_at    TIMESTAMPTZ,

    -- Set on the SECOND half of a split, pointing at the trade it was carved
    -- out of (Bridge, 1 October 2026: "it only splits in 2 not anymore than
    -- this ... let me decide how much the first order is").
    --
    -- A deposit row points at one trade and one only, and deposits_tx_unique
    -- is what stops the same transfer being credited twice, so neither is
    -- bent to make this work. The deposit stays whole on the first part and
    -- the second part says here where its USDT came from.
    --
    -- A trade holding no deposits of its own is legitimate ONLY when this is
    -- set. For a parent P the arithmetic that must hold is
    --
    --     sum(deposits on P) = P.usdt_received + sum(children.usdt_received)
    --
    -- which is why reopening a stranded deposit under a parent, and
    -- cancelling a parent with a live child, are both refused.
    split_from_trade_id BIGINT REFERENCES trades(id),

    status          trade_status NOT NULL DEFAULT 'open',
    opened_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    completed_at    TIMESTAMPTZ,

    CONSTRAINT trades_reference_unique UNIQUE (reference)
);

CREATE INDEX trades_split_parent_idx
    ON trades (split_from_trade_id)
    WHERE split_from_trade_id IS NOT NULL;

-- B6, as amended 11 September 2026.
--
-- A wallet may now have several open trades at once — one awaiting payment
-- against an issued instruction, and a later one accumulating fresh deposits.
-- What must never happen is two trades both collecting deposits, because then
-- there is no answer to which one a deposit belongs in.
--
-- Amended again 15 September 2026.
--
-- "Exactly one uninstructed open trade per wallet" held while trades were
-- issued the same day. SUPA5 sat open and unissued for three days, and a
-- new deposit merged into it rather than starting fresh — so the rule that
-- was meant to keep deposits attributable is what made a stale trade
-- swallow a live one.
--
-- Deposits now join an open trade only within MERGE_WINDOW_MINUTES of its
-- last deposit, which means a stale trade and a new one must be able to
-- coexist. The guarantee lives in the query instead; this index is here for
-- the lookup, not to constrain.
CREATE INDEX trades_uninstructed_idx
    ON trades (wallet_id, opened_at)
    WHERE status IN ('open', 'awaiting_payment') AND instructed_at IS NULL;

-- The monitor asks for these on every cycle, so it stays cheap.
CREATE INDEX trades_unannounced_idx ON trades (opened_at)
    WHERE announced_at IS NULL;

CREATE INDEX trades_supplier_idx ON trades (supplier_id, opened_at DESC);

-- The introducer's screens filter on this on every read. Partial, because
-- an excluded order is never looked for by them again. See migrate-021.
CREATE INDEX trades_unobserved_completion
    ON trades (supplier_id) WHERE observer_closed_at IS NULL;

CREATE INDEX trades_introducer_visible
    ON trades (supplier_id, opened_at)
    WHERE NOT introducer_excluded;
CREATE INDEX trades_client_idx   ON trades (client_id, opened_at DESC);

-- Same reasoning as on rates: a trade written by any path at all gets
-- buy = supply unless somebody has deliberately set otherwise.
CREATE TRIGGER trades_buy_rate_default
    BEFORE INSERT ON trades
    FOR EACH ROW EXECUTE FUNCTION buy_rate_defaults_to_supply();

-- Per-supplier deal counter backing the SUPA1, SUPA2, ... sequence (E2).
CREATE TABLE supplier_counters (
    supplier_id     BIGINT PRIMARY KEY REFERENCES parties(id),
    prefix          TEXT   NOT NULL,
    last_number     BIGINT NOT NULL DEFAULT 0
);


-- ---------------------------------------------------------------- deposits
-- On-chain USDT arrivals detected by the monitor.
-- B4: notify on detection, then confirm separately - hence the two statuses.
-- B5: a deposit that matches no expected trade is stored as 'unallocated'.

CREATE TABLE deposits (
    id              BIGSERIAL PRIMARY KEY,
    tx_hash         TEXT        NOT NULL,
    wallet_id       BIGINT      NOT NULL REFERENCES wallets(id),
    trade_id        BIGINT      REFERENCES trades(id),
    amount_usdt     NUMERIC(20, 6) NOT NULL CHECK (amount_usdt > 0),
    from_address    TEXT,
    block_number    BIGINT,
    status          deposit_status NOT NULL DEFAULT 'detected',
    detected_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    confirmed_at    TIMESTAMPTZ,

    -- The monitor is at-least-once: a restart or an overlapping poll window
    -- will re-deliver transactions it has already seen. This constraint is what
    -- makes double-counting a deposit impossible.
    CONSTRAINT deposits_tx_unique UNIQUE (tx_hash, wallet_id)
);

CREATE INDEX deposits_trade_idx ON deposits (trade_id);
CREATE INDEX deposits_unallocated_idx ON deposits (detected_at DESC)
    WHERE status = 'unallocated';


-- ---------------------------------------------------------------- payments
-- INR tranches logged by the client via /add.
--
-- beneficiary_account_id is the field the original brief did not have. The
-- client's real summary shows each tranche carrying its destination
-- ("to Alpha Traders", "to Alpha Traders Pvt Ltd"), and one trade splitting across
-- several of the supplier's accounts, so the account belongs on the payment.

CREATE TABLE payments (
    id              BIGSERIAL PRIMARY KEY,
    trade_id        BIGINT      NOT NULL REFERENCES trades(id),
    utr             TEXT        NOT NULL,
    amount_inr      NUMERIC(20, 2) NOT NULL CHECK (amount_inr > 0),
    beneficiary_account_id BIGINT NOT NULL REFERENCES bank_accounts(id),
    added_by        BIGINT      NOT NULL REFERENCES parties(id),
    sequence_no     INT         NOT NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),

    -- When the run-off group watching this vendor was told about it.
    -- NULL means still to send; the monitor sweeps for them once a cycle
    -- rather than every recording path remembering to push. See
    -- migrate-022 and _tell_the_observers in monitor/tron.py.
    observed_at     TIMESTAMPTZ
);

CREATE INDEX payments_unobserved
    ON payments (trade_id) WHERE observed_at IS NULL;

-- E3: a duplicate UTR is rejected. Global, not per-trade - the same bank
-- reference must never appear twice anywhere in the ledger. The UTR is stored
-- already normalised (spaces stripped, uppercased) so this actually catches
-- the same reference pasted two different ways.
CREATE UNIQUE INDEX payments_utr_unique ON payments (utr);

CREATE INDEX payments_trade_idx ON payments (trade_id, sequence_no);


-- ---------------------------------------------------------------- payment slots
-- The instructions issued to the client ("New slot" in the client's wording):
-- which account to pay, and how much.

CREATE TABLE payment_slots (
    id              BIGSERIAL PRIMARY KEY,
    trade_id        BIGINT      NOT NULL REFERENCES trades(id),
    bank_account_id BIGINT      NOT NULL REFERENCES bank_accounts(id),
    amount_inr      NUMERIC(20, 2) NOT NULL CHECK (amount_inr > 0),
    issued_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX payment_slots_trade_idx ON payment_slots (trade_id);


-- ---------------------------------------------------------------- pending sends
-- A supplier running /send is making a CLAIM: "I have sent, pay this account".
-- Funds arriving on chain is a FACT. The Bridge should act on the fact, so the
-- claim is recorded here quietly and surfaces attached to the deposit when it
-- lands (client request, 11 September 2026: "only when validation of funds
-- landing does the bot notify me").
--
-- The row also makes the opposite case visible. A supplier who says they have
-- sent and never does would otherwise be invisible, because nothing is
-- announced at the moment of claiming. Anything still unmatched after the
-- configured window is reported once.

CREATE TABLE pending_sends (
    id              BIGSERIAL PRIMARY KEY,
    supplier_id     BIGINT      NOT NULL REFERENCES parties(id),
    bank_account_id BIGINT      REFERENCES bank_accounts(id),
    hash_url        TEXT,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),

    -- Set when a deposit from this supplier opens or extends a trade.
    matched_trade_id BIGINT     REFERENCES trades(id),
    -- Set when the Bridge has been told this one never arrived, so they are
    -- told once rather than on every poll.
    alerted_at      TIMESTAMPTZ,

    -- The vendor asked, when they sent, for this deposit to arrive as two
    -- equal orders rather than one (Bridge, 27 November 2026: "so Hash, the
    -- choose account, then split? but not amount, we just offer split
    -- 50/50").
    --
    -- It belongs on the claim because that is when it is said: /send is
    -- typed while the USDT is still in transit, so there is usually no
    -- order yet to divide.
    --
    -- Two columns rather than one flag cleared on use. split_requested
    -- records what was asked and is never unset; split_applied_at records
    -- when it was honoured. A single boolean would make "never asked" and
    -- "asked, and done" indistinguishable the moment it was carried out.
    split_requested  BOOLEAN    NOT NULL DEFAULT FALSE,
    split_applied_at TIMESTAMPTZ,

    -- Applied without being asked for would mean a deposit was divided on
    -- the strength of a row nobody set. See migrate-020.
    CONSTRAINT pending_sends_split_shape
        CHECK (split_applied_at IS NULL OR split_requested)
);

-- The lookup the monitor makes on every fresh order: the oldest outstanding
-- request for one vendor. Partial, because an applied request is never
-- looked for again.
CREATE INDEX pending_sends_split_outstanding
    ON pending_sends (supplier_id, created_at)
    WHERE split_requested AND split_applied_at IS NULL;

CREATE INDEX pending_sends_open_idx ON pending_sends (created_at)
    WHERE matched_trade_id IS NULL;


-- ---------------------------------------------------------------- audit log
-- H4 asked only for basic logging, but E5 allows a completed trade to be
-- corrected "with a correction recorded in the audit log" - which cannot work
-- without one. This is the minimum that satisfies E5: append-only, no updates,
-- no deletes.

CREATE TABLE audit_log (
    id              BIGSERIAL PRIMARY KEY,
    actor_party_id  BIGINT      REFERENCES parties(id),
    action          TEXT        NOT NULL,
    entity_type     TEXT,
    entity_id       BIGINT,
    detail          JSONB       NOT NULL DEFAULT '{}'::jsonb,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX audit_log_entity_idx ON audit_log (entity_type, entity_id, created_at DESC);
CREATE INDEX audit_log_time_idx   ON audit_log (created_at DESC);


-- ------------------------------------------------- commission settlements
-- Which commission has been paid, so a settled day stops showing in the
-- next total. A row per TRADE rather than a date range: a deal instructed
-- at 23:58 and settled at 00:02 belongs to neither day under any rule
-- simple enough to state, and commission reverses on cancellation, so a
-- settled day can change afterwards. Naming the trades removes both
-- questions. See migrate-019.

CREATE TABLE commission_settlements (
    id              BIGSERIAL PRIMARY KEY,
    trade_id        BIGINT      NOT NULL REFERENCES trades(id),
    introducer_id   BIGINT      NOT NULL REFERENCES parties(id),
    -- Copied from the trade on purpose: this records a payment MADE, and
    -- must still read as what was handed over even if the trade is later
    -- repriced and introducer_usdt changes.
    usdt            NUMERIC(20, 6) NOT NULL CHECK (usdt > 0),
    settled_by      BIGINT      REFERENCES parties(id),
    settled_at      TIMESTAMPTZ NOT NULL DEFAULT now(),

    -- Confirming twice must not record the same commission as paid twice.
    CONSTRAINT commission_settlements_trade_once UNIQUE (trade_id)
);

CREATE INDEX commission_settlements_introducer_idx
    ON commission_settlements (introducer_id, settled_at DESC);


-- ---------------------------------------------------------------- monitor cursor
-- Lets the wallet monitor resume from where it stopped rather than rescanning
-- from genesis or, worse, silently skipping the gap after a restart.

CREATE TABLE monitor_state (
    wallet_id           BIGINT PRIMARY KEY REFERENCES wallets(id),
    last_block          BIGINT,
    last_timestamp_ms   BIGINT,
    last_polled_at      TIMESTAMPTZ,
    consecutive_errors  INT NOT NULL DEFAULT 0,

    -- The moment this wallet was adopted: the timestamp of the newest
    -- transaction that already existed when we were first told to watch it.
    -- Anything at or before this is history and is never a deposit.
    --
    -- This is enforced in our own code, not by asking the provider to filter.
    -- TronScan's start_timestamp is truncated to whole seconds, so a boundary
    -- expressed in milliseconds does not hold: on 10 September 2026 a query
    -- from ...471001 still returned the transaction at ...471000, and a
    -- fifteen-day-old transfer was reported as a new deposit twice.
    adopted_at_ms       BIGINT
);


-- ---------------------------------------------------------------- held payments
--
-- A payment the bot refuses to allocate on its own, waiting on the Bridge.
--
-- Two vendors can collect into one bank account — "a multi collection
-- account, not owned by any one" (Bridge, 28 September 2026). When both have
-- an order open, a slip naming that account cannot say which order it is
-- for: the UTR, the amount and the beneficiary name are identical either
-- way. On 30 September three payments were put on the wrong order that way
-- and took two days to find.
--
-- So the bot asks the Bridge, who knows which order is which. The client is
-- not asked: they do not know the orders exist, and telling them would leak
-- the shape of the book (11 September).
--
-- It is written down rather than held in memory because the wait between
-- question and answer is where money disappears. Four payments totalling
-- ₹902,460 were lost in exactly that window on 11 September 2026 — a pending
-- conversation in MemoryStorage, never answered, discarded by a restart.
CREATE TABLE held_payments (
    id              BIGSERIAL PRIMARY KEY,

    client_id       BIGINT      NOT NULL REFERENCES parties(id),

    utr             TEXT        NOT NULL,
    amount_inr      NUMERIC(20, 2) NOT NULL CHECK (amount_inr > 0),

    -- The PHYSICAL account named on the slip, not an account row. Several
    -- rows share these two values, which is the whole reason this payment is
    -- waiting; naming one of them would be the guess being avoided.
    --
    -- NULL on the other kind of hold (5 October 2026): a payment whose
    -- beneficiary matched no registered account at all. There the account is
    -- the thing that failed, so inventing one would be exactly the guess this
    -- table exists to avoid, and what is known instead is the typed name.
    account_number  TEXT,
    ifsc            TEXT,

    -- The beneficiary exactly as the client wrote it — "SUPER TRAD", "royal
    -- trading". Kept unprocessed, because the point of showing it to the
    -- Bridge is to show what the bot was given, not what it made of it.
    typed_beneficiary TEXT,

    chat_id         BIGINT,
    message_id      BIGINT,

    asked_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    chased_at       TIMESTAMPTZ,

    resolved_at     TIMESTAMPTZ,
    resolved_trade_id BIGINT    REFERENCES trades(id),

    -- payments.utr is unique because one transfer is one payment. The same
    -- must hold while it waits, or a client re-pasting an unanswered slip
    -- would queue it twice and record it twice when the Bridge answers.
    CONSTRAINT held_payments_utr_unique UNIQUE (utr),

    -- One of the two must be known, or the row says nothing about where the
    -- money went and there is no question to put to anybody.
    CONSTRAINT held_payments_knows_something
        CHECK (account_number IS NOT NULL OR typed_beneficiary IS NOT NULL)
);

CREATE INDEX held_payments_waiting_idx
    ON held_payments (asked_at) WHERE resolved_at IS NULL;


-- ------------------------------------------------------- collection paths
-- Which order a shared bank account is currently collecting for.
--
-- When several vendors collect into one account and more than one has a live
-- order, no slip can say which order a payment belongs to. The bot asks the
-- Bridge — and from 12 October 2026 it asks ONCE, not once per payment.
--
-- That day nineteen payments arrived on one account in three hours, nineteen
-- identical questions went out, two were tapped onto the wrong order, and an
-- order closed ₹44,090 over. The audit log recorded both as "Bridge chose the
-- order", which is true and is exactly the point: the asking was the fault.
--
-- His answer is the path. The next payment follows it without a question —
-- as it did before, but because he said so rather than because the bot
-- inferred it from whichever order happened to be part-paid.
--
-- Cleared when the order closes, so the next order gets its own decision. A
-- path is never inherited.
CREATE TABLE collection_paths (
    id              BIGSERIAL PRIMARY KEY,

    client_id       BIGINT      NOT NULL REFERENCES parties(id),

    -- The PHYSICAL account, not an account row: several rows share these two
    -- values, which is the whole reason a path is needed.
    account_number  TEXT        NOT NULL,
    ifsc            TEXT        NOT NULL,

    trade_id        BIGINT      NOT NULL REFERENCES trades(id),

    set_by          BIGINT      REFERENCES parties(id),
    set_at          TIMESTAMPTZ NOT NULL DEFAULT now(),

    -- Kept rather than deleted, so who decided what survives the order.
    cleared_at      TIMESTAMPTZ,
    cleared_why     TEXT
);

-- One live path per account per client. Two would be two answers to one
-- question, and the lookup would have to guess between them.
CREATE UNIQUE INDEX collection_paths_live_unique
    ON collection_paths (client_id, account_number, ifsc)
    WHERE cleared_at IS NULL;

CREATE INDEX collection_paths_trade_idx
    ON collection_paths (trade_id) WHERE cleared_at IS NULL;


-- ---------------------------------------------------------- payout sources
-- The addresses this desk settles from.
--
-- USDT arriving at a counterparty's own wallet used to be announced to them
-- as "Funds received", because the bot sees an arrival at an address it
-- watches and cannot see who sent it. On 5 October 2026 a client was told
-- this desk had paid them 100 USDT; it was their own counterparty moving
-- funds internally, and they replied "This was not me".
--
-- Nothing was mis-recorded — no trade, no figure. But it is a statement about
-- money, made to someone who may reconcile against it.
--
-- Matching the AMOUNT against an outstanding payout would be a guess, and one
-- that is right most of the time is the kind that gets trusted when it is
-- wrong. The sender is a fact on the chain, so the sender is what decides.
--
-- The desk's own wallets are not listed here; they are recognised from the
-- wallets table at the time of the check. This table is for the hot wallets
-- that are not otherwise known, and a new one is confirmed by the Bridge the
-- first time it settles.
CREATE TABLE payout_sources (
    address         TEXT PRIMARY KEY,

    -- NULL on rows inferred from the desk's own traffic rather than
    -- confirmed by a person, so the two can be told apart later.
    added_by        BIGINT REFERENCES parties(id),
    added_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    note            TEXT
);

COMMIT;
