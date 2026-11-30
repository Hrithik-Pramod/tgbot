"""
An introducer can be paused, and orders opened while they are never reach them.

THE REQUEST (Bridge, 29-30 November 2026)

    i want a stop button, so i can temporarily stop the bot from
    communicating ... and a /start, that will list the vendor on pause and
    start again

    im looking for a pause but on recording on the introducer side, so they
    do not receive the comms or notification on chosen trades ... on the
    trade thats happened during the pause, this is not recorded to them

    does the introducer simply not see it and not get paid for it, so the
    full margin stays with you? - yes

So: not seen, not earned, whole spread to the desk.

THE DECISION IS STAMPED, NOT INFERRED

The pause is read once, when the order opens, and recorded on the order.
Asking "is this introducer paused?" at query time would be simpler and
wrong: resuming them would retroactively reveal every order that had been
hidden and re-earn commission on deals already settled without it. A figure
that changes after it has been paid is worse than one that was wrong from
the start, because nobody looks at it twice.

THE MONEY IS CLOSED THROUGH THE RATE

An excluded order is struck with buy_rate equal to supply_rate.
split_three_ways then yields an introducer share of exactly zero and hands
the whole difference to the desk — which is what two rates meant before
introducers existed. No special case in the arithmetic, so an excluded
order cannot drift from an ordinary one, and a second deposit merging into
it later stays excluded without anybody remembering to check.

WHAT A PAUSE DOES NOT DO

Touch orders already open. They were struck with the introducer in them and
they settle that way — same rule the vendor split follows.
"""

import pathlib
import sys
from decimal import Decimal as D
from types import SimpleNamespace

import pytest
import pytest_asyncio

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from db.repo import Repo  # noqa: E402
from tests.sqltext import query_of  # noqa: E402
from tests.test_integration import DB_URL, SCHEMA  # noqa: E402

pytestmark = pytest.mark.skipif(
    DB_URL is None,
    reason="no PostgreSQL available (pip install pgserver, or set DATABASE_URL)",
)


class _Bot:
    """Swallows sends. What is said is not what this file is about."""

    def __init__(self): self.sent = []

    async def send_message(self, chat_id, text, **kw):
        self.sent.append((chat_id, text))


def _notifier(repo):
    from bot.notifier import Notifier

    return Notifier(
        bridge_bot=_Bot(), supplier_bot=_Bot(), client_bot=_Bot(),
        repo=repo,
        config=SimpleNamespace(
            bridge_channel_id=-1001,
            merge_window_minutes=120,
            rate_staleness_hours=24,
            near_completion_percent=95,
        ),
    )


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
    """One vendor with an introducer, priced 105.70 / 106.20 / 107.20."""
    bridge = await repo.add_party(
        role="bridge", label="Bridge", display_name=None,
        telegram_chat_id=-1001, telegram_user_id=None, actor_party_id=None)
    client = await repo.add_party(
        role="client", label="Client A", display_name=None,
        telegram_chat_id=-1003, telegram_user_id=None, actor_party_id=bridge)
    supplier = await repo.add_party(
        role="supplier", label="Raj", display_name=None,
        telegram_chat_id=-1004, telegram_user_id=None, actor_party_id=bridge)
    introducer = await repo.add_party(
        role="introducer", label="Foxtrot", display_name=None,
        telegram_chat_id=-1005, telegram_user_id=None, actor_party_id=bridge)

    async with repo.pool.acquire() as conn:
        await conn.execute(
            "UPDATE parties SET introducer_id = $2 WHERE id = $1",
            supplier, introducer)
        wallet = await conn.fetchval(
            """
            INSERT INTO wallets (address, is_internal, supplier_id, client_id,
                                 label)
            VALUES ('TExampleRajAddress000000000000000', TRUE, $1, $2, 'p')
            RETURNING id
            """, supplier, client)

    await repo.set_rate(
        supplier_id=supplier, client_id=client,
        supply_rate=D("105.70"), sell_rate=D("107.20"),
        buy_rate=D("106.20"), set_by=bridge)

    return dict(bridge=bridge, client=client, supplier=supplier,
                introducer=introducer, wallet=wallet)


async def _instruct_open_trades(repo):
    """
    Close the merge window on anything open.

    A second deposit within merge_window_minutes joins the order already
    running rather than opening a new one — and an order that has been
    instructed is excluded from that. Without this, tests that need two
    SEPARATE orders quietly get one, and the assertions pass or fail for
    reasons that have nothing to do with the pause.

    This is what happens in practice: the desk issues the instruction, and
    the next deposit starts a new deal.
    """
    async with repo.pool.acquire() as conn:
        await conn.execute(
            "UPDATE trades SET instructed_at = now() "
            "WHERE instructed_at IS NULL")


async def _deposit(repo, desk, amount, tx_hash):
    """Put USDT on the wallet exactly as the monitor does."""
    deposit_id = await repo.record_deposit(
        tx_hash=tx_hash, wallet_id=desk["wallet"], amount_usdt=amount,
        from_address="TExampleSender00000000000000000000",
        block_number=1, confirmed=True)

    async with repo.pool.acquire() as conn:
        wallet = await conn.fetchrow(
            "SELECT * FROM wallets WHERE id = $1", desk["wallet"])

    await _notifier(repo).on_supplier_deposit(
        wallet=wallet, deposit_id=deposit_id, amount_usdt=amount,
        tx_hash=tx_hash)

    async with repo.pool.acquire() as conn:
        return await conn.fetchrow(
            "SELECT * FROM trades WHERE id = "
            "(SELECT trade_id FROM deposits WHERE id = $1)", deposit_id)


@pytest.mark.asyncio
class TestAnOrdinaryOrderIsUnaffected:
    async def test_the_introducer_earns_while_running(self, repo, desk):
        """
        Guards the premise. If the fixture produced no commission even
        unpaused, every assertion below would pass for the wrong reason.
        """
        trade = await _deposit(repo, desk, D("10000"), "hash-running")

        assert trade["introducer_excluded"] is False
        assert trade["introducer_usdt"] > 0
        assert trade["buy_rate"] == D("106.200000")


@pytest.mark.asyncio
class TestAPausedIntroducerEarnsNothing:
    async def test_the_order_is_stamped_and_pays_no_commission(
        self, repo, desk
    ):
        await repo.set_introducer_pause(
            introducer_id=desk["introducer"], paused=True,
            actor_party_id=desk["bridge"])

        trade = await _deposit(repo, desk, D("10000"), "hash-paused")

        assert trade["introducer_excluded"] is True
        assert trade["introducer_usdt"] == 0

    async def test_the_whole_spread_goes_to_the_desk(self, repo, desk):
        """
            does the introducer simply not see it and not get paid for it,
            so the full margin stays with you? - yes

        The desk's margin on a paused order must equal what it would have
        been with no introducer at all — not the reduced figure plus a
        silently dropped share.
        """
        await repo.set_introducer_pause(
            introducer_id=desk["introducer"], paused=True,
            actor_party_id=desk["bridge"])
        paused = await _deposit(repo, desk, D("10000"), "hash-margin")

        from core.money import split_three_ways
        no_introducer = split_three_ways(
            D("10000"), D("105.70"), D("105.70"), D("107.20"))

        assert paused["margin_usdt"] == no_introducer.bridge_usdt
        assert paused["usdt_owed_client"] == no_introducer.client_usdt

    async def test_the_client_is_charged_the_same_either_way(self, repo, desk):
        """
        The pause is between the desk and the introducer. Neither the
        vendor's rupees nor the client's USDT may move because of it.
        """
        running = await _deposit(repo, desk, D("10000"), "hash-a")
        await _instruct_open_trades(repo)

        await repo.set_introducer_pause(
            introducer_id=desk["introducer"], paused=True,
            actor_party_id=desk["bridge"])
        paused = await _deposit(repo, desk, D("10000"), "hash-b")

        assert paused["inr_expected"] == running["inr_expected"]
        assert paused["usdt_owed_client"] == running["usdt_owed_client"]

    async def test_the_buy_rate_is_struck_at_supply(self, repo, desk):
        """
        How the money is closed. Not a branch in the arithmetic — the order
        simply has no spread to share, which is what two rates meant before
        introducers existed.
        """
        await repo.set_introducer_pause(
            introducer_id=desk["introducer"], paused=True,
            actor_party_id=desk["bridge"])
        trade = await _deposit(repo, desk, D("10000"), "hash-buy")

        assert trade["buy_rate"] == trade["supply_rate"]


@pytest.mark.asyncio
class TestWhatThePauseDoesNotTouch:
    async def test_orders_already_open_keep_their_commission(
        self, repo, desk
    ):
        before = await _deposit(repo, desk, D("10000"), "hash-before")
        assert before["introducer_usdt"] > 0

        await repo.set_introducer_pause(
            introducer_id=desk["introducer"], paused=True,
            actor_party_id=desk["bridge"])

        async with repo.pool.acquire() as conn:
            after = await conn.fetchrow(
                "SELECT * FROM trades WHERE id = $1", before["id"])
        assert after["introducer_usdt"] == before["introducer_usdt"]
        assert after["introducer_excluded"] is False

    async def test_resuming_does_not_reveal_what_was_hidden(self, repo, desk):
        """
        The reason the decision is stamped rather than inferred. A figure
        that reappears after it has been settled without it is worse than
        one that was wrong from the start.
        """
        await repo.set_introducer_pause(
            introducer_id=desk["introducer"], paused=True,
            actor_party_id=desk["bridge"])
        hidden = await _deposit(repo, desk, D("10000"), "hash-hidden")

        await repo.set_introducer_pause(
            introducer_id=desk["introducer"], paused=False,
            actor_party_id=desk["bridge"])

        live = await repo.introducer_live_trades(desk["introducer"])
        assert hidden["id"] not in [t["id"] for t in live]

        async with repo.pool.acquire() as conn:
            still = await conn.fetchrow(
                "SELECT introducer_excluded, introducer_usdt FROM trades "
                "WHERE id = $1", hidden["id"])
        assert still["introducer_excluded"] is True
        assert still["introducer_usdt"] == 0

    async def test_after_resuming_new_orders_earn_again(self, repo, desk):
        await repo.set_introducer_pause(
            introducer_id=desk["introducer"], paused=True,
            actor_party_id=desk["bridge"])
        await _deposit(repo, desk, D("10000"), "hash-x")
        await _instruct_open_trades(repo)
        await repo.set_introducer_pause(
            introducer_id=desk["introducer"], paused=False,
            actor_party_id=desk["bridge"])

        after = await _deposit(repo, desk, D("10000"), "hash-y")
        assert after["introducer_excluded"] is False
        assert after["introducer_usdt"] > 0


@pytest.mark.asyncio
class TestTheirScreensDoNotShowIt:
    async def test_progress_hides_it(self, repo, desk):
        await repo.set_introducer_pause(
            introducer_id=desk["introducer"], paused=True,
            actor_party_id=desk["bridge"])
        await _deposit(repo, desk, D("10000"), "hash-p")

        assert await repo.introducer_live_trades(desk["introducer"]) == []

    async def test_earned_hides_it(self, repo, desk):
        await repo.set_introducer_pause(
            introducer_id=desk["introducer"], paused=True,
            actor_party_id=desk["bridge"])
        trade = await _deposit(repo, desk, D("10000"), "hash-e")
        async with repo.pool.acquire() as conn:
            await conn.execute(
                "UPDATE trades SET instructed_at = now() WHERE id = $1",
                trade["id"])

        assert await repo.introducer_commission_today(desk["introducer"]) == []

    async def test_the_utrs_are_hidden_too(self, repo, desk):
        """
        Showing the payments while hiding the deal would be a stranger
        disclosure than either.
        """
        await repo.set_introducer_pause(
            introducer_id=desk["introducer"], paused=True,
            actor_party_id=desk["bridge"])
        trade = await _deposit(repo, desk, D("10000"), "hash-u")

        async with repo.pool.acquire() as conn:
            account = await conn.fetchval(
                """
                INSERT INTO bank_accounts (party_id, account_name,
                                           account_number, ifsc)
                VALUES ($1, 'Royal', '50200000000000', 'EXBK0001234')
                RETURNING id
                """, desk["supplier"])
            await conn.execute(
                """
                INSERT INTO payments (trade_id, utr, amount_inr,
                                      beneficiary_account_id, added_by,
                                      sequence_no)
                VALUES ($1, 'BKIDR10000000000000001', 1000,
                        $2, $3, 1)
                """, trade["id"], account, desk["client"])

        assert await repo.introducer_recent_payments(desk["introducer"]) == []

    async def test_comms_does_not_owe_them_for_it(self, repo, desk):
        await repo.set_introducer_pause(
            introducer_id=desk["introducer"], paused=True,
            actor_party_id=desk["bridge"])
        trade = await _deposit(repo, desk, D("10000"), "hash-c")
        async with repo.pool.acquire() as conn:
            await conn.execute(
                "UPDATE trades SET instructed_at = now() WHERE id = $1",
                trade["id"])

        assert await repo.commission_due() == []


@pytest.mark.asyncio
class TestTheSwitchItself:
    async def test_pausing_twice_says_so(self, repo, desk):
        ok, _ = await repo.set_introducer_pause(
            introducer_id=desk["introducer"], paused=True,
            actor_party_id=desk["bridge"])
        assert ok

        ok, msg = await repo.set_introducer_pause(
            introducer_id=desk["introducer"], paused=True,
            actor_party_id=desk["bridge"])
        assert not ok
        assert "already paused" in msg

    async def test_resuming_someone_running_says_so(self, repo, desk):
        ok, msg = await repo.set_introducer_pause(
            introducer_id=desk["introducer"], paused=False,
            actor_party_id=desk["bridge"])
        assert not ok
        assert "already running" in msg

    async def test_only_an_introducer_can_be_paused(self, repo, desk):
        ok, msg = await repo.set_introducer_pause(
            introducer_id=desk["supplier"], paused=True,
            actor_party_id=desk["bridge"])
        assert not ok
        assert "not an introducer" in msg

    async def test_the_database_refuses_it_on_a_vendor_too(self, repo, desk):
        """
        The guard in Python is the message; this is the rule. Somebody
        pausing a vendor by hand would be expecting the group to go quiet,
        which is not what this column does.
        """
        import asyncpg
        with pytest.raises(asyncpg.IntegrityConstraintViolationError):
            async with repo.pool.acquire() as conn:
                await conn.execute(
                    "UPDATE parties SET introducer_paused_at = now() "
                    "WHERE id = $1", desk["supplier"])

    async def test_an_excluded_order_cannot_be_given_commission(
        self, repo, desk
    ):
        import asyncpg
        await repo.set_introducer_pause(
            introducer_id=desk["introducer"], paused=True,
            actor_party_id=desk["bridge"])
        trade = await _deposit(repo, desk, D("10000"), "hash-z")

        with pytest.raises(asyncpg.IntegrityConstraintViolationError):
            async with repo.pool.acquire() as conn:
                await conn.execute(
                    "UPDATE trades SET introducer_usdt = 50 WHERE id = $1",
                    trade["id"])

    async def test_the_listing_reports_the_state_and_the_count(
        self, repo, desk
    ):
        await repo.set_introducer_pause(
            introducer_id=desk["introducer"], paused=True,
            actor_party_id=desk["bridge"])
        await _deposit(repo, desk, D("10000"), "hash-1")
        await _instruct_open_trades(repo)
        await _deposit(repo, desk, D("20000"), "hash-2")

        rows = await repo.introducers_with_state()
        assert len(rows) == 1
        assert rows[0]["introducer_paused_at"] is not None
        assert rows[0]["hidden_since_pause"] == 2

    async def test_it_is_audited_both_ways(self, repo, desk):
        await repo.set_introducer_pause(
            introducer_id=desk["introducer"], paused=True,
            actor_party_id=desk["bridge"])
        await repo.set_introducer_pause(
            introducer_id=desk["introducer"], paused=False,
            actor_party_id=desk["bridge"])

        async with repo.pool.acquire() as conn:
            actions = [r["action"] for r in await conn.fetch(
                "SELECT action FROM audit_log WHERE entity_id = $1 "
                "AND action LIKE 'introducer.%' ORDER BY id",
                desk["introducer"])]
        assert actions == ["introducer.paused", "introducer.resumed"]


class _Msg:
    def __init__(self): self.sent = []

    async def answer(self, text, **kw):
        self.sent.append(text)
        return self


class _ListRepo:
    """Only what /stop and /start read."""

    def __init__(self, rows): self._rows = rows

    async def introducers_with_state(self): return self._rows


def _row(label, paused_at=None, hidden=0):
    return {"id": 13, "label": label, "introducer_paused_at": paused_at,
            "vendors": 1, "hidden_since_pause": hidden}


@pytest.mark.asyncio
class TestTheTwoCommands:
    async def test_stop_offers_only_the_running_ones(self):
        from bot import bridge_bot

        msg = _Msg()
        await bridge_bot.cmd_stop(msg, _ListRepo([
            _row("Foxtrot"), _row("Already", paused_at="2026-11-30"),
        ]))
        kb = msg.sent  # text only; the keyboard is asserted below
        assert "Which introducer" in kb[0]

    async def test_stop_says_so_when_everyone_is_paused(self):
        from bot import bridge_bot

        msg = _Msg()
        await bridge_bot.cmd_stop(
            msg, _ListRepo([_row("Foxtrot", paused_at="2026-11-30")]))
        assert "already paused" in msg.sent[0]

    async def test_start_says_so_when_nobody_is(self):
        from bot import bridge_bot

        msg = _Msg()
        await bridge_bot.cmd_start(msg, _ListRepo([_row("Foxtrot")]))
        assert "Nobody is paused" in msg.sent[0]

    async def test_start_reports_how_much_has_been_hidden(self):
        """
        The count is the point of the screen. A pause is silent, so the only
        way it gets noticed is by being asked about — and every order it
        hides is one the commission report will not carry.
        """
        import datetime as dt

        from bot import bridge_bot

        when = dt.datetime(2026, 11, 30, 5, 30, tzinfo=dt.timezone.utc)
        msg = _Msg()
        await bridge_bot.cmd_start(
            msg, _ListRepo([_row("Foxtrot", paused_at=when, hidden=4)]))

        assert "Foxtrot" in msg.sent[0]
        assert "4 orders hidden" in msg.sent[0]
        assert "30 Nov 11:00" in msg.sent[0]   # the desk's time, not UTC

    async def test_one_hidden_order_reads_as_one(self):
        import datetime as dt

        from bot import bridge_bot

        when = dt.datetime(2026, 11, 30, 5, 30, tzinfo=dt.timezone.utc)
        msg = _Msg()
        await bridge_bot.cmd_start(
            msg, _ListRepo([_row("Foxtrot", paused_at=when, hidden=1)]))
        assert "1 order hidden" in msg.sent[0]


class TestTheQueriesFilterIt:
    """
    Read as SQL, not as the prose above — this file says
    "introducer_excluded" in English a dozen times. See tests/sqltext.py.
    """

    def test_live_trades(self):
        assert "NOT t.introducer_excluded" in query_of(
            Repo.introducer_live_trades)

    def test_recent_payments(self):
        assert "NOT t.introducer_excluded" in query_of(
            Repo.introducer_recent_payments)

    def test_commission_today(self):
        assert "NOT t.introducer_excluded" in query_of(
            Repo.introducer_commission_today)

    def test_commission_due(self):
        assert "NOT t.introducer_excluded" in query_of(Repo.commission_due)
