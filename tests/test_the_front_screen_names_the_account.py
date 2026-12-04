"""
/progress names the account each vendor is collecting into.

THE REQUEST (Bridge, 4 December 2026)

    can you show on front screen before going into specific?

Asked the day after one physical bank account, registered four times under
four spellings of one company name, sent eleven payments to the wrong
vendor. He moved them by hand over two hours, ₹2,657,900.

    im still moving these manually
    if the other vendor sees a slip disappear this is a BIG PROBLEM

/summary tells him which account an order used once he opens it. This is
the screen where two vendors collecting into the same name are side by side
and the collision is visible before anything goes wrong.

WHY payment_slots AND NOT payments

The account an order was ISSUED against exists from the moment the
instruction goes out. Reading the account from payments would name it only
once money had arrived — leaving a blank on exactly the orders he is
chasing, which are the ones with nothing in them.

WHY DISTINCT

Two orders on one vendor usually share an account. The front screen is a
glance, and "Royal trading company, Royal trading company" is noise that
makes the one case that matters — two DIFFERENT names — harder to see.
"""

import inspect
import pathlib
import sys
from decimal import Decimal as D

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import pytest  # noqa: E402

from bot import bridge_bot  # noqa: E402
from db.repo import Repo  # noqa: E402
from tests.sqltext import query_of, strip_python_comments  # noqa: E402

SQL = query_of(Repo.book_progress)
SRC = strip_python_comments(inspect.getsource(bridge_bot))


class TestTheQueryAsksForIt:
    """
    Read as SQL and as code with comments stripped: the prose here and in
    the query names payment_slots and account_name while explaining them.
    Seventh time; see tests/sqltext.py.
    """

    def test_it_reads_the_issued_account(self):
        assert "payment_slots" in SQL
        assert "b.account_name" in SQL

    def test_it_is_distinct(self):
        assert "string_agg(DISTINCT b.account_name" in SQL

    def test_it_is_scoped_to_the_pairing_and_to_live_orders(self):
        assert "t.supplier_id = w.supplier_id" in SQL
        assert "t.client_id = w.client_id" in SQL
        assert "t.status IN ('open','awaiting_payment')" in SQL

    def test_an_empty_result_is_a_blank_not_a_null(self):
        """
        The renderer tests truthiness. A NULL would print "None".
        """
        assert "), '')" in SQL


# --------------------------------------------------------------------------
# Behavioural. Source scans let two mutations through on the /summary
# version of this feature yesterday — the line could be deleted entirely
# and the suite stayed green.


class _Msg:
    def __init__(self): self.sent = []
    async def answer(self, text, **kw):
        self.sent.append(text)
        return self


class _Repo:
    def __init__(self, rows, live=()):
        self._rows, self._live = rows, list(live)

    async def book_progress(self): return self._rows
    async def list_open_trades(self): return self._live


def _row(label, **kw):
    base = {"supplier_label": label, "client_label": "Client A",
            "open_trades": 1, "uninstructed": 0,
            "expected_inr": D("3199997"), "collected_inr": D("300000"),
            "stranded_usdt": D(0), "stranded_inr": D(0),
            "collecting_into": "Royal trading company"}
    base.update(kw)
    return base


async def _render(rows):
    msg = _Msg()
    await bridge_bot.cmd_progress(msg, _Repo(rows))
    return msg.sent[0]


@pytest.mark.asyncio
class TestWhatTheGlanceShows:
    async def test_the_account_is_named(self):
        text = await _render([_row("Raj Only 2.0")])
        assert "Royal trading company" in text

    async def test_two_vendors_on_one_account_are_visible_together(self):
        """
        The case it was asked for. Both names appear, so the collision is
        on screen before a payment goes to the wrong one.
        """
        text = await _render([
            _row("Raj Only 2.0", collecting_into="Royal trading company"),
            _row("Skates", collecting_into="Royal trading company"),
        ])
        assert text.count("Royal trading company") == 2

    async def test_a_vendor_with_nothing_open_shows_no_account(self):
        text = await _render([
            _row("Cloud", open_trades=0, collecting_into="",
                 expected_inr=D(0), collected_inr=D(0)),
        ])
        assert "Nothing open" in text
        assert "Into" not in text

    async def test_the_existing_figures_survive(self):
        """
        The account line is an addition. Losing a figure to gain it would
        be the worse trade.
        """
        text = await _render([_row("Raj Only 2.0")])
        assert "1 trade" in text
        assert "300,000" in text
        assert "3,199,997" in text
        assert "Outstanding" in text
        assert "Outstanding across the book" in text

    async def test_it_sits_above_the_not_yet_issued_warning(self):
        """
        Order matters on a glance screen: the warning is the thing to act
        on, so it stays closest to the figures it explains.
        """
        text = await _render([_row("Dev _KP", uninstructed=1)])
        assert "Into" in text and "not yet issued" in text
        assert text.index("Into") < text.index("not yet issued")

    async def test_a_blank_account_prints_nothing_rather_than_none(self):
        text = await _render([_row("Raj Only 2.0", collecting_into="")])
        assert "None" not in text
        assert "Into" not in text
