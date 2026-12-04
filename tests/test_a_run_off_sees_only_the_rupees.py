"""
A run-off group sees rupees arriving on one vendor, and nothing else.

THE REQUEST (Bridge, 3 December 2026)

    can we set up a group that only allows them to see notifications of UTRS
    and when completed these are created under vendor group, so run offs

WHO THEY ARE

The people putting the transfers through. They need the UTRs and the
amounts. They are not party to the deal.

THE FIGURES THAT ARE ABSENT, AND WHY EACH ONE

    usdt_received       the size of the deal
    inr_expected        the size of the deal
    OUTSTANDING         the size of the deal, by subtraction
    supply/sell/buy     what the desk pays and charges
    margin_usdt         what the desk makes
    introducer_usdt     that there is an introducer at all
    the client          who the Bridge deals with

"₹2,657,900 of ₹6,319,402" is the natural way to write a running total and
it states the deal is worth six million rupees. The UTRs alone state only
what has arrived. So the running total is given with no denominator, and
completion says what came in rather than that it was enough.

On 11 September 2026 a list went out reading "Supplier A — ..." and told a
counterparty the shape of the book. Every disclosure rule in this project
dates from that afternoon.

WHY THE COLUMNS ARE NOT SELECTED RATHER THAN NOT SHOWN

A column that is fetched is a column a later formatter prints by accident.
The same reasoning as vendor_statement_rows, and this file reads the SELECT
the same way.

WHY A SWEEP SENDS THEM

A payment reaches the ledger from six places. Pushing from each means every
future author has to remember — the mistake _close_covered_trades exists to
end. The sweep asks once a cycle what has not been sent, which also means a
notice lost to a restart is simply still waiting.
"""

import pathlib
import sys
from decimal import Decimal as D

import pytest
import pytest_asyncio

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from bot import observer_bot  # noqa: E402
from db.repo import Repo  # noqa: E402
from tests.sqltext import query_of, table_of  # noqa: E402
from tests.test_integration import DB_URL, SCHEMA  # noqa: E402

pytestmark = pytest.mark.skipif(
    DB_URL is None,
    reason="no PostgreSQL available (pip install pgserver, or set DATABASE_URL)",
)

FORBIDDEN = ("usdt_received", "inr_expected", "supply_rate", "sell_rate",
             "buy_rate", "margin_usdt", "introducer_usdt", "outstanding")


class TestTheQueriesCannotLeak:
    """
    Read as SQL, with the comments stripped. The paragraphs above name every
    forbidden column while explaining its absence, and a scan of the raw
    source would find them all. Sixth time; see tests/sqltext.py.
    """

    def test_the_payment_feed_selects_no_economics(self):
        sql = query_of(Repo.observer_recent_payments)
        for col in FORBIDDEN:
            assert col not in sql, col

    def test_the_sweep_selects_no_economics(self):
        sql = query_of(Repo.payments_to_tell_observers)
        for col in FORBIDDEN:
            assert col not in sql, col

    def test_the_completion_feed_selects_no_economics(self):
        sql = query_of(Repo.completions_to_tell_observers)
        for col in FORBIDDEN:
            assert col not in sql, col

    def test_no_query_joins_the_client(self):
        for method in (Repo.observer_recent_payments,
                       Repo.payments_to_tell_observers,
                       Repo.completions_to_tell_observers):
            sql = query_of(method)
            assert "client_id" not in sql, method.__name__

    def test_each_is_scoped_to_the_watched_vendor(self):
        """
        An observer passes no id of anything. The party comes from the chat
        the command arrived in, and the vendor from the column on it.
        """
        assert "observes_supplier_id" in query_of(Repo.observer_recent_payments)
        assert "observes_supplier_id" in query_of(Repo.observer_today)


class TestTheWordingGivesNothingAway:
    def test_a_payment_line_carries_no_total_to_divide_by(self):
        line = observer_bot.render_payment_line(
            utr="BKIDR10000000000000001", amount_inr=D("220000"),
            reference="SKAT3", collected_inr=D("2657900"))

        assert "220,000" in line
        assert "2,657,900" in line
        assert "SKAT3" in line
        assert "%" not in line
        assert "of ₹" not in line

    def test_completion_says_what_arrived_not_that_it_was_enough(self):
        """
        "Fully collected" would tell them the total they watched arrive IS
        the whole deal — which is the size of the deal.
        """
        text = observer_bot.render_completion(
            reference="SKAT3", collected_inr=D("6319402"))

        assert "6,319,402" in text
        assert "full" not in text.lower()
        assert "outstanding" not in text.lower()
        assert "still expected" not in text.lower()

    def test_no_usdt_anywhere_in_either(self):
        line = observer_bot.render_payment_line(
            utr="U", amount_inr=D("1"), reference="R", collected_inr=D("1"))
        done = observer_bot.render_completion(
            reference="R", collected_inr=D("1"))
        for text in (line, done):
            assert "USDT" not in text


class TestTheRoleCannotAct:
    def test_the_module_has_no_command_that_changes_anything(self):
        import inspect
        src = inspect.getsource(observer_bot)
        for verb in ("add_payment", "split_trade", "set_rate", "cancel",
                     "nominate", "hold_payment", "UPDATE", "INSERT"):
            assert verb not in src, verb

    def test_its_menu_is_two_read_only_commands(self):
        from bot.menu import MENUS
        assert {c for c, _ in MENUS["observer"]} == {"utrs", "today"}


@pytest_asyncio.fixture
async def repo():
    import asyncpg

    conn = await asyncpg.connect(DB_URL)
    await conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
    await conn.execute(SCHEMA.read_text())
    await conn.close()

    r = await Repo.connect(DB_URL)
    try:
        yield r
    finally:
        await r.close()


@pytest_asyncio.fixture
async def desk(repo):
    bridge = await repo.add_party(
        role="bridge", label="Bridge", display_name=None,
        telegram_chat_id=-1001, telegram_user_id=None, actor_party_id=None)
    client = await repo.add_party(
        role="client", label="Client A", display_name=None,
        telegram_chat_id=-1003, telegram_user_id=None, actor_party_id=bridge)
    watched = await repo.add_party(
        role="supplier", label="Skates", display_name=None,
        telegram_chat_id=-1004, telegram_user_id=None, actor_party_id=bridge)
    other = await repo.add_party(
        role="supplier", label="Raj", display_name=None,
        telegram_chat_id=-1006, telegram_user_id=None, actor_party_id=bridge)
    observer = await repo.add_party(
        role="observer", label="Run-offs", display_name=None,
        telegram_chat_id=-1005, telegram_user_id=None, actor_party_id=bridge)
    await repo.set_observed_supplier(
        observer_id=observer, supplier_id=watched, actor_party_id=bridge)

    return dict(bridge=bridge, client=client, watched=watched, other=other,
                observer=observer)


async def _trade_with_payment(repo, desk, supplier, amount, *, utr,
                              reference="SKAT1"):
    async with repo.pool.acquire() as conn:
        rate = await conn.fetchval(
            """
            INSERT INTO rates (supplier_id, client_id, supply_rate,
                               sell_rate, set_by)
            VALUES ($1, $2, 106.20, 107.20, $3) RETURNING id
            """, supplier, desk["client"], desk["bridge"])
        wallet = await conn.fetchval(
            """
            INSERT INTO wallets (address, is_internal, supplier_id, client_id,
                                 label)
            VALUES ($1, TRUE, $2, $3, 'p') RETURNING id
            """, f"TExample{reference}00000000000000000"[:34], supplier,
            desk["client"])
        trade = await conn.fetchval(
            """
            INSERT INTO trades (reference, supplier_id, client_id, wallet_id,
                                rate_id, supply_rate, buy_rate, sell_rate,
                                status, usdt_received, inr_expected,
                                usdt_owed_client, margin_usdt,
                                supplier_label_at_trade)
            VALUES ($1, $2, $3, $4, $5, 106.20, 106.20, 107.20,
                    'awaiting_payment', 10000, 1062000, 9906, 94, 'V')
            RETURNING id
            """, reference, supplier, desk["client"], wallet, rate)
        account = await conn.fetchval(
            """
            INSERT INTO bank_accounts (party_id, account_name,
                                       account_number, ifsc)
            VALUES ($1, 'Acc', $2, 'EXBK0001234') RETURNING id
            """, supplier, f"5020000000{supplier:04d}")
        await conn.execute(
            """
            INSERT INTO payments (trade_id, utr, amount_inr,
                                  beneficiary_account_id, added_by,
                                  sequence_no)
            VALUES ($1, $2, $3, $4, $5, 1)
            """, trade, utr, amount, account, desk["client"])
    return trade


@pytest.mark.asyncio
class TestTheyOnlySeeTheirOwnVendor:
    async def test_payments_on_the_watched_vendor_are_shown(self, repo, desk):
        await _trade_with_payment(
            repo, desk, desk["watched"], D("220000"),
            utr="BKIDR10000000000000001")

        rows = await repo.observer_recent_payments(desk["observer"])
        assert [r["utr"] for r in rows] == ["BKIDR10000000000000001"]

    async def test_another_vendors_payments_are_not(self, repo, desk):
        await _trade_with_payment(
            repo, desk, desk["other"], D("500000"),
            utr="BKIDR10000000000000002", reference="RAJO1")

        assert await repo.observer_recent_payments(desk["observer"]) == []

    async def test_the_running_total_is_that_deals_own(self, repo, desk):
        trade = await _trade_with_payment(
            repo, desk, desk["watched"], D("100000"),
            utr="BKIDR10000000000000003")
        async with repo.pool.acquire() as conn:
            account = await conn.fetchval(
                "SELECT id FROM bank_accounts WHERE party_id = $1",
                desk["watched"])
            await conn.execute(
                """
                INSERT INTO payments (trade_id, utr, amount_inr,
                                      beneficiary_account_id, added_by,
                                      sequence_no)
                VALUES ($1, 'BKIDR10000000000000004', 50000, $2, $3, 2)
                """, trade, account, desk["client"])

        rows = await repo.observer_recent_payments(desk["observer"])
        assert [r["collected_inr"] for r in rows] == [D("100000"), D("150000")]

    async def test_today_counts_only_the_watched_vendor(self, repo, desk):
        await _trade_with_payment(
            repo, desk, desk["watched"], D("220000"),
            utr="BKIDR10000000000000005")
        await _trade_with_payment(
            repo, desk, desk["other"], D("900000"),
            utr="BKIDR10000000000000006", reference="RAJO2")

        row = await repo.observer_today(desk["observer"])
        assert row["payments"] == 1
        assert row["total_inr"] == D("220000")


@pytest.mark.asyncio
class TestTheSweepSendsEachThingOnce:
    async def test_a_new_payment_is_queued(self, repo, desk):
        await _trade_with_payment(
            repo, desk, desk["watched"], D("220000"),
            utr="BKIDR10000000000000007")

        waiting = await repo.payments_to_tell_observers()
        assert [w["utr"] for w in waiting] == ["BKIDR10000000000000007"]

    async def test_claiming_it_twice_fails_the_second_time(self, repo, desk):
        await _trade_with_payment(
            repo, desk, desk["watched"], D("220000"),
            utr="BKIDR10000000000000008")
        waiting = await repo.payments_to_tell_observers()
        pid = waiting[0]["id"]

        assert await repo.mark_payment_observed(pid) is True
        assert await repo.mark_payment_observed(pid) is False
        assert await repo.payments_to_tell_observers() == []

    async def test_an_unwatched_vendors_payment_is_never_queued(
        self, repo, desk
    ):
        await _trade_with_payment(
            repo, desk, desk["other"], D("500000"),
            utr="BKIDR10000000000000009", reference="RAJO3")

        assert await repo.payments_to_tell_observers() == []

    async def test_unwatched_payments_are_stamped_so_they_stop_being_read(
        self, repo, desk
    ):
        """
        And so that registering an observer later does not replay the
        vendor's history into a group created that morning.
        """
        await _trade_with_payment(
            repo, desk, desk["other"], D("500000"),
            utr="BKIDR10000000000000010", reference="RAJO4")

        assert await repo.stamp_unwatched() >= 1
        async with repo.pool.acquire() as conn:
            left = await conn.fetchval(
                "SELECT count(*) FROM payments WHERE observed_at IS NULL")
        assert left == 0

    async def test_a_completion_is_queued_and_claimed_once(self, repo, desk):
        trade = await _trade_with_payment(
            repo, desk, desk["watched"], D("220000"),
            utr="BKIDR10000000000000011")
        async with repo.pool.acquire() as conn:
            await conn.execute(
                "UPDATE trades SET status = 'completed' WHERE id = $1", trade)

        waiting = await repo.completions_to_tell_observers()
        assert [w["id"] for w in waiting] == [trade]
        assert await repo.mark_completion_observed(trade) is True
        assert await repo.mark_completion_observed(trade) is False


@pytest.mark.asyncio
class TestTheDatabaseRefusesAMisdirectedGroup:
    async def test_an_observer_without_a_vendor_sees_nothing(self, repo, desk):
        """
        The half that cannot be a CHECK — add_party inserts the row before
        the column is set, and Postgres cannot defer a CHECK. So it is not
        refused; it is made harmless. Every query joins on the column, so a
        group with no vendor is a group with no feed.
        """
        async with repo.pool.acquire() as conn:
            await conn.execute(
                "UPDATE parties SET observes_supplier_id = NULL "
                "WHERE id = $1", desk["observer"])

        await _trade_with_payment(
            repo, desk, desk["watched"], D("220000"),
            utr="BKIDR10000000000000012")

        assert await repo.observer_recent_payments(desk["observer"]) == []
        assert await repo.payments_to_tell_observers() == []

    async def test_only_an_observer_may_watch(self, repo, desk):
        import asyncpg
        with pytest.raises(asyncpg.IntegrityConstraintViolationError):
            async with repo.pool.acquire() as conn:
                await conn.execute(
                    "UPDATE parties SET observes_supplier_id = $2 "
                    "WHERE id = $1", desk["client"], desk["watched"])

    async def test_it_cannot_be_pointed_at_the_client(self, repo, desk):
        """
        The half a CHECK cannot do, because it cannot see another row. An
        observer aimed at the client would be sent the client's side.
        """
        import asyncpg
        with pytest.raises(asyncpg.RaiseError):
            async with repo.pool.acquire() as conn:
                await conn.execute(
                    "UPDATE parties SET observes_supplier_id = $2 "
                    "WHERE id = $1", desk["observer"], desk["client"])

    async def test_it_cannot_observe_itself(self, repo, desk):
        import asyncpg
        with pytest.raises(asyncpg.RaiseError):
            async with repo.pool.acquire() as conn:
                await conn.execute(
                    "UPDATE parties SET observes_supplier_id = id "
                    "WHERE id = $1", desk["observer"])


class TestTheSchemaCarriesIt:
    def test_the_columns_and_constraint_exist(self):
        schema = (ROOT / "db" / "schema.sql").read_text(encoding="utf-8")
        assert "observes_supplier_id" in table_of(schema, "parties")
        assert "parties_observer_shape" in table_of(schema, "parties")
        assert "observed_at" in table_of(schema, "payments")
        assert "observer_closed_at" in table_of(schema, "trades")
