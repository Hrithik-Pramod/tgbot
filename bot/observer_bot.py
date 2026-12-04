"""
A vendor's collections, for the people running them.

    can we set up a group that only allows them to see notifications of UTRS
    and when completed these are created under vendor group, so run offs
    — Bridge, 3 December 2026

WHAT THEY SEE

Rupees arriving, and a line when a deal finishes. Each payment as it lands:
its UTR, its amount, which deal it belongs to, and how much that deal has
taken so far.

WHAT THEY DO NOT SEE, AND WHY EACH ONE IS ABSENT

    the deposit in USDT          the size of the deal
    the rates                    what the desk buys and sells at
    the margin                   what the desk makes
    the introducer's share       that there is an introducer at all
    the client                   who the Bridge deals with
    what is OUTSTANDING          the size of the deal, again

The last is the one that looks harmless. "₹2,657,900 of ₹6,319,402" tells a
reader the deal is worth six million rupees; the UTRs alone tell them only
what has arrived. Outstanding and expected are the two figures that give the
position away, so neither is here — not on a payment, not on completion.

On 11 September 2026 a list went out reading "Supplier A — ..." and told a
counterparty the shape of the book. Every disclosure rule in this project
dates from that afternoon, and this module is written to be given LESS than
a vendor rather than a vendor with screens hidden: a reader whose rights are
"the vendor's, minus things" drifts back towards the vendor's as features
are added.

WHAT THEY MAY DO

Nothing. There is no command here that changes a figure, and no state. The
module is three queries and a formatter.
"""

from __future__ import annotations

import logging

from aiogram import Router
from aiogram.filters import Command
from aiogram.types import Message

from core.clock import fmt_when
from core.money import fmt_inr

log = logging.getLogger(__name__)
router = Router()


def render_payment_line(*, utr: str, amount_inr, reference: str,
                        collected_inr, when=None) -> str:
    """
    One payment, as a run-off may read it.

    The deal reference is included because it is what they and the desk say
    to each other on the phone — and it is the vendor's own deal number,
    which the vendor already knows. It carries no economics.

    `collected_inr` is the running total ON THAT DEAL. Deliberately not a
    percentage and not a figure out of a total: both state the size of the
    deal, which is exactly what this group may not learn.
    """
    head = f"{fmt_when(when)}   " if when is not None else ""
    return (
        f"{head}₹{fmt_inr(amount_inr)}   {utr}\n"
        f"   {reference}   ₹{fmt_inr(collected_inr)} collected so far"
    )


def render_completion(*, reference: str, collected_inr) -> str:
    """
    A deal finished.

    Says what came in and stops. "Fully collected" would be the natural
    wording and is a disclosure: it tells them the total they just watched
    arrive IS the whole deal, which is the size of the deal.
    """
    return (
        f"{reference} is complete.\n\n"
        f"₹{fmt_inr(collected_inr)} collected in total.\n\n"
        "Nothing further is expected on this one."
    )


@router.message(Command("utrs"))
async def cmd_utrs(message: Message, party, repo) -> None:
    """
    The payments received so far, newest last.

    On demand as well as pushed, because a pushed message scrolls away and
    somebody joining the group mid-morning has seen none of them.
    """
    rows = await repo.observer_recent_payments(party["id"], limit=30)
    if not rows:
        await message.answer("No payments recorded yet.")
        return

    lines = ["Payments received.", ""]
    for r in rows:
        lines.append(render_payment_line(
            utr=r["utr"], amount_inr=r["amount_inr"],
            reference=r["reference"], collected_inr=r["collected_inr"],
            when=r["created_at"],
        ))
    await message.answer("\n".join(lines))


@router.message(Command("today"))
async def cmd_today(message: Message, party, repo) -> None:
    """
    What has come in today, and how many payments made it up.

    A total with no denominator. The count is included because it is the
    thing a run-off is actually tracking — how many transfers they have put
    through — and it says nothing about the deal.
    """
    row = await repo.observer_today(party["id"])
    count = (row or {}).get("payments") or 0
    total = (row or {}).get("total_inr") or 0

    if not count:
        await message.answer("Nothing received today.")
        return

    await message.answer(
        f"Today: ₹{fmt_inr(total)} across "
        f"{count} payment{'' if count == 1 else 's'}."
    )
