"""
/summary says which account the money went into.

THE REQUEST (Bridge, 4 December 2026)

    i need an addition to my summary also, i need to see the account it was
    sent from ... just the name of the account will be fine, but this will
    assist massively

    /summary and the account they chose to send to

WHY IT MATTERS MORE THAN IT SOUNDS

The day before, one physical bank account was registered four times across
four vendors under four spellings of one company name. Slips carrying one
spelling were booked to one vendor while /collect, set three times against
the other, was never consulted. He moved eleven payments by hand,
₹2,657,900, over two hours — and the thing he could not see at any point
was which account a payment had landed in.

    im still moving these manually
    if the other vendor sees a slip disappear this is a BIG PROBLEM

PER ACCOUNT, NOT ONE NAME PER ORDER

An order can collect into more than one: a vendor registers several and the
client pays whichever was issued. One name would be the first, or the
newest, or whichever the query happened to return — and it would be right
most of the time, which is the kind of wrong that gets believed.

So each account is named with what went into it. "Which account" and "how
much went there" are the same question once there is more than one.

AN ORDER WITH NOTHING IN IT STILL NAMES ONE

The account the instruction asked for, marked as nothing yet. Otherwise an
order waiting on its first rupee prints no account at all, which reads as
"no account set" — and that was a real fault three days earlier, when
RAJO7 genuinely had none.
"""

import inspect
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from bot import bridge_bot  # noqa: E402
from tests.sqltext import strip_python_comments  # noqa: E402

SRC = strip_python_comments(inspect.getsource(bridge_bot.summary_supplier))


class TestItAsksForTheAccount:
    """
    Read with the comments stripped — the prose above and in the handler
    names bank_accounts and beneficiary_account_id while explaining them.
    Seventh time in this project; see tests/sqltext.py.
    """

    def test_it_joins_the_account_a_payment_went_to(self):
        assert "beneficiary_account_id" in SRC
        assert "b.account_name" in SRC

    def test_it_groups_by_account_rather_than_taking_one(self):
        assert "GROUP BY p.trade_id, b.account_name" in SRC

    def test_it_sums_what_went_into_each(self):
        assert "SUM(p.amount_inr)" in SRC

    def test_it_falls_back_to_the_issued_account(self):
        """
        An order with no payments yet still names the account the client
        was told to use.
        """
        assert "payment_slots" in SRC
        assert "nothing yet" in SRC

    def test_it_is_scoped_to_the_supplier_being_asked_about(self):
        """
        Both extra queries filter on the same supplier. Without it the
        summary for one vendor would carry another's accounts.
        """
        assert SRC.count("t.supplier_id = $1") >= 2


class TestTheFiguresThatWereAlreadyThere:
    # Renamed from TestTheExistingFigures... — that name was 34
    # characters beginning with T, which is the exact shape of a
    # TRON address, and test_no_live_data_committed flagged it as a
    # leaked wallet. The guard was right to be blunt; the name moved.
    """
    Guards the premise. The account line is an addition; losing a figure
    while adding one would be a worse trade than not adding it.
    """

    def test_the_four_figures_are_still_there(self):
        for label in ("USDT received", "INR expected", "Collected",
                      "Outstanding"):
            assert label in SRC, label

    def test_the_client_is_still_named(self):
        """
        /summary is the Bridge's own screen, so naming the client here is
        correct — the disclosure rules are about counterparty screens.
        """
        assert "client_label" in SRC

    def test_only_live_orders_are_listed(self):
        assert "t.status IN ('open', 'awaiting_payment')" in SRC


class TestTheWording:
    def test_a_single_account_is_one_line(self):
        """
        The ordinary case must not become a list of one.
        """
        assert "len(paid_into) == 1" in SRC

    def test_several_accounts_are_broken_out(self):
        assert "for row in paid_into" in SRC


# --------------------------------------------------------------------------
# Behavioural. The source scans above passed two mutations that gutted the
# feature — one emptying the account list so nothing printed, one removing
# the supplier scope so every vendor's accounts leaked in. A test that reads
# the source proves the lines exist, not that they do anything.

from contextlib import asynccontextmanager  # noqa: E402
from decimal import Decimal as D  # noqa: E402

import pytest  # noqa: E402


class _Conn:
    """
    Answers each of the handler's three queries by what it asks for.

    Keyed on text that the handler must send for the feature to work at
    all, so a mutation that drops a clause lands in the wrong branch and
    gets the wrong rows — which is how the scope mutation is caught.
    """

    def __init__(self, trades, accounts, slots, supplier_seen):
        self._trades, self._accounts = trades, accounts
        self._slots, self._seen = slots, supplier_seen

    async def fetch(self, sql, *args):
        scoped = "t.supplier_id = $1" in sql
        self._seen.append(scoped)

        if "payment_slots" in sql:
            return self._slots
        if "b.account_name" in sql:
            # Without the supplier filter this query returns everything,
            # including another vendor's accounts.
            return self._accounts if scoped else self._accounts + [
                {"trade_id": 1, "account_name": "SOMEONE ELSE LTD",
                 "paid": D("999999")},
            ]
        return self._trades


class _Repo:
    def __init__(self, trades, accounts, slots):
        self.supplier_scoped = []
        self._conn = _Conn(trades, accounts, slots, self.supplier_scoped)

    class _Pool:
        def __init__(self, conn): self._conn = conn

        @asynccontextmanager
        async def acquire(self):
            yield self._conn

    @property
    def pool(self):
        return self._Pool(self._conn)


class _Call:
    data = "sum:10"

    class _M:
        def __init__(self): self.texts = []
        async def edit_text(self, t, **kw): self.texts.append(t)

    def __init__(self): self.message = self._M()
    async def answer(self, *a, **kw): pass


def _trade(**kw):
    base = {"id": 1, "reference": "SKAT3", "usdt_received": D("19774"),
            "inr_expected": D("6319402"), "status": "awaiting_payment",
            "client_label": "Client A", "paid": D("2657900")}
    base.update(kw)
    return base


@pytest.mark.asyncio
class TestWhatItActuallyPrints:
    async def _render(self, accounts, slots=()):
        repo = _Repo([_trade()], list(accounts), list(slots))
        call = _Call()
        await bridge_bot.summary_supplier(call, repo)
        return call.message.texts[0], repo

    async def test_one_account_is_named(self):
        text, _ = await self._render([
            {"trade_id": 1, "account_name": "Royal trading company",
             "paid": D("2657900")},
        ])
        assert "Royal trading company" in text

    async def test_two_accounts_are_both_named_with_their_amounts(self):
        """
        The case one name would get wrong. An order collecting into two
        accounts must say so, and say how much went to each.
        """
        text, _ = await self._render([
            {"trade_id": 1, "account_name": "Royal trading company",
             "paid": D("2000000")},
            {"trade_id": 1, "account_name": "SUPER TRADING COMPANY",
             "paid": D("657900")},
        ])
        assert "Royal trading company" in text
        assert "SUPER TRADING COMPANY" in text
        assert "2,000,000" in text
        assert "657,900" in text

    async def test_nothing_collected_names_what_was_asked_for(self):
        text, _ = await self._render(
            [], slots=[{"trade_id": 1, "account_name": "Royal trading company"}])
        assert "Royal trading company" in text
        assert "nothing yet" in text

    async def test_the_existing_figures_still_print(self):
        text, _ = await self._render([
            {"trade_id": 1, "account_name": "Royal trading company",
             "paid": D("2657900")},
        ])
        assert "SKAT3" in text
        assert "6,319,402" in text      # expected
        assert "2,657,900" in text      # collected
        assert "3,661,502" in text      # outstanding

    async def test_both_account_queries_are_scoped_to_the_supplier(self):
        """
        Catches the scope mutation: unscoped, the stub returns another
        vendor's account and it reaches the screen.
        """
        text, repo = await self._render([
            {"trade_id": 1, "account_name": "Royal trading company",
             "paid": D("2657900")},
        ])
        assert "SOMEONE ELSE LTD" not in text
        assert all(repo.supplier_scoped), "a query ran without the supplier"
