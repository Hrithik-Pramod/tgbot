"""
Two orders on one account is the Bridge's question, however the slip spells it.

WHAT IT COST — 3 DECEMBER 2026

Two vendors held the same collection account, registered under two spellings
of one company name: "Royal trading company" and "Royal Trading 2.0". Every
slip from the client carried the first spelling.

    Collect is not working now
    i have set command 3 times, but it still not doing it
    if you can change so that collect is collecting on skates then this is
    all i need
    — Bridge, 11:45-11:59

    im still moving these manually
    if the other vendor sees a slip disappear this is a BIG PROBLEM
    — Bridge, 12:34-12:53

He moved eleven payments by hand, ₹2,657,900, across two hours.

WHY /collect COULD NOT WIN

match_beneficiary resolved the slip's name to exactly one bank_accounts row
— the first vendor's — and that row carries its own trade. A clean name
match settled it outright, so the shared-account branch never ran, and
/collect is only ever read inside that branch. The path row sat active and
unconsulted.

Setting it again could not help. Nothing about the name was ambiguous; the
ACCOUNT was.

THE RULE THIS FILE PINS

The client pays an account, not a name. If more than one order is collecting
into that physical account — same number, same IFSC — the slip cannot say
which order it belongs to whatever it is spelled, and the question is the
Bridge's. Asked of the ledger, not of the text.

WHAT IT MUST NOT CHANGE

One live order on the account is still decided by the name, with no question
asked. Two vendors at two DIFFERENT banks under one holder's name is still
the client's question to answer — they know which bank they paid, and the
last four digits tell them apart (13 September 2026).
"""

import inspect
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from bot import client_bot  # noqa: E402
from tests.sqltext import strip_python_comments  # noqa: E402


SRC = strip_python_comments(
    inspect.getsource(client_bot.handle_client_payment_message)
    if hasattr(client_bot, "handle_client_payment_message")
    else inspect.getsource(client_bot)
)


class TestTheLedgerDecidesNotTheText:
    """
    Asserted on the code with comments stripped — this file names
    live_trades_on_account and /collect in prose repeatedly, and a scan of
    the raw source would match the explanation rather than the logic. Sixth
    time in this project; see tests/sqltext.py.
    """

    def test_a_resolved_row_is_still_checked_against_the_account(self):
        assert "live_trades_on_account" in SRC, (
            "a clean name match settles the payment outright again, so a "
            "second order on the same account is invisible"
        )

    def test_it_counts_orders_rather_than_names(self):
        assert "len(on_account) > 1" in SRC

    def test_the_key_is_the_number_and_the_ifsc(self):
        assert 'row["account_number"]' in SRC
        assert 'row["ifsc"]' in SRC

    def test_it_hands_the_key_down_rather_than_re_deriving_it(self):
        """
        shared_account_for needs two NAME candidates to return a key. That
        is the question this fix exists to stop depending on, so the caller
        passes what it already knows.
        """
        assert "key=shared_key" in SRC

    def test_the_shared_handler_accepts_a_key(self):
        sig = inspect.signature(client_bot._place_on_shared_account)
        assert "key" in sig.parameters
        assert sig.parameters["key"].default is None

    def test_a_passed_key_wins_over_the_name(self):
        body = strip_python_comments(
            inspect.getsource(client_bot._place_on_shared_account))
        assert "key = key or shared_account_for" in body, (
            "the name is still being asked first, so a caller that already "
            "resolved the account is overruled by the spelling"
        )


# --------------------------------------------------------------------------
# Behavioural: the source scans above only prove the lines are there.

from decimal import Decimal as D  # noqa: E402

import pytest  # noqa: E402

# ONE name candidate, deliberately. This is the situation that broke:
# the other vendor's copy of the same account is spelled differently, so a
# name-based search finds exactly one row and concludes there is nothing to
# decide. shared_account_for returns None on this list.
ONE_SPELLING = [
    {"id": 50, "account_name": "royal trading company",
     "account_number": "50200000000000", "ifsc": "XXXX0000000",
     "trade_id": 101},
]

KEY = ("50200000000000", "XXXX0000000")


class _Msg:
    class _Chat:
        id = 1
    chat = _Chat()
    message_id = 2

    def __init__(self): self.sent = []
    async def answer(self, t, **kw): self.sent.append(t)
    async def reply(self, t, **kw): self.sent.append(t)
    async def react(self, r): pass


class _P:
    utr = "BKIDR10000000000000001"
    amount_inr = D("220000")
    beneficiary = "royal trading company"


class _Notifier:
    def __init__(self): self.asked = []
    async def ask_which_order(self, **kw): self.asked.append(kw)
    async def check_completion(self, tid): return False
    async def check_near_completion(self, tid): return None


class _Repo:
    def __init__(self, trades, path_trade_id=None):
        self.trades = trades
        self.path_trade_id = path_trade_id
        self.added = []
        self.held = []
        self.audits = []

    async def live_trades_on_account(self, **kw): return list(self.trades)

    async def collection_path(self, **kw):
        if self.path_trade_id is None:
            return None
        return {"trade_id": self.path_trade_id}

    async def add_payment(self, **kw):
        self.added.append(kw)
        return True, "Recorded."

    async def release_held_payments(self, utrs): return 0

    async def hold_payment(self, **kw):
        self.held.append(kw)
        return True, 1

    async def audit_standalone(self, **kw): self.audits.append(kw)


def _order(tid, supplier_id, collected=D(0), expected=D("6319402")):
    return {"id": tid, "account_id": 50, "supplier_id": supplier_id,
            "collected": collected, "inr_expected": expected,
            "reference": f"REF{tid}", "opened_at": None,
            "outstanding": expected - collected, "vendor": "A VENDOR"}


@pytest.mark.asyncio
class TestTheKeyIsWhatMakesItReachable:
    async def test_without_a_key_the_single_spelling_decides_nothing(self):
        """
        The old behaviour, pinned so the fix is visibly a change. One name
        candidate means shared_account_for returns None, this handler
        declines, and the caller books the payment on whichever order that
        row happens to carry.
        """
        repo = _Repo([_order(101, 10), _order(102, 14)], path_trade_id=102)
        out = await client_bot._place_on_shared_account(
            _Msg(), _P(), ONE_SPELLING, {"id": 9}, repo, _Notifier())

        assert out is None
        assert repo.added == []

    async def test_with_the_key_the_bridges_choice_is_followed(self):
        """
        The fix. The caller has already established that two orders are
        collecting into this account, so the spelling is irrelevant and the
        /collect answer decides — here, the second vendor's order.
        """
        repo = _Repo([_order(101, 10), _order(102, 14)], path_trade_id=102)
        out = await client_bot._place_on_shared_account(
            _Msg(), _P(), ONE_SPELLING, {"id": 9}, repo, _Notifier(), key=KEY)

        assert out is not None
        assert len(repo.added) == 1
        assert repo.added[0]["trade_id"] == 102, (
            "the payment went to the order whose spelling the slip used, "
            "not the one /collect was set to"
        )

    async def test_the_amount_and_utr_are_carried_through(self):
        repo = _Repo([_order(101, 10), _order(102, 14)], path_trade_id=102)
        await client_bot._place_on_shared_account(
            _Msg(), _P(), ONE_SPELLING, {"id": 9}, repo, _Notifier(), key=KEY)

        assert repo.added[0]["utr"] == _P.utr
        assert repo.added[0]["amount_inr"] == D("220000")

    async def test_with_no_choice_set_it_asks_rather_than_guessing(self):
        """
        Two orders, nothing decided. It must reach the Bridge, not pick one
        — the client cannot answer this and guessing is what put three
        payments on the wrong order on 30 September 2026.
        """
        repo = _Repo([_order(101, 10), _order(102, 14)], path_trade_id=None)
        notifier = _Notifier()
        await client_bot._place_on_shared_account(
            _Msg(), _P(), ONE_SPELLING, {"id": 9}, repo, notifier, key=KEY)

        assert repo.added == []
        assert repo.held or notifier.asked

    async def test_a_stale_choice_is_not_followed(self):
        """
        The path names an order that is no longer live on this account.
        Following it would route money to a finished deal.
        """
        repo = _Repo([_order(101, 10), _order(102, 14)], path_trade_id=999)
        notifier = _Notifier()
        await client_bot._place_on_shared_account(
            _Msg(), _P(), ONE_SPELLING, {"id": 9}, repo, notifier, key=KEY)

        assert all(a["trade_id"] != 999 for a in repo.added)

    async def test_a_single_order_is_never_sent_here_by_the_new_branch(self):
        """
        Asserted on the CALLER's condition, not by driving this handler.

        The first version of this test drove _place_on_shared_account with
        one live order and expected it to record silently. It holds for the
        Bridge instead — deliberately, since the 7 October widening "from
        fewer than two live orders", because the tiebreak can decline for
        reasons that have nothing to do with the count.

        That behaviour is right and is not mine to change. What matters is
        that the new branch cannot reach it: the caller diverts only when
        more than one order is collecting, so a single order still takes
        the ordinary path and is settled by the name without a question.
        """
        src = strip_python_comments(inspect.getsource(client_bot))
        assert "len(on_account) > 1" in src
        assert "len(on_account) >= 1" not in src


class TestWhatStaysAsItWas:
    def test_one_order_on_the_account_is_not_made_a_question(self):
        """
        The guard against over-reach. Only MORE than one live order makes it
        the Bridge's; a single order is still settled silently by the name,
        exactly as before.
        """
        assert "> 1" in SRC
        assert ">= 1" not in SRC.replace(">= 1 ", "")

    def test_an_unmatched_name_still_reaches_the_shared_handler(self):
        """
        The original path is untouched: when the name resolves to nothing,
        _place_on_shared_account is still called and still derives the key
        itself.
        """
        assert "if account_id is None:" in SRC
        assert "_place_on_shared_account" in SRC

    def test_the_client_is_still_never_told_which_vendor(self):
        """
        Standing disclosure rule, 11 September 2026. The new branch must not
        have introduced a vendor name into a client-facing path.
        """
        body = inspect.getsource(client_bot._place_on_shared_account)
        for word in ("supplier_label", "vendor"):
            assert f'f"{word}' not in body
