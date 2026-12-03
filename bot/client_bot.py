"""
Client bot: /accounts, /add, /done.

This is the surface that produces the summary the client showed us, so the
output here is held to their exact format.

/add captures three things, not two. The original brief asked for amount and
UTR; the real summary the client supplied shows each tranche carrying its
destination account ("to Alpha Traders", "to Alpha Traders Pvt Ltd"), with one
trade's INR split across several of the supplier's accounts. So the beneficiary
is part of every payment.
"""

from __future__ import annotations

import logging
import os

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message,
    ReactionTypeEmoji,
)

from core.money import (
    MoneyError, fmt_inr, fmt_inr_plain, normalise_utr, round_inr, to_decimal,
)
from core.parse import (
    choose_established_path, looks_like_our_own_summary, match_beneficiary,
    parse_payments, shared_account_for,
)
from core.summary import (
    CLIENT_CLOSING_SUMMARY, Payment, render_completion_notice,
    render_supplier_summary, render_trade_summary,
)

log = logging.getLogger(__name__)
router = Router()

# The client asked for the confirmation tap to be removed once the agreed
# labelled format was in place (8 Sep 2026). Kept as a switch rather than
# deleted: turning it back on is an env change, not a rebuild, and this is the
# kind of decision that gets revisited after the first surprise.
REQUIRE_PASTE_CONFIRMATION = (
    os.environ.get("REQUIRE_PASTE_CONFIRMATION", "false").strip().lower()
    in ("1", "true", "yes")
)


class AddPayment(StatesGroup):
    amount = State()
    utr = State()
    account = State()


class PastedPayment(StatesGroup):
    account = State()
    confirm = State()


# THE ONLY STATES THAT OWN A TYPED MESSAGE.
#
# /add asks two questions whose answer IS text: "how much?" and "what is the
# UTR?". While one of those is on screen, a message is that answer and must
# not be read as a fresh payment.
#
# Every other state in this bot is answered by tapping a button. A pasted
# payment arriving while one of those is open does not mean the client is
# answering it — it means they have moved on, which is what people do.
#
# 24 October 2026:
#
#     a trade gets this message, probably edited after by the client, and the
#     rest has the geting a jump choice ... this then stops the bot from
#     working ... because it is waiting for an answer that is not coming from
#     the client
#     — Bridge
#
#     Hi Peter, for your information also I'm having to copy and paste all
#     trades at the moment as they're not getting picked up by the bot
#     — Bridge, 23:47
#
# He was right, and he worked it out from the outside. on_pasted_payment
# opened with `if await state.get_state() is not None: return` — so the
# unanswered "Which account did these go to?" silenced EVERY later slip from
# that person, in that group, indefinitely. No reply, no reaction, no log.
# The client sees the one rule they were given — "no acknowledgement means it
# was not picked up" — and the desk goes back to copying by hand.
#
# The question is not lost by letting the new message through: the money
# behind it is on held_payments, the Bridge is chased about it, and the
# buttons still work if anyone taps them.
_STATES_THAT_OWN_TYPED_TEXT = (AddPayment.amount, AddPayment.utr)


async def _is_answering_a_typed_question(state: FSMContext) -> bool:
    current = await state.get_state()
    return current in {s.state for s in _STATES_THAT_OWN_TYPED_TEXT}


# A slip that named nobody still has to be written down.
#
# 22 October 2026, 18:28:09. A slip arrived carrying a UTR and an amount and
# no beneficiary line at all. The account matched nothing, so both
# account_number and typed_beneficiary went to hold_payment as NULL, and
# held_payments_knows_something refused the row:
#
#     CheckViolationError: new row for relation "held_payments" violates
#     check constraint "held_payments_knows_something"
#
# The constraint is right — a row that knows neither is a row with no question
# in it. What was wrong is that the handler had something to say and said
# None. The slip named no beneficiary; that IS the fact, and recording it is
# more use to the Bridge than a null.
#
# The cost was not the crash. The buttons had already gone out, so the client
# saw a normal-looking question; the exception then killed the rest of the
# handler, which is where the Bridge gets told money is in limbo. Nothing was
# held, nothing was recorded, and nobody was told. The payment only reached
# the ledger because the client happened to paste it again four seconds later.
#
# That is "the bot is not picking up slips", exactly as reported, and it is
# the failure mode held_payments was built on 5 October to end.
NO_BENEFICIARY_ON_SLIP = "(the slip named no beneficiary)"


def _resolved_account_for(staged, matchable) -> tuple:
    """
    The account the bot worked out, if it worked one out, for the hold to
    keep. Returns (account_number, ifsc), or (None, None).

    26 October 2026, 18:20. A client paid ₹200,000 into Royal Trading and
    wrote "ROYALTRAD". The bot read that correctly — the audit shows it
    resolving to account ...7492 — and then held the money like this:

        payment.shared_account_declined   account_number_last4: "7492"
        payment.held                      account_number: null

    It knew the account and then forgot it on the way to the hold, because
    the hold was written for the OTHER kind of failure, where the name
    matched nothing at all.

    The cost is not the lost field. It is that a payment tagged to an
    account can be placed the moment an order opens on that account, and a
    payment tagged to nothing can only ever be placed by hand. BRAV42
    finished at 18:04 and this money arrived at 18:20 — sixteen minutes into
    the gap between two orders, which is where a client who pays in a
    continuous stream always lands.
    """
    key = shared_account_for(staged.get("beneficiary"), matchable)
    if key is None:
        return None, None
    return key


def _typed_or_marker(staged) -> str:
    """
    What the client actually wrote, or an explicit note that they wrote
    nothing. Never empty, never None — hold_payment is entitled to assume the
    caller knows something, and on this path it does.
    """
    typed = (staged.get("beneficiary") or "").strip()
    return typed or NO_BENEFICIARY_ON_SLIP


async def _hold_or_shout(repo, notifier, **kw) -> None:
    """
    Hold one payment. If the row will not go in, say so loudly and carry on
    with the rest — never take the batch down with it.

    One unholdable slip used to abort every hold after it in the same message
    AND the Bridge notification that follows them, which is the worst of both:
    the money is not on the ledger and nobody knows. A hold that fails is a
    serious fault, but it is a fault about ONE payment.
    """
    try:
        await repo.hold_payment(**kw)
    except Exception:
        log.exception("could not hold payment %s — it is NOT recorded",
                      kw.get("utr"))
        if notifier is not None:
            await notifier.to_bridge(
                "A payment could not even be put on the waiting list, so it "
                "is NOT recorded and the usual chase will not find it.\n\n"
                f"  {kw.get('utr')}  ₹{fmt_inr(kw.get('amount_inr'))}\n\n"
                "Add it by hand with /correct once its order is known."
            )


# --------------------------------------------------------------- /accounts

def _account_button(account, among) -> str:
    """
    A button label the client can actually tell apart.

    Two suppliers can register an account in the same holder's name. On
    13 September 2026 a new vendor registered "Girish Kumar Ahirwar" — a name
    another vendor had already registered months of trades against, at a
    different bank and a different number.

    match_account handles that correctly: two candidates means it refuses to
    guess and asks. But asking with two buttons both reading "Girish Kumar
    Ahirwar" is not asking anything. The client picks blind, and a wrong pick
    puts the money against the wrong vendor's trade — the misattribution the
    matching was careful to avoid, arriving through the question instead.

    So a name that is unique among the candidates is shown alone, and one
    that is not carries the last four digits of its account number. The
    client already holds the full number from the payment instruction, so
    this tells them nothing they were not given, and nothing about which
    supplier is behind it.

    THE THIRD RUNG (28 September 2026)

    The last four digits stop helping when the account is genuinely SHARED —
    one multi-collection account registered under three vendors, same name,
    same number. Both buttons then read identically and the client picks
    blind, which is the exact failure the second rung was added to prevent.

    That night two orders were collecting into that one account at the same
    time, ₹1,734,800 and ₹19,400 outstanding. The only thing separating them
    was the amount, so the amount is what the button shows.

    It leaks nothing. The client was instructed to pay each of those figures
    and already holds them; what stays hidden, as ever, is which supplier
    sits behind which.
    """
    name = account["account_name"]

    def same_name(a) -> bool:
        return a["account_name"].strip().lower() == name.strip().lower()

    if sum(1 for a in among if same_name(a)) < 2:
        return name

    number = str(account["account_number"])
    tail = f"{name} ••{number[-4:]}"

    # Does the number actually distinguish it, or is the account shared?
    if sum(1 for a in among
           if same_name(a) and str(a["account_number"]) == number) < 2:
        return tail

    # asyncpg Records raise KeyError for a column the query did not select,
    # and this helper is called from two paths with different queries.
    try:
        outstanding = account["outstanding"]
    except (KeyError, TypeError, IndexError):
        outstanding = None
    if outstanding is None:
        # Nothing left to separate them by. Better an honest duplicate than
        # a confident wrong label.
        return tail
    return f"{tail} — ₹{fmt_inr(outstanding)} left"


async def _log_shared_decision(repo, party, p, matchable, *,
                               account_number=None, reason: str) -> None:
    """
    Write down WHY a payment did not go to the Bridge.

    The unmatched audit row already records every candidate account and
    whether each had an open trade. What it never recorded was the decision
    this branch made — and on 7 October that cost a day. A payment named
    "SUPER TRADING COMPANY" went to the client, when one account registered
    under three vendors should have gone to the Bridge, and the row could not
    say which of four possible reasons applied.

    Four questions, and afterwards the answer is in the row rather than in
    somebody's reconstruction of it.
    """
    try:
        await repo.audit_standalone(
            actor_party_id=party["id"],
            action="payment.shared_account_declined",
            entity_type="payment", entity_id=None,
            detail={
                "utr": p.utr,
                "typed": p.beneficiary,
                "amount_inr": str(p.amount_inr),
                "reason": reason,
                "account_number_last4": (account_number or "")[-4:] or None,
                "candidates_with_same_number": [
                    {"id": a["id"], "name": a["account_name"],
                     "has_open_trade": a["trade_id"] is not None}
                    for a in matchable
                    if account_number
                    and str(a["account_number"]) == account_number
                ],
            },
        )
    except Exception:
        # Diagnostics must never be the reason a payment is not handled.
        log.exception("could not record the shared-account decision")


async def _place_on_shared_account(message, p, matchable, party, repo, notifier,
                                   key=None):
    """
    One account, two vendors. Decide without asking the client.

    Returns (outcome, line), or None when this is not that case — in which
    case the caller carries on exactly as before. Every other kind of
    unmatched name still goes to the client, including two vendors at two
    different banks under one holder's name, which they can answer.

    THREE OUTCOMES

      not this case          None, and nothing has happened
      "recorded"             booked against the order already collecting,
                             because that is what the client is working
                             through (Bridge: "the flow of the original is
                             not interupted")
      "held"                 written to the database and the Bridge is asked

    The outcome is returned, not just a line, because the two mean opposite
    things to the client. Money that is RECORDED gets the same thumbs up as
    any other payment; money that is WAITING has to be said in words. Until
    5 October both produced a block of text, so every payment into a shared
    account read back as though something needed attention:

        Instead of thumbs up it's not sending the every time
        — Bridge, 5 October 2026

    The client is never told there are two orders. They do not know the
    orders exist and it is not theirs to know (11 September disclosure).
    """
    # The caller may already know which physical account this is.
    #
    # shared_account_for answers "is this name ambiguous, and ambiguous
    # because one account is registered to several vendors?" — it needs at
    # least two name candidates to say yes. That is the right question when
    # the NAME is all we have. It is the wrong one when the name resolved
    # cleanly to a row and the account behind that row is nonetheless shared.
    #
    # 3 December 2026: two vendors both held the same collection account,
    # registered under two spellings of one company name. Every
    # slip carried Raj's spelling, matched his row exactly, and was booked to
    # his order — while /collect, set three times to the other order, was
    # never consulted, because this function was never reached.
    #
    #     i have set command 3 times, but it still not doing it
    #     — Bridge, 11:59
    #
    # He moved eleven payments by hand before anyone understood why. So the
    # caller now resolves the account first and hands the key down.
    key = key or shared_account_for(p.beneficiary, matchable)
    if key is None:
        await _log_shared_decision(repo, party, p, matchable,
                                   reason="the name did not resolve to a "
                                          "single shared account")
        return None
    account_number, ifsc = key

    trades = await repo.live_trades_on_account(
        client_id=party["id"], account_number=account_number, ifsc=ifsc,
    )
    if not trades:
        # Nothing live on it at all, so there is no order to put it against
        # and nothing for anyone to choose between.
        await _log_shared_decision(
            repo, party, p, matchable, account_number=account_number,
            reason="no live order on that account",
        )
        return None

    # Widened 7 October 2026, from "fewer than two live orders".
    #
    # The old rule reasoned that with one live order there is nothing to
    # decide, because match_beneficiary's tiebreak would already have picked
    # it. That holds right up until the tiebreak declines for some OTHER
    # reason — and then the question fell through to the CLIENT, who is the
    # one person who cannot answer it. They see one account and one payment;
    # nothing on the slip distinguishes whose order it is.
    #
    # 7 October, 06:36: "SUPER TRADING COMPANY" — one account registered to
    # three vendors, two of them with live orders — was put to the client,
    # with eight buttons including two identical pairs:
    #
    #     This stopped it then all the rest were not read
    #
    # Whatever declined upstream, routing it here is the right answer. The
    # account is shared across vendors, which is the Bridge's rule and the
    # Bridge's call:
    #
    #     yes, do it, but only when 2 vendors are using 1 account, thats the
    #     trigger — Bridge, 1 October 2026
    #
    # With one live order and collection started, choose_established_path
    # still books it silently, so this costs an extra question only when
    # there is a genuine doubt.

    # DIFFERENT SUPPLIER + SAME ACCOUNT = DIFFERENT DEBT.
    #
    # The established path — "the order already collecting into this account
    # is the one the client is working through" — was the Bridge's rule of
    # 1 October, and it is right when the orders belong to ONE vendor
    # splitting a collection. It is wrong across vendors, because then the
    # two orders are two different debts that happen to share a bank account,
    # and being mid-collection on one says nothing about whose the next
    # payment is.
    #
    # 9 October 2026: ₹288,000 for Uncle landed on IndoLondon's SUPA50
    # because SUPA50 was mid-collection and Royal Trading is registered to
    # both. He named the rule himself afterwards:
    #
    #     i think we need a rule to identify the combination, different
    #     supplier + same account = different debt
    #
    # So the shortcut survives only within a single vendor. Across vendors
    # the Bridge decides, every time.
    # HAS HE ALREADY SAID WHICH ORDER THIS ACCOUNT IS COLLECTING FOR?
    #
    # If so, that is the answer, and asking again is the fault being fixed.
    # On 12 October nineteen payments landed on one shared account in three
    # hours and he was asked nineteen times. Two were tapped onto the wrong
    # order and it closed ₹44,090 over:
    #
    #     the bot is asking me everytime to choose ... we cant keep having
    #     this happen mate — Bridge, 12 October 2026
    #
    # His answer is now remembered and followed until the order closes. It
    # is checked against the orders live on THIS account, so a path whose
    # order has moved on cannot route money to it.
    chosen_id = None
    said = await repo.collection_path(
        client_id=party["id"], account_number=account_number, ifsc=ifsc,
    )
    if said is not None and any(t["id"] == said["trade_id"] for t in trades):
        chosen_id = said["trade_id"]
    else:
        # Nobody has decided yet. Within ONE party's orders the established
        # path still decides — that is one debt in two parts and was what
        # the shortcut was written for. Across parties it is two debts
        # sharing a bank account, and only he can say which.
        #
        # Named "owners" rather than anything containing the word this
        # handler is forbidden to mention: a client-facing function must not
        # carry a vendor's name, and the guard that enforces it reads the
        # source. These are ids, never labels.
        # A TRADE IN MOTION FINISHES. 7 November 2026.
        #
        #     so this is the issue, mid trade, another trade on the same
        #     account comes in, and causes a question to be triggered
        #
        #     if neither has started, i would always wait to initiate the
        #     start of one
        #
        #     but on ALL occassions, it has been a trade is midway, another
        #     comes in, and the bot asks where the funds should go, so it
        #     breaks the cycle. i dont want that to happen.
        #
        #     midflow trades complete, unless i trigger a switch on my bot
        #     — Bridge
        #
        # This used to be gated on the two orders belonging to ONE vendor,
        # which is the 9 October narrowing — made after ₹288,000 for Uncle
        # landed on IndoLondon's SUPA50 while SUPA50 was mid-collection.
        #
        # THAT NARROWING IS NOW DOING A JOB SOMETHING ELSE ALREADY DOES.
        #
        # SUPA50 was instructed against KISAN TRADERS. Royal Trading was
        # never part of that deal; it was reachable only because an account
        # resolved to ANY open order of its vendor. Since 9 October every
        # one of these queries requires a payment_slot on THIS account, so
        # an order that was never instructed against it cannot be a
        # candidate here at all. The failure that justified the gate is
        # closed upstream.
        #
        # What the gate costs is what he is describing: a second order
        # opening on an account mid-collection stops the first one dead and
        # every payment becomes a question. Eleven in four hours on
        # 6 November, waiting for him when he woke up.
        #
        # So the shortcut applies across vendors again — but only to an
        # order actually in motion. choose_established_path still requires
        # exactly ONE order that has taken money and is still short; two in
        # flight, or none, and he is asked. "Unless i trigger a switch" is
        # /collect, which outranks this and is checked above.
        #
        # The risk he has accepted, in writing and knowing the history: if
        # the in-flow order is vendor A's and the money was vendor B's, it
        # lands on A. The figures still differ on screen and /correct moves
        # it. That is his call to make and he has made it.
        #
        # Wrapped because the shortcut now reads the FIGURES rather than the
        # vendor ids, so an incomplete row fails here instead of at the
        # `owners` check that used to guard this. The rule it inherits is
        # unchanged: asking costs a tap, assuming costs a misattribution.
        try:
            chosen_id = choose_established_path(trades)
        except (KeyError, TypeError):
            log.warning(
                "could not read the collection figures for the orders on "
                "account ...%s; asking rather than assuming",
                str(account_number)[-4:],
            )
            chosen_id = None

    if chosen_id is not None:
        path = chosen_id
        chosen = next(t for t in trades if t["id"] == path)
        ok, _ = await repo.add_payment(
            trade_id=chosen["id"], utr=p.utr, amount_inr=p.amount_inr,
            beneficiary_account_id=chosen["account_id"],
            added_by=party["id"],
        )
        if not ok:
            # Already on the ledger — the client has pasted it again.
            #
            # This used to return None, which dropped the payment back into
            # the unmatched pile and asked the client WHICH ACCOUNT it went
            # to, for money the bot had recorded hours earlier. The reply
            # then read "account not recognised" directly above "already
            # recorded", which is two contradictory statements about the
            # same payment.
            #
            #     Again peter / From nowhere — Bridge, 8 October 2026
            #
            # PUNBR…8869 was banked on BRAV19 at 14:55 and asked about at
            # 19:25 and again at 19:32. Nothing was wrong with the money. The
            # bot was interrogating the client about its own bookkeeping.
            #
            # A duplicate is a complete answer, not a failure to find one.
            await _log_shared_decision(
                repo, party, p, matchable, account_number=account_number,
                reason="already recorded; reported as a duplicate rather than "
                       "asked about again",
            )
            return "duplicate", "already recorded — not added again"

        # A payment that is recorded is a payment that can finish the trade.
        #
        # This was missed when the branch was written on 1 October, and
        # SUPA43 paid for it the next day: ₹5,644,500 against ₹5,644,500 and
        # the trade still sitting open. Nobody saw a closing summary, the
        # supplier was never released to their next batch, and — the part
        # that costs money — a completed order kept holding the "one order at
        # a time" slot, so the NEXT payment into that account would have
        # landed on it instead of the order it belonged to. That is the
        # SUPA38/BRAV9 misattribution this whole branch exists to prevent,
        # reintroduced by the branch itself.
        #
        # Every other path that writes a payment does this. This one is not
        # special for being quiet.
        #
        # And the same goes for the hold. _record releases what it writes;
        # this path wrote and did not, so a payment that had been held while
        # the Bridge was asked stayed on the waiting list after it landed.
        #
        # 22 October 2026: held row 46 was still open at midnight for
        # ₹390,300 that went on the ledger at 09:59 that morning — asked
        # about at 01:10, recorded through this branch nine hours later,
        # never released. The chase would have gone on asking him about money
        # he had already banked, which is the 8 October fault one level down:
        # the bot interrogating someone about its own bookkeeping.
        await repo.release_held_payments([p.utr])

        if notifier is not None:
            if not await notifier.check_completion(chosen["id"]):
                await notifier.check_near_completion(chosen["id"])

        name = next((a["account_name"] for a in matchable
                     if str(a["account_number"]) == account_number), None)
        return "recorded", (f"to {name}" if name else "recorded")

    # Say what was actually true, not what is usually true. The default this
    # replaces asserted "neither has started collecting" on every hold of
    # this kind, and on 7 November that sentence sent a diagnosis down the
    # wrong road for a day.
    in_flight = sum(
        1 for t in trades
        if (t.get("collected") or 0) > 0
        and (t.get("collected") or 0) < (t.get("inr_expected") or 0)
    )
    held, held_id = await repo.hold_payment(
        client_id=party["id"], utr=p.utr, amount_inr=p.amount_inr,
        account_number=account_number, ifsc=ifsc,
        why=(f"{len(trades)} live orders on this account, {in_flight} "
             f"part-collected; no single order in flow to follow, so the "
             f"Bridge is asked"),
        chat_id=message.chat.id, message_id=message.message_id,
    )
    if not held:
        # Already recorded, or already waiting on an answer. Either way this
        # is not a new question — but it IS a reason the Bridge was not
        # asked, so it is written down with the others.
        await _log_shared_decision(
            repo, party, p, matchable, account_number=account_number,
            reason="already recorded, or already waiting on an answer",
        )
        return None

    if notifier is not None:
        await notifier.ask_which_order(held_id=held_id, utr=p.utr,
                                       amount_inr=p.amount_inr,
                                       account_number=account_number,
                                       trades=trades)
    return "held", "held — being confirmed, nothing further needed from you"


def _render_accounts(accounts) -> list[str]:
    """
    The accounts, and nothing about who is behind them.

    Grouping these under supplier labels told the client how many suppliers
    the Bridge uses and which accounts belong to which — the shape of someone
    else's book, in a counterparty's group (client complaint, 11 September
    2026). The client needs the details to pay; they do not need the structure.
    """
    lines: list[str] = []
    for a in accounts:
        lines.append(a["account_name"])
        lines.append(f"Acc num - {a['account_number']}")
        lines.append(f"Ifsc - {a['ifsc']}")
        lines.append("")
    return lines


@router.message(Command("accounts"))
async def cmd_accounts(message: Message, party, repo) -> None:
    """
    Show the accounts this client can pay into.

    Answering "you have no open trade" to someone asking where to pay reads as
    a broken bot, and is not what they asked (reported 10 Sep 2026) — so with
    nothing open it still lists what is registered.

    No supplier labels anywhere in the output. The client needs the details to
    make a payment; how many suppliers sit behind them, and which account
    belongs to which, is the Bridge's business (client complaint, 11 Sep 2026).
    """
    open_accounts = await repo.open_trade_accounts_for_client(party["id"])
    if open_accounts:
        await message.answer(
            "Accounts you can pay into:\n\n"
            + "\n".join(_render_accounts(open_accounts)).rstrip()
        )
        return

    if await repo.open_trades_for_client(party["id"]):
        await message.answer(
            "No accounts are registered for this supplier yet. "
            "The supplier needs to add one with /account."
        )
        return

    accounts = []
    for s in await repo.suppliers_for_client(party["id"]):
        accounts.extend(await repo.list_bank_accounts(s["id"]))

    if not accounts:
        await message.answer(
            "No accounts have been registered yet. Each supplier adds their "
            "own with /account in their group."
        )
        return

    await message.answer(
        "No trade is open at the moment. Registered accounts:\n\n"
        + "\n".join(_render_accounts(accounts)).rstrip()
    )


# -------------------------------------------------------------------- /add

@router.message(Command("add"))
async def cmd_add(message: Message, state: FSMContext, party, repo) -> None:
    # No trade is chosen here. The account picked at the end decides it, the
    # same way a pasted payment is resolved — one rule, not two.
    if not await repo.open_trades_for_client(party["id"]):
        await message.answer("You have no open trade to add payments to.")
        return

    await state.set_state(AddPayment.amount)
    await message.answer("Amount?")


@router.message(AddPayment.amount)
async def add_amount(message: Message, state: FSMContext) -> None:
    """
    Clients paste straight out of banking apps, so the input arrives with
    commas, spaces, or a rupee sign attached. to_decimal strips all of it.
    """
    try:
        amount = round_inr(to_decimal(message.text or ""))
    except MoneyError:
        await message.answer("I could not read that as an amount. Send just the number.")
        return

    if amount <= 0:
        await message.answer("Amount must be greater than zero.")
        return

    await state.update_data(amount=str(amount))
    await state.set_state(AddPayment.utr)
    await message.answer("UTR?")


@router.message(AddPayment.utr)
async def add_utr(message: Message, state: FSMContext, party, repo) -> None:
    try:
        utr = normalise_utr(message.text or "")
    except MoneyError as exc:
        await message.answer(f"That UTR does not look right: {exc}")
        return

    accounts = await repo.open_trade_accounts_for_client(party["id"])
    if not accounts:
        await message.answer("The supplier has no registered accounts. Cannot continue.")
        await state.clear()
        return

    await state.update_data(utr=utr)
    await state.set_state(AddPayment.account)

    # Account names only — see the note on the pasted-payment keyboard.
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=_account_button(a, accounts),
                              callback_data=f"acct:{a['id']}")]
        for a in accounts
    ])
    await message.answer("Which account did you send it to?", reply_markup=kb)


@router.callback_query(AddPayment.account, F.data.startswith("acct:"))
async def add_account(call: CallbackQuery, state: FSMContext, party, repo,
                      notifier) -> None:
    account_id = int(call.data.split(":", 1)[1])
    data = await state.get_data()

    # The account decides the trade. Resolved here rather than carried in the
    # state, because the client had not yet chosen when the state was written.
    trade_id = None
    for a in await repo.open_trade_accounts_for_client(party["id"]):
        if a["id"] == account_id:
            trade_id = a["trade_id"]
            break

    if trade_id is None:
        await state.clear()
        await call.message.edit_text(
            "That account no longer belongs to an open trade. Nothing recorded."
        )
        await call.answer()
        return

    ok, msg = await repo.add_payment(
        trade_id=trade_id,
        utr=data["utr"],
        amount_inr=to_decimal(data["amount"]),
        beneficiary_account_id=account_id,
        added_by=party["id"],
    )
    await state.clear()

    if not ok:
        # E3: duplicate UTR rejected and the client told why.
        await call.message.edit_text(msg)
        await call.answer()
        return

    # Completion first. A payment that finishes a trade also drags it under the
    # near-completion threshold, so asking in the other order tells the supplier
    # to prepare the next batch and then, immediately, that this one is done.
    if not await notifier.check_completion(trade_id):
        await notifier.check_near_completion(trade_id)

    total = await repo.trade_paid_total(trade_id)
    await call.message.edit_text(
        f"{msg}\nRunning total: ₹{fmt_inr(total)}"
    )
    await call.answer()


# ------------------------------------------------------- pasted payments
#
# Client A's team pastes payments rather than answering prompts, in whatever
# order and formatting they happen to use (client note, 8 Sep 2026). Rather
# than asking them to change how they work, the bot reads what they send.
#
# Registered last so it only sees messages no FSM state claimed.
#
# The `~F.text.startswith("/")` is not cosmetic. aiogram tries handlers in
# registration order, so a bare F.text catch-all swallows every command
# registered below it — /done was defined after this handler and never ran, and
# because "/done" contains no digit the catch-all returned in silence. Filtering
# commands out here makes the order irrelevant, so the next command added to
# this file cannot be broken the same way. See tests/test_handler_order.py.


@router.message(
    (F.text & ~F.text.startswith("/")) | (F.caption & ~F.caption.startswith("/"))
)
async def on_pasted_payment(message: Message, state: FSMContext, party, repo,
                            notifier) -> None:
    if await _is_answering_a_typed_question(state):
        return  # /add asked for this text; its own handler owns the message

    # A button-answered question is still on screen and this is not an answer
    # to it. Abandon it rather than ignoring the payment: the question's money
    # is already held and chased, and a stale keyboard that nobody tapped must
    # never cost the next slip. See _STATES_THAT_OWN_TYPED_TEXT.
    if await state.get_state() is not None:
        log.info(
            "chat %s sent a new payment while a button question was open; "
            "clearing it and reading the payment", message.chat.id,
        )
        await state.clear()

    # Clients send a screenshot of the bank confirmation with the details typed
    # underneath (client question, 10 September 2026). On a photo the details
    # are in `caption` and `text` is None, so filtering on text alone made the
    # bot ignore the message entirely — no reaction, no record, and no way for
    # the sender to tell. The image itself is not needed and is not stored.
    body = message.text or message.caption or ""

    # Every account this client could be paying, each carrying the trade it
    # belongs to. A client can have one trade open per supplier at the same
    # time, so "the" open trade is not a thing that exists — resolving it by
    # recency charged payments to whichever trade happened to start last
    # (live, 11 September 2026). The account identifies the trade.
    # Two different lists, deliberately.
    #
    #   matchable   every active account of every supplier this client is
    #               paired with. Used to RECOGNISE a name the client typed.
    #               They already know who they paid, so reading it back
    #               discloses nothing.
    #
    #   accounts    only suppliers the client has been instructed to pay.
    #               Used for anything the client is SHOWN — the buttons
    #               below, and /accounts. Widening this is what put the
    #               Bridge's whole book in a counterparty's group on
    #               11 September 2026.
    #
    # Collapsing the two cost a day: on 16 September, payments to Barkaati
    # Textile and PRIME PATH ENTERPRISES GGN — both real, active, registered
    # accounts — could not be read, because those suppliers' trades had been
    # cancelled and their accounts fell out of the only list there was.
    matchable = await repo.matchable_accounts_for_client(party["id"])
    accounts = await repo.open_trade_accounts_for_client(party["id"])

    if not matchable:
        # Nothing open. Silence is right for conversation and catastrophic
        # for a payment, so read it before deciding which this is.
        #
        # 15 September 2026: a trade was cancelled at 15:23 and its
        # replacement did not exist until 15:50. The client kept paying
        # throughout. Five payments totalling ₹1,419,016 arrived, were never
        # parsed, never recorded, never acknowledged and never reported — the
        # handler returned here, one line before the parser ran. Nobody knew
        # until the Bridge added up his own list and found it short.
        #
        # This is the ₹902,460 failure of 11 September wearing different
        # clothes: money arriving while the bot has nothing to attach it to.
        # The rule that came out of that one holds here too — the bot may
        # decline to record something, but it may never do so quietly.
        stray = parse_payments(body)
        if stray.payments or stray.saw_utr:
            await message.reply(
                "This has NOT been recorded — there is no open trade to "
                "record it against right now.\n\n"
                "The Bridge has been notified. Send it again once they tell "
                "you the trade is open."
            )
            if notifier is not None:
                lines = [
                    f"  {p.utr}  ₹{fmt_inr(p.amount_inr)}"
                    for p in stray.payments
                ] or ["  (a payment reference, amount unreadable)"]
                await notifier.to_bridge(
                    "A payment arrived with NO OPEN TRADE to record it "
                    "against.\n\n"
                    + "\n".join(lines)
                    + "\n\nNothing has been logged. Open or re-issue the "
                      "trade, then ask the client to send these again."
                )
        return

    # The bot's own summary, pasted back.
    #
    # Left entirely alone. Reading it produces one "payment" per line of a
    # block whose every UTR is already on the ledger — on 16 October that
    # was twenty-two of them in a single second, reported as problems, on
    # the morning the Bridge was asking why slips were not being picked up.
    #
    # Nothing was ever at risk: the duplicate guard refuses them all. But a
    # bot that cries wolf twenty-two times is one nobody can read, and he
    # had to go through every line to find out none of it mattered.
    if looks_like_our_own_summary(body):
        log.info("ignoring a message that is this bot's own summary, "
                 "pasted back in chat %s", message.chat.id)
        return

    result = parse_payments(body)

    if not result.payments:
        # Speak only if a UTR was actually present.
        #
        # This used to fire on any message containing a digit, so the bot
        # answered ordinary conversation — "send 5 lakh by 4" and the like. In
        # the client's live group on 10 September 2026 it replied to nearly
        # everything and their team found it unusable, which is fair: a bot
        # that interrupts a conversation it does not understand is worse than
        # one that says nothing at all.
        #
        # A bank reference is long and distinctive, so its presence is a
        # reliable sign someone was logging a payment rather than talking.
        # Without one, stay quiet. The standing rule still covers it: no
        # acknowledgement means it was not picked up.
        if result.saw_utr and result.problems:
            await message.answer(
                "\n".join(["I could not read that as a payment:", *result.problems])
                + "\n\nSend it as UTR, amount, and the account — or use /add."
            )
        return

    # account id -> row. The account carries its trade, so matching the name
    # resolves both at once — and carries its supplier, so a payment to a
    # vendor with nothing open can be reported by name.
    by_id = {a["id"]: a for a in matchable}

    staged, lines = [], ["Read this as:", ""]
    pending_any = False     # written down, waiting on the Bridge
    recorded_any = False    # put on the ledger just now
    duplicate_any = False   # was already on the ledger before this message
    for p in result.payments:
        account_id = match_beneficiary(p.beneficiary, matchable)
        row = by_id.get(account_id)

        # One account, two vendors, both with an order open.
        #
        # The client cannot answer "which order" — from their side there is
        # one account and one payment, and nothing on the slip distinguishes
        # the two. Asking them produced three payments on the wrong order on
        # 30 September. So this case alone goes to the Bridge instead, who
        # knows which order is which (his request, 1 October 2026).
        #
        # Every other kind of unmatched name is untouched and still asks the
        # client, including two vendors at two different banks under the same
        # holder name — they CAN answer that one.
        # A name that resolved is not the same as an account that is
        # unambiguous.
        #
        # The row carries a trade, so a clean name match used to settle it
        # outright. But the client pays an ACCOUNT, and if more than one
        # order is collecting into that account the slip cannot say which —
        # whatever it is spelled. Two vendors registering one account under
        # two spellings made every slip look decisive and sent it all to
        # whichever vendor's spelling the client happened to type.
        #
        # Asked of the ledger rather than the name: how many live orders are
        # on this physical account. More than one and it is the Bridge's
        # question, which is what /collect answers.
        shared_key = None
        if row is not None:
            on_account = await repo.live_trades_on_account(
                client_id=party["id"],
                account_number=str(row["account_number"]),
                ifsc=str(row["ifsc"]),
            )
            if len(on_account) > 1:
                shared_key = (str(row["account_number"]), str(row["ifsc"]))
                account_id, row = None, None

        if account_id is None:
            placed = await _place_on_shared_account(
                message, p, matchable, party, repo, notifier, key=shared_key
            )
            if placed is not None:
                outcome, line = placed
                if outcome == "held":
                    pending_any = True
                elif outcome == "duplicate":
                    duplicate_any = True
                else:
                    recorded_any = True
                lines.append(p.utr)
                lines.append(fmt_inr_plain(p.amount_inr))
                lines.append(line)
                lines.append("")   # same spacing as every other entry
                continue

        staged.append({
            "utr": p.utr, "amount": str(p.amount_inr), "account_id": account_id,
            "trade_id": row["trade_id"] if row else None,
            # Carried so that a payment held for the Bridge can show him what
            # the client actually typed. The bot's own reading of it is the
            # thing that failed, so his question is "what did they write?"
            "beneficiary": p.beneficiary,
        })
        lines.append(p.utr)
        lines.append(fmt_inr_plain(p.amount_inr))
        if row:
            # The account only. Naming the supplier here tells the client who
            # else the Bridge deals with, which is not theirs to know — the
            # trade is resolved from the account internally and does not need
            # saying out loud (client complaint, 11 September 2026).
            lines.append(f"to {row['account_name']}")
        else:
            lines.append("to ?  (account not recognised)")
            # Log what was actually written.
            #
            # When this happened live on 11 September 2026 the only record was
            # "account not recognised" — the name the client typed was nowhere,
            # so diagnosing it meant asking someone to find the message. The
            # text that failed is the single most useful thing to know, and it
            # costs one line.
            log.warning(
                "unmatched beneficiary %r in chat %s (candidates: %s)",
                p.beneficiary, message.chat.id,
                [a["account_name"] for a in matchable],
            )
            # And to the audit log, because the container log does not last.
            #
            # 19 September 2026: the client pasted "to SUPER TRA" against two
            # identically-named registrations and it went unmatched. By the
            # time anyone looked, four redeploys had recreated the container
            # and every line of that log was gone — so the one question worth
            # answering, whether the tiebreak ran and what it saw, could not
            # be answered at all.
            #
            # A diagnostic that only exists until the next deploy is not a
            # diagnostic on a system that gets deployed several times a day.
            # This is the same rule the ledger already follows: if it matters
            # after the fact, it goes in the database.
            await repo.audit_standalone(
                actor_party_id=party["id"],
                action="payment.unmatched_beneficiary",
                entity_type="party", entity_id=party["id"],
                detail={
                    "typed": p.beneficiary,
                    "utr": p.utr,
                    "amount_inr": str(p.amount_inr),
                    "candidates": [
                        {"id": a["id"], "name": a["account_name"],
                         "has_open_trade": a["trade_id"] is not None}
                        for a in matchable
                    ],
                },
            )
        lines.append("")

    # Everything in this message was settled on the Bridge's side. Nothing is
    # left for the client to confirm or be asked — but WHAT they are told
    # depends on whether their money is on the books or waiting.
    if (pending_any or recorded_any or duplicate_any) and not staged:
        await state.clear()
        if pending_any or duplicate_any:
            # Something is waiting, or something was already counted. Either
            # way a thumbs up would be wrong: a duplicate is never
            # acknowledged silently, because the client has to know that one
            # did not go in a second time (E3).
            if duplicate_any and not pending_any:
                lines.append(
                    "Already counted in the total below. No action needed."
                )
            await message.reply("\n".join(lines))
        else:
            # All of it is recorded. This is an ordinary paid payment and it
            # gets the ordinary acknowledgement — the same thumbs up as every
            # other one. A block of text here reads as though the bot wants
            # something, and on a shared collection account that was every
            # single payment (Bridge, 5 October 2026).
            await _acknowledge(message)
        return

    if len(staged) > 1:
        total = sum(to_decimal(s["amount"]) for s in staged)
        lines.append(f"{len(staged)} payments, total ₹{fmt_inr(total)}")
        lines.append("")

    for problem in result.problems:
        lines.append(f"Note: {problem}")

    # ------------------------------------------------------------------
    # EVERY PAYMENT STANDS ON ITS OWN.
    #
    # Everything below this line used to be all-or-nothing. One slip the bot
    # could not place — a name it did not recognise, or an account whose
    # trade had closed — and the WHOLE message was discarded, including the
    # slips that read perfectly. The handler simply returned.
    #
    # 7 October 2026, after a client pasted a batch:
    #
    #     This stopped it then all the rest were not read
    #     It's missing lots and lots now
    #     i need to find out why this keeps happening mate
    #     — Bridge
    #
    # He thought adding an account had broken something. It had not. The
    # fault was there from the first day and only bites on a MIXED message,
    # so it got steadily more likely as the number of accounts grew and more
    # names became ambiguous.
    #
    # The rule now: what can be recorded is recorded, immediately. Only what
    # genuinely cannot be placed waits, and only that is asked about.
    # ------------------------------------------------------------------
    ready     = [s for s in staged if s["account_id"] and s["trade_id"]]
    homeless  = [s for s in staged if s["account_id"] and not s["trade_id"]]
    unmatched = [s for s in staged if s["account_id"] is None]

    if not homeless and not unmatched:
        # Everything placed. Unchanged from before, including the
        # confirmation settings, which have only ever applied to a message
        # the bot could read end to end.
        await state.update_data(staged=staged)

        if result.problems:
            # Something was only partly readable. Never silently drop it.
            await state.set_state(PastedPayment.confirm)
            kb = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="Confirm", callback_data="pyes"),
                InlineKeyboardButton(text="Cancel", callback_data="pno"),
            ]])
            lines.append("Correct?")
            await message.answer("\n".join(lines), reply_markup=kb)
            return

        if REQUIRE_PASTE_CONFIRMATION:
            await state.set_state(PastedPayment.confirm)
            kb = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="Confirm", callback_data="pyes"),
                InlineKeyboardButton(text="Cancel", callback_data="pno"),
            ]])
            lines.append("Correct?")
            await message.answer("\n".join(lines), reply_markup=kb)
            return

        # Everything read cleanly and every account matched: record it and
        # acknowledge, no tap required (client decision, 8 Sep 2026).
        await state.clear()
        await _record(message, staged, party, repo, acknowledge=True,
                      notifier=notifier)
        return

    # --------------------------------------------------- the mixed message
    #
    # Banked first, before anything is asked. A payment the bot can place is
    # not made more doubtful by another line it cannot, and holding it back
    # is how a batch of eight loses all eight.
    #
    # Deliberately not gated on result.problems: those are lines that could
    # not be PARSED at all, reported as notes below. They say nothing about
    # the payments that were parsed, and waiting on them is the fault being
    # fixed here.
    if ready:
        await _record(message, ready, party, repo, acknowledge=False,
                      notifier=notifier)
        lines.append(f"Recorded: {len(ready)} of {len(staged)}")

    # Matched an account, but that supplier has nothing open to record it
    # against. The account is real and the client paid it — this is the
    # Bridge's to resolve, and it must never be silent.
    if homeless:
        lines.append(
            f"NOT recorded ({len(homeless)}): there is no open trade for that "
            "account right now. The Bridge has been told."
        )
        if notifier is not None:
            # The rows go over; the notifier reads the supplier's name off
            # them. A supplier name must not appear in a client-facing
            # handler at all — see Notifier.alert_no_open_trade.
            await notifier.alert_no_open_trade(
                [(s, by_id[s["account_id"]]) for s in homeless]
            )

    if unmatched and not accounts:
        # Nothing to offer. The buttons come from instructed trades only, so
        # asking "which account?" with an empty keyboard is a dead end — and
        # it is the exact state the client was left in on 16 September, when
        # both new vendors' trades had been cancelled.
        #
        # Held anyway, so it survives. Before 7 October this branch wrote
        # nothing down at all: the client was told it had not been recorded,
        # the Bridge was told once, and from then on the only trace was two
        # chat messages. The chase has nothing to offer him either, and says
        # so — but the money is on a list that outlives the conversation.
        await state.clear()
        for s in unmatched:
            await _hold_or_shout(
                repo, notifier,
                client_id=party["id"], utr=s["utr"],
                amount_inr=to_decimal(s["amount"]),
                typed_beneficiary=_typed_or_marker(s),
                # Keep the account when the bot worked one out, so the money
                # can be placed as soon as an order opens on it.
                **dict(zip(("account_number", "ifsc"),
                           _resolved_account_for(s, matchable))),
                why="the beneficiary matched nothing and there was no "
                    "instructed trade to offer the client",
                chat_id=message.chat.id, message_id=message.message_id,
            )
        lines.append(
            f"NOT recorded ({len(unmatched)}): I could not match that account "
            "and there is no open instruction to check it against. The Bridge "
            "has been told."
        )
        await message.reply("\n".join(lines))
        if notifier is not None:
            await notifier.to_bridge(
                "A payment could not be matched, and there is no instructed "
                "trade to offer the client.\n\n"
                + "\n".join(
                    f"  {s['utr']}  ₹{fmt_inr(to_decimal(s['amount']))}"
                    for s in unmatched
                )
                + "\n\nNothing is logged. Check the account name is "
                  "registered and that the trade is open."
            )
        return

    if not unmatched:
        # Only homeless ones left over, and they have been reported. Nothing
        # for the client to answer.
        await state.clear()
        await message.reply("\n".join(lines))
        return

    if unmatched:
        # Never guess an account. A wrong one attributes money to the wrong
        # place — and now to the wrong trade as well — and the client is right
        # here to be asked. This is the one case that still stops and waits,
        # whatever the confirmation setting.
        #
        # ONLY the unmatched ones are carried forward. The account the client
        # taps is applied to everything still waiting, so anything already
        # recorded must not be in that list — it would be offered up a second
        # time and attributed to whichever account they happened to pick.
        await state.update_data(staged=unmatched)
        await state.set_state(PastedPayment.account)
        # Account names only — never the supplier. This list went out to the
        # client on 11 September 2026 reading "Supplier A — …" and
        # "Supplier B — …", which told a counterparty the shape of the
        # Bridge's book. The names alone are enough to choose between, and
        # they are accounts the client has been instructed to pay anyway.
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=_account_button(a, accounts),
                                  callback_data=f"pacct:{a['id']}")]
            for a in accounts
        ])
        lines.append("Which account did these go to?")
        await message.answer("\n".join(lines), reply_markup=kb)

        # Write the wait down before anyone is asked anything.
        #
        # Until someone taps one of those buttons the payment is NOT recorded,
        # and the client often does not tap — they edit the message instead,
        # or simply move on. Until 5 October 2026 that wait lived only in
        # memory, so a restart discarded it without trace: ₹902,460 on
        # 11 September, ₹250,000 on 4 October, and six slips from late
        # September still unaccounted for.
        #
        # A row survives a restart, a redeploy and a crash, and the sweep
        # chases it until it is answered. The client's buttons still work
        # exactly as before; this is underneath them.
        for s in unmatched:
            await _hold_or_shout(
                repo, notifier,
                client_id=party["id"], utr=s["utr"],
                amount_inr=to_decimal(s["amount"]),
                typed_beneficiary=_typed_or_marker(s),
                # Keep the account when the bot worked one out, so the money
                # can be placed as soon as an order opens on it.
                **dict(zip(("account_number", "ifsc"),
                           _resolved_account_for(s, matchable))),
                why="the beneficiary name matched no registered account; "
                    "the client has been asked which one it was",
                chat_id=message.chat.id, message_id=message.message_id,
            )

        # Tell the Bridge that money is in limbo — and only about the money
        # that is. Reporting the whole message here told him payments were
        # unrecorded that were already safely on the ledger.
        if notifier is not None:
            await notifier.to_bridge(
                "A payment could not be matched to an account and is NOT "
                "recorded yet.\n\n"
                + "\n".join(
                    f"  {s['utr']}  ₹{fmt_inr(to_decimal(s['amount']))}"
                    for s in unmatched
                )
                + "\n\nThe client has been asked which account it went to. "
                  "Nothing is logged until they answer."
            )
        return

    # Every branch above returns. The clean-message path — including both
    # confirmation settings — lives at the top, where it can be read as the
    # ordinary case rather than as what is left over after the exceptions.


# ------------------------------------------------------- edited payments
#
# People correct a mistake by editing the message. It looks fixed on screen and
# is invisible to a bot listening only for new messages — on 11 September 2026
# a client pasted a payment, the bot reported "account not recognised", and
# they edited the message to add the account. The message now reads perfectly
# and the bot never saw a word of the correction.
#
# Editing cannot un-record something already logged, so the two cases are
# separated: a reference already in the ledger gets a plain explanation, and
# one that is not gets read like any other payment.


@router.edited_message(
    (F.text & ~F.text.startswith("/")) | (F.caption & ~F.caption.startswith("/"))
)
async def on_edited_payment(message: Message, state: FSMContext, party, repo,
                            notifier) -> None:
    body = message.text or message.caption or ""

    # Matching, not display — the same distinction as the paste handler.
    accounts = await repo.matchable_accounts_for_client(party["id"])
    if not accounts:
        return

    result = parse_payments(body)
    if not result.payments:
        return  # same rule as a new message: silence unless it was a payment

    recorded = await repo.recorded_amounts([p.utr for p in result.payments])
    fresh = [p for p in result.payments if p.utr not in recorded]

    if not fresh:
        # Everything in this message is already in the ledger. Whether that is
        # worth saying depends entirely on whether the figures still agree.
        restated = [
            p for p in result.payments if recorded[p.utr] != p.amount_inr
        ]

        if not restated:
            # A no-op edit. Stay silent.
            #
            # This is overwhelmingly the common case and the reply was wrong
            # for it. On 11 September 2026 the client sent three payments as
            # photos while the bot was down, then edited each caption to add
            # the account name the Bridge had asked for. When the bot came
            # back, Telegram delivered the originals and the edits together:
            # the originals were recorded, and then the edit handler told
            # them three times that "editing the message does not change what
            # was logged" — about payments recorded seconds earlier, from the
            # very messages they had edited. Their reply was "meaning?", and
            # the Bridge's was "bot is clearing i am doing manually".
            #
            # Correcting a message before anyone has read it is not an error
            # and does not need answering.
            return

        # The dangerous case, and the only one worth speaking for: a
        # reference already in the books now carries a different figure.
        # The client is told to stop and talk to a person, and the Bridge is
        # told without having to notice it themselves.
        lines = [
            f"  {p.utr}  logged ₹{fmt_inr(recorded[p.utr])}, "
            f"edited to ₹{fmt_inr(p.amount_inr)}"
            for p in restated
        ]
        await message.reply(
            "This payment is already recorded with a different amount, and "
            "editing the message does not change the ledger.\n\n"
            "Please raise it with the Bridge."
        )
        if notifier is not None:
            await notifier.to_bridge(
                "A recorded payment was EDITED to a different amount.\n\n"
                + "\n".join(lines)
                + "\n\nThe ledger is unchanged. Nothing has been adjusted."
            )
        return

    by_id = {a["id"]: a for a in accounts}
    staged = []
    for p in fresh:
        account_id = match_beneficiary(p.beneficiary, accounts)
        row = by_id.get(account_id)
        if row is None:
            # An edit cannot open a conversation — the buttons would attach to
            # a message whose text may change again. Ask for a fresh message,
            # which takes the normal path with all its checks.
            await message.reply(
                "I still cannot tell which account this went to.\n\n"
                "Please send it as a NEW message rather than editing this one."
            )
            return

        if row["trade_id"] is None:
            # The account is real; its supplier has nothing open. Recording
            # is impossible and silence is not acceptable — the paste handler
            # reports this to the Bridge, and so must this one.
            await message.reply(
                "This has NOT been recorded — there is no open trade for that "
                "account right now. The Bridge has been notified."
            )
            if notifier is not None:
                await notifier.alert_no_open_trade([
                    ({"utr": p.utr, "amount": str(p.amount_inr)}, row)
                ])
            return
        staged.append({
            "utr": p.utr, "amount": str(p.amount_inr),
            "account_id": account_id, "trade_id": row["trade_id"],
        })

    # The edit answered the question, so take the question down.
    #
    # 24 October 2026: the bot asked "Which account did these go to?", the
    # client edited the original message to add "to ROYAL TRADING COMPANY",
    # and this handler recorded it correctly — and left PastedPayment.account
    # set. The paste handler bailed on that state, so the bot went deaf to
    # that person from then on while looking, to them, like it was working.
    #
    # Editing the message IS how people answer; it just is not how the
    # keyboard expected to be answered.
    if await state.get_state() is not None:
        await state.clear()

    await _record(message, staged, party, repo, acknowledge=True, notifier=notifier)


async def _acknowledge(message: Message) -> None:
    """
    Tell the client their message landed.

    A thumbs up on their own message is what the client asked for, and it is
    better than a reply: it sits against the payment it refers to, so in a busy
    group there is never any doubt which message was picked up.

    Reactions need Bot API 7.0 and can be disabled by group settings, so a
    plain "Noted." is the fallback. The rule the client's team is given is
    "no acknowledgement means it was not picked up", and that rule has to hold
    even when reactions are unavailable.
    """
    try:
        await message.react([ReactionTypeEmoji(emoji="👍")])
        return
    except Exception:
        log.info("reaction unavailable in chat %s, replying instead",
                 message.chat.id)

    # The fallback is also a send, so it can fail for the same reason the
    # reaction did.
    #
    # 3 November 2026, under Telegram flood control: the reaction was
    # refused, this reply was refused too, and the exception escaped into
    # the handler and killed it — AFTER the money was on the ledger. The
    # desk saw no acknowledgement and reported the bot as stopped.
    #
    # Pacing and retry (bot/sending.py) should mean neither is refused now.
    # If one still is, the payment is recorded and losing the thumbs up is
    # not a reason to abandon the rest of the handler.
    try:
        await message.reply("Noted.")
    except Exception:
        log.exception(
            "could not acknowledge in chat %s; the payment IS recorded",
            message.chat.id,
        )


async def _record(message, staged, party, repo, *, acknowledge: bool,
                  notifier=None) -> None:
    """
    Write the staged payments and report anything that was refused.

    Each entry carries its OWN trade, taken from the account it was paid to.
    One pasted message can legitimately span two trades — a client running a
    trade with each of two suppliers may pay both in one go — and before this
    every payment in a message went to whichever trade started most recently.
    """
    added, rejected = [], []
    touched: list[int] = []

    for s in staged:
        ok, msg = await repo.add_payment(
            trade_id=s["trade_id"], utr=s["utr"],
            amount_inr=to_decimal(s["amount"]),
            beneficiary_account_id=s["account_id"], added_by=party["id"],
        )
        (added if ok else rejected).append(msg)
        if ok and s["trade_id"] not in touched:
            touched.append(s["trade_id"])

    # Anything that was being watched is now on the books, so stop watching
    # it. A payment held when the name could not be matched is released the
    # moment it lands by any route — including this one, the client answering
    # the question in their own chat. Leaving the hold open would have the
    # Bridge chased about money already recorded, and a chaser that cries
    # wolf is one he stops reading.
    await repo.release_held_payments([s["utr"] for s in staged])

    if rejected:
        # A duplicate UTR is never acknowledged silently — the client must know
        # that one did not go in (E3).
        totals = []
        for tid in touched or [s["trade_id"] for s in staged]:
            totals.append(f"Running total: ₹{fmt_inr(await repo.trade_paid_total(tid))}")
        # "Recorded 0 of 1" reads as a failure. It means the opposite.
        #
        # 15 September 2026, 21:06. A payment already safely in the ledger was
        # pasted again; the bot refused the duplicate — correctly, that is
        # what stops money being counted twice — and reported "Recorded 0 of
        # 1". The Bridge read that as the payment having been lost, checked,
        # and could not reconcile the two: "has happened twice, but this is
        # not in system... its like its double checking".
        #
        # Nothing was wrong. The sentence was.
        if added:
            summary = f"Recorded {len(added)} of {len(staged)}."
        else:
            summary = (
                "Nothing new to add — everything in that message is already "
                "counted in the total below. No action needed."
            )
        await message.reply("\n".join([*rejected, summary, *totals]))
    elif acknowledge:
        # Acknowledge first, so the client sees the thumbs up on their own
        # message before any summary arrives underneath it.
        await _acknowledge(message)

    # Checked even when something was rejected: a paste can carry one duplicate
    # and one good payment, and that good payment can be the one that finishes
    # the trade. Returning early here would leave a fully paid trade open.
    if notifier is not None:
        for tid in touched:
            # Completion first — see the note in add_account.
            if not await notifier.check_completion(tid):
                await notifier.check_near_completion(tid)


@router.callback_query(PastedPayment.account, F.data.startswith("pacct:"))
async def pasted_pick_account(call: CallbackQuery, state: FSMContext, party, repo,
                              notifier) -> None:
    account_id = int(call.data.split(":", 1)[1])
    data = await state.get_data()

    # The chosen account decides the trade as well as the beneficiary — they
    # are the same fact. Look it up rather than carrying a trade in the state,
    # because the state was written before the client answered.
    chosen_trade = None
    for a in await repo.open_trade_accounts_for_client(party["id"]):
        if a["id"] == account_id:
            chosen_trade = a["trade_id"]
            break

    staged = [
        {**s,
         "account_id": s["account_id"] or account_id,
         "trade_id": s["trade_id"] or chosen_trade}
        for s in data["staged"]
    ]
    if REQUIRE_PASTE_CONFIRMATION:
        await state.update_data(staged=staged)
        await state.set_state(PastedPayment.confirm)
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="Confirm", callback_data="pyes"),
            InlineKeyboardButton(text="Cancel", callback_data="pno"),
        ]])
        await call.message.edit_text(
            call.message.text + "\n\nAccount set. Confirm?", reply_markup=kb
        )
        await call.answer()
        return

    # The account was the only open question — answering it is the
    # confirmation. Do not ask twice.
    await state.clear()
    await _record(call.message, staged, party, repo,
                  acknowledge=False, notifier=notifier)

    totals = []
    for tid in {s["trade_id"] for s in staged if s["trade_id"]}:
        totals.append(f"Running total: ₹{fmt_inr(await repo.trade_paid_total(tid))}")

    # Answer the question that was asked, in the message that asked it.
    #
    # Only the question was stripped, so the line that prompted it survived
    # and the confirmed message read:
    #
    #     to ?  (account not recognised)
    #     Recorded. Running total: ₹3,473,100
    #
    # Two contradictory statements about the same payment, the alarming one
    # first. Noticed 4 October, still there on the 8th, and it makes a
    # correctly recorded payment look like a silent mis-record every time.
    #
    # The client has now told us the account, so the line can say it.
    chosen_name = next(
        (a["account_name"] for a in await repo.open_trade_accounts_for_client(
            party["id"]) if a["id"] == account_id),
        None,
    )
    body = call.message.text.split("Which account")[0].rstrip()
    if chosen_name:
        body = body.replace("to ?  (account not recognised)",
                            f"to {chosen_name}")
    await call.message.edit_text(body + "\n\nRecorded. " + "  ".join(totals))
    await call.answer()


@router.callback_query(PastedPayment.confirm, F.data == "pyes")
async def pasted_confirm(call: CallbackQuery, state: FSMContext, party, repo,
                         notifier) -> None:
    data = await state.get_data()
    await state.clear()

    added, rejected, touched = [], [], []
    for s in data["staged"]:
        ok, msg = await repo.add_payment(
            trade_id=s["trade_id"], utr=s["utr"],
            amount_inr=to_decimal(s["amount"]),
            beneficiary_account_id=s["account_id"], added_by=party["id"],
        )
        (added if ok else rejected).append(msg)
        if ok and s["trade_id"] not in touched:
            touched.append(s["trade_id"])

    out = [f"Recorded {len(added)} payment(s)."]
    out += [f"  {m}" for m in rejected]          # E3: duplicates named, not hidden
    for tid in touched:
        out.append(f"Running total: ₹{fmt_inr(await repo.trade_paid_total(tid))}")

    # Completion first. A payment that finishes a trade also drags it under the
    # near-completion threshold, so asking in the other order tells the supplier
    # to prepare the next batch and then, immediately, that this one is done.
    for tid in touched:
        if not await notifier.check_completion(tid):
            await notifier.check_near_completion(tid)
    await call.message.edit_text("\n".join(out))
    await call.answer()


@router.callback_query(PastedPayment.confirm, F.data == "pno")
async def pasted_cancel(call: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await call.message.edit_text("Discarded. Nothing was recorded.")
    await call.answer()


# ------------------------------------------------------------------- /done

@router.message(Command("done"))
async def cmd_done(message: Message, party, repo, notifier) -> None:
    """
    Close a trade early, before its payments cover the expected total.

    A trade that IS fully paid now closes itself the moment the last payment
    lands (client request, 10 September 2026) — nobody has to remember a
    command, and the supplier is not left waiting on a trade that is finished.

    This remains for the case that automation cannot decide: a trade that will
    never be paid in full, where the Bridge has accepted the shortfall. The
    summary states the difference plainly, as it always has.
    """
    open_trades = await repo.open_trades_for_client(party["id"])
    if not open_trades:
        await message.answer("You have no open trade to close.")
        return

    if len(open_trades) > 1:
        # Closing a trade short is a decision about a specific one. With
        # several running there is no "the" trade to close, and guessing would
        # close the wrong supplier's — which is the same class of mistake that
        # misattributed payments (11 September 2026).
        #
        # The count is all the client is told. Listing the trades would name
        # the references and the suppliers behind them, which is exactly the
        # disclosure the labelled account list made.
        await message.answer(
            f"You have {len(open_trades)} trades open, so I cannot tell which "
            "to close.\n\n"
            "A trade closes itself as soon as its payments cover the expected "
            "total. Use this only for one that will never be paid in full, "
            "and ask the Bridge to close it."
        )
        return

    trade = open_trades[0]
    rows = await repo.trade_payments(trade["id"])
    if not rows:
        await message.answer("No payments have been added yet. Nothing to close.")
        return

    payments = [
        Payment(
            utr=r["utr"],
            amount_inr=r["amount_inr"],
            beneficiary_name=r["account_name"],
        )
        for r in rows
    ]

    expected = trade["inr_expected"] or None
    total = sum(p.amount_inr for p in payments)

    # The deal reference goes to the Bridge only — "SUPA1" names the supplier.
    # See the note in Notifier.check_completion.
    summary = render_trade_summary(
        payments, reference=trade["reference"], expected_inr=expected
    )
    counterparty_summary = render_trade_summary(
        payments, expected_inr=expected, include_header=False
    )

    await repo.complete_trade(trade["id"], party["id"])

    # The client asked for this one, so it is answered — a command that does
    # its work in silence reads as a broken bot. But it is an acknowledgement,
    # not the closing document: no itemised list, no figures (Bridge request,
    # 11 September 2026, "stop for client / any completion message").
    if CLIENT_CLOSING_SUMMARY:
        await message.answer(counterparty_summary)
        await message.answer(render_completion_notice(total, expected))
    else:
        await message.answer("Closed. The Bridge has the details.")

    await notifier.to_bridge(summary)
    await notifier.to_party(
        trade["supplier_id"],
        render_supplier_summary(payments, expected_inr=trade["inr_expected"] or None),
    )

    log.info(
        "trade %s completed by client %s, total %s",
        trade["reference"], party["label"], total,
    )
