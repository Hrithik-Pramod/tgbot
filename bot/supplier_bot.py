"""
Supplier bot: /account, /account_remove, /send, /progress.

Telegram command names cannot contain a space, so the brief's "/account remove"
becomes /account_remove.
"""

from __future__ import annotations

import logging
import re
from decimal import Decimal

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (BufferedInputFile, CallbackQuery,
                           InlineKeyboardButton, InlineKeyboardMarkup, Message)

# The Bridge's preview and the vendor's own copy are the same file, written
# by the same function. See cmd_statement.
from bot.bridge_trade import render_vendor_statement_csv
from core.money import fmt_inr, fmt_usdt_plain, round_usdt
from core.clock import fmt_when
from core.summary import render_mini_statement, render_own_accounts

log = logging.getLogger(__name__)
router = Router()

# Indian IFSC: 4 letters, then 0, then 6 alphanumerics.
IFSC_RE = re.compile(r"^[A-Z]{4}0[A-Z0-9]{6}$")
# Account numbers. Digits across most Indian banks, but NOT only digits.
#
#     its That does not look like an account number. Indian account numbers
#     are 9 to 18 digits. on UNcle — Bridge, 26 November 2026, 22:03
#
# The old rule was ^\d{9,18}$ and it refused two real things:
#
#   - virtual collection accounts, which payment aggregators issue with a
#     letter prefix identifying the merchant. They are what a desk collecting
#     at volume is given, so refusing them refuses the normal case.
#   - the shorter numbers some banks still carry, below nine digits.
#
# A validator here is only meant to catch a fat finger — a phone number, half
# an IFSC, a pasted sentence. It is not the authority on what a bank issues,
# and it cannot be: the desk has the paperwork and the bot does not. When the
# two disagree about a real account, the bot is wrong, and it had no way to
# be overruled.
#
# So: 8 to 20 characters, letters and digits only, at least one digit. Wide
# enough for anything a bank issues, narrow enough to still catch rubbish.
# Nothing is silently accepted either way — the number is echoed back on
# saving and /account_remove takes it off.
ACCOUNT_RE = re.compile(r"^(?=.*\d)[A-Z0-9]{8,20}$")


class AddAccount(StatesGroup):
    name = State()
    number = State()
    ifsc = State()


class SendFlow(StatesGroup):
    hash_url = State()
    account = State()


# ----------------------------------------------------------------- /account

@router.message(Command("account"))
async def cmd_account(message: Message, state: FSMContext) -> None:
    await state.set_state(AddAccount.name)
    await message.answer("Account Name -")


@router.message(AddAccount.name)
async def account_name(message: Message, state: FSMContext) -> None:
    name = (message.text or "").strip()
    if not name:
        await message.answer("Account name cannot be empty.")
        return
    await state.update_data(account_name=name)
    await state.set_state(AddAccount.number)
    await message.answer("Account Number -")


@router.message(AddAccount.number)
async def account_number(message: Message, state: FSMContext) -> None:
    # Upper-cased, because a virtual account's letters are a prefix the bank
    # prints in capitals and a phone keyboard does not. Stored as typed
    # otherwise would make the same account two accounts, and
    # others_sharing_account compares the stored text — so "yesb12345" and
    # "YESB12345" would stop looking like the same beneficiary, which is the
    # one comparison that must never quietly fail.
    number = re.sub(r"[\s-]+", "", (message.text or "")).upper()
    if not ACCOUNT_RE.match(number):
        await message.answer(
            "That does not look like an account number. It should be 8 to 20 "
            "letters or digits, with at least one digit.\n\n"
            "Spaces and dashes are fine, I strip them."
        )
        return

    # The one thing widening the rule let through. An IFSC is eleven
    # alphanumerics containing digits, so it now satisfies the pattern above —
    # and the very next question asks for the IFSC, which is exactly when
    # somebody pastes it one field early. Stored as an account number it would
    # be a beneficiary that matches nothing, found only when a payment to it
    # could not be placed.
    if IFSC_RE.match(number):
        await message.answer(
            "That is an IFSC, not an account number. I ask for the IFSC next."
        )
        return
    await state.update_data(account_number=number)
    await state.set_state(AddAccount.ifsc)
    await message.answer("IFSC Code -")


@router.message(AddAccount.ifsc)
async def account_ifsc(message: Message, state: FSMContext, party, repo, notifier) -> None:
    ifsc = re.sub(r"\s+", "", (message.text or "")).upper()
    if not IFSC_RE.match(ifsc):
        await message.answer(
            "That is not a valid IFSC. The format is four letters, a zero, "
            "then six characters — for example EXBK0001234."
        )
        return

    data = await state.get_data()
    await repo.add_bank_account(
        party_id=party["id"],
        account_name=data["account_name"],
        account_number=data["account_number"],
        ifsc=ifsc,
    )
    await state.clear()

    detail = (
        f"Account Name - {data['account_name']}\n"
        f"Account Number - {data['account_number']}\n"
        f"IFSC Code - {ifsc}"
    )
    await message.answer(f"Stored.\n\n{detail}")

    # The brief requires the Bridge to be notified of every account change.
    note = ""

    # And if another vendor already collects into this account, say so.
    #
    # One account under several vendors is the single thing that makes a
    # beneficiary name unanswerable — every slip reads the same, so nothing
    # but a person can say whose order a payment is for. Super Trading
    # reached four vendors and Kisan Traders two, each addition quietly
    # making every payment to them ambiguous. The first anyone noticed was a
    # client being shown eight buttons with two identical pairs on it.
    #
    #     why and also im seeing duplicate on accounts, Kisan traers is not
    #     in use — Bridge, 7 October 2026
    #
    # It is allowed, and the bot handles it by asking him. It should be
    # something he decides, not something he finds out.
    shared = await repo.others_sharing_account(
        party_id=party["id"],
        account_number=data["account_number"], ifsc=ifsc,
    )
    if shared:
        who = ", ".join(
            f"{r['vendor']}{' (trading now)' if r['has_live_order'] else ''}"
            for r in shared
        )
        note = (
            f"\n\n⚠ This account is ALREADY registered to: {who}\n\n"
            "A name on a payment slip cannot say which vendor's order it "
            "belongs to, so every payment here will come to you to place. "
            "If one of them no longer uses it, take it off with "
            "/account_remove in their group."
        )

    await notifier.to_bridge(
        f"New account registered by {party['label']}\n\n{detail}{note}"
    )


# ---------------------------------------------------------------- /progress

@router.message(Command("progress"))
async def cmd_progress(message: Message, party, repo) -> None:
    """
    How much of the current trade's INR has landed.

    Client request, 10 September 2026: "collection progress, can i add this to
    the suppliers as an option? just another thing they always ask." Asking the
    bot costs the Bridge nothing; being asked the same question by every
    supplier costs them their day.

    Deliberately says nothing about rates, margin or the deal reference — the
    supplier sees the collection of their own INR and no more (decision D4).
    """
    # With more than one order running, answer about all of them.
    #
    #     the vendors, can they have same function as me, where they can see
    #     all their trades, and click a button to see statement on a trade,
    #     as they sometimes have multiple — Bridge, 17 October 2026
    #
    # One order still answers straight away: a list of one is a worse
    # version of the statement they came for.
    open_trades = await repo.open_trades_for_supplier(party["id"])
    if len(open_trades) > 1:
        rows = []
        lines = ["You have more than one trade running.", ""]
        for n, t in enumerate(open_trades, 1):
            if t["inr_expected"]:
                lines.append(
                    f"{n}.  ₹{fmt_inr(t['paid_inr'])} of "
                    f"₹{fmt_inr(t['inr_expected'])} collected"
                )
            else:
                lines.append(f"{n}.  awaiting payment instructions")
            rows.append([InlineKeyboardButton(
                text=f"Statement for trade {n}",
                callback_data=f"sst:{t['id']}",
            )])
        lines += ["", "Pick one for its payments so far:"]
        await message.answer(
            "\n".join(lines),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        )
        return

    trade = await repo.open_trade_for_supplier(party["id"])
    if trade is None:
        await message.answer("You have no trade in progress at the moment.")
        return

    if not trade["inr_expected"]:
        # The deposit is in but the Bridge has not issued instructions yet, so
        # there is no total to measure against.
        await message.answer(
            "Your deposit has been received. Payment instructions have not "
            "been issued yet."
        )
        return

    # The UTRs, since 23 September: "think that this would be useful vendor
    # side option, same progress with UTRs so far listed."
    #
    # Safe to show, and worth being explicit about why: these are payments
    # into THIS supplier's own bank accounts on THIS supplier's own trade.
    # Every line is already on their bank statement. Nothing here names the
    # client, the deal, the rate or the margin — the render is given no
    # reference and no vendor, so it cannot print them (decision D4, and the
    # 11 September disclosure).
    payments = await repo.trade_payments(trade["id"])
    await message.answer(render_mini_statement(
        payments=payments,
        expected_inr=trade["inr_expected"],
        paid_inr=trade["paid_inr"],
    ))


@router.message(Command("history"))
async def cmd_history(message: Message, party, repo) -> None:
    """
    Deals this vendor has finished recently, each with its statement.

        I need a feature for the vendors. I need them to be able to view old
        trades over the last 3 to 4 days and show the summary with UTRs. A
        completed progress
        — Bridge, 23 October 2026

    /progress reports the order being collected. The moment a deal closed it
    vanished from the vendor's view entirely, so the only way to check what
    had been paid against it was to ask the Bridge — the exact question
    /progress was added to remove, arriving one day later than before.

    Nothing new is disclosed. The statement each button opens is the same one
    /progress already sends, on the same ownership check, and it carries no
    reference, no rate, no margin and no client (decision D4). A finished
    deal is named by the day it closed and what was collected.
    """
    trades = await repo.recent_closed_trades_for_supplier(party["id"])
    if not trades:
        await message.answer(
            "You have no completed deals in the last few days.\n\n"
            "Use /progress for a deal still collecting."
        )
        return

    lines = ["Deals you finished recently.", ""]
    rows = []
    for n, t in enumerate(trades, 1):
        when = fmt_when(t["completed_at"], "%d %b")
        lines.append(f"{n}.  {when}  ₹{fmt_inr(t['paid_inr'])} collected")
        rows.append([InlineKeyboardButton(
            text=f"Statement — {when}, ₹{fmt_inr(t['paid_inr'])}",
            callback_data=f"sst:{t['id']}",
        )])
    lines += ["", "Pick one for its payments and UTRs:"]

    await message.answer(
        "\n".join(lines),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )


@router.message(Command("statement"))
async def cmd_statement(message: Message, party, repo) -> None:
    """
    The vendor's own 90 days, as a file they can reconcile against.

        do it, for vendors, they just need a full UTR and Value run for the
        account they are in. with dates
        — Bridge, 13 November 2026

    /progress and /history answer "how is this deal going". This answers
    "show me everything, so I can tick it off against my bank". Different
    question, and a chat message is the wrong shape for 200 lines of it.

    NOTHING HERE IS NEW INFORMATION.

    Same query and same writer as the Bridge's own /vendorstatement — he
    read one before this command existed, which is what "set up a test area
    first" bought. Building the vendor's copy separately would mean the file
    he approved and the file they receive are two different files that
    merely look alike.

    No rates, no USDT, no expected total, no margin, no client. Every line
    is a payment into this vendor's own account, already on their own bank
    statement.
    """
    rows = await repo.vendor_statement_rows(party["id"])
    if not rows:
        await message.answer(
            "You have no trades in the last 90 days."
        )
        return

    await message.answer_document(
        BufferedInputFile(render_vendor_statement_csv(rows),
                          filename="statement.csv"),
        caption=f"{len(rows)} rows, last 90 days.",
    )


@router.callback_query(F.data.startswith("sst:"))
async def supplier_statement(call: CallbackQuery, party, repo) -> None:
    """
    One of a vendor's trades, picked from the list.

    Not state-gated: the list can be scrolled back to tomorrow, and a dead
    button would send them to the Bridge with the question /progress exists
    to answer.

    The ownership check is the point. The button carries a trade id, and a
    vendor editing one must not be able to read another vendor's collection
    — so the trade is confirmed as theirs before a single figure is sent,
    rather than trusting what came back on the callback.
    """
    trade_id = int(call.data.split(":", 1)[1])

    if not await repo.trade_belongs_to_supplier(
        trade_id=trade_id, supplier_id=party["id"]
    ):
        await call.answer("That trade is not one of yours.", show_alert=True)
        log.warning("supplier %s asked for trade %s, which is not theirs",
                    party["id"], trade_id)
        return

    trade = await repo.trade_detail(trade_id)
    if trade is None:
        await call.answer("That trade no longer exists.", show_alert=True)
        return

    if not trade["inr_expected"]:
        await call.message.answer(
            "Your deposit has been received. Payment instructions have not "
            "been issued yet."
        )
        await call.answer()
        return

    payments = await repo.trade_payments(trade_id)
    await call.message.answer(render_mini_statement(
        payments=payments,
        expected_inr=trade["inr_expected"],
        paid_inr=trade["paid_inr"],
    ))
    await call.answer()


# ---------------------------------------------------------- /account_remove

@router.message(Command("live"))
async def cmd_live(message: Message, party, repo) -> None:
    """
    Show a vendor the accounts they have live.

    Client request, 24 September 2026: "Just an /accounts, and it shows
    their accounts and details." Renamed to /live the next day at his
    request — and it is the better name: /account adds one and /accounts
    listed them, two commands one character apart, sitting next to each
    other in the dropdown. It also ends the collision with /accounts on the
    client bot, which answers an entirely different question.

    Scoped to party["id"] — their own. list_bank_accounts filters to
    is_active, so a removed account does not appear and "live" needs no
    caveat in the text.
    """
    accounts = await repo.list_bank_accounts(party["id"])
    # parse_mode explicitly, because main.py sets DefaultBotProperties(
    # parse_mode=None). Without it the <code> around the account number is
    # printed literally — the 23 September "copy paste is not working"
    # fault, which was exactly this pair of switches being half set.
    await message.answer(
        render_own_accounts(accounts, html=True), parse_mode="HTML"
    )


@router.message(Command("account_remove"))
async def cmd_account_remove(message: Message, party, repo) -> None:
    accounts = await repo.list_bank_accounts(party["id"])
    if not accounts:
        await message.answer("You have no registered accounts.")
        return

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text=f"{a['account_name']} — {a['account_number'][-4:]}",
            callback_data=f"rm:{a['id']}",
        )]
        for a in accounts
    ])
    await message.answer("Which account do you want to remove?", reply_markup=kb)


@router.callback_query(F.data.startswith("rm:"))
async def confirm_remove(call: CallbackQuery) -> None:
    account_id = int(call.data.split(":", 1)[1])
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Yes, delete", callback_data=f"rmyes:{account_id}"),
        InlineKeyboardButton(text="Cancel", callback_data="rmno"),
    ]])
    await call.message.edit_text("Do you want to delete this account?", reply_markup=kb)
    await call.answer()


@router.callback_query(F.data.startswith("rmyes:"))
async def do_remove(call: CallbackQuery, party, repo, notifier) -> None:
    account_id = int(call.data.split(":", 1)[1])
    ok = await repo.remove_bank_account(account_id=account_id, party_id=party["id"])
    if not ok:
        await call.message.edit_text("That account could not be removed.")
        await call.answer()
        return

    await call.message.edit_text("Account removed.")
    await notifier.to_bridge(f"{party['label']} removed a registered account.")
    await call.answer()


@router.callback_query(F.data == "rmno")
async def cancel_remove(call: CallbackQuery) -> None:
    await call.message.edit_text("Cancelled.")
    await call.answer()


# -------------------------------------------------------------------- /send

@router.message(Command("send"))
async def cmd_send(message: Message, state: FSMContext, party, repo) -> None:
    """
    B8: manual hash entry is the fallback for when on-chain monitoring fails,
    not the primary path. The monitor normally detects the deposit first.
    """
    accounts = await repo.list_bank_accounts(party["id"])
    if not accounts:
        await message.answer("Register an account with /account first.")
        return
    await state.set_state(SendFlow.hash_url)
    await message.answer("Hash URL?")


@router.message(SendFlow.hash_url)
async def send_hash(message: Message, state: FSMContext, party, repo) -> None:
    text = (message.text or "").strip()
    if not text:
        await message.answer("Send the transaction hash or its explorer URL.")
        return

    await state.update_data(hash_url=text)
    accounts = await repo.list_bank_accounts(party["id"])
    await state.set_state(SendFlow.account)

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=a["account_name"], callback_data=f"sacct:{a['id']}")]
        for a in accounts
    ])
    await message.answer("Which account should the funds be sent to?", reply_markup=kb)


@router.callback_query(SendFlow.account, F.data.startswith("sacct:"))
async def send_account(call: CallbackQuery, state: FSMContext, party, repo, notifier) -> None:
    """
    Record the supplier's nominated account.

    Client decision, 7 September 2026: one account per trade, chosen by the
    supplier at the point of sending. If a trade is already open for this
    supplier, the nomination is attached to it so the Bridge sees it prefilled
    when they confirm. If the deposit has not been detected yet, the nomination
    is still reported and will be picked up when the trade opens.
    """
    account_id = int(call.data.split(":", 1)[1])
    data = await state.get_data()
    await state.clear()

    accounts = {a["id"]: a for a in await repo.list_bank_accounts(party["id"])}
    account = accounts.get(account_id)
    if account is None:
        await call.message.edit_text("That account is no longer available.")
        await call.answer()
        return

    attached = await repo.nominate_account(
        supplier_id=party["id"], account_id=account_id, actor_party_id=party["id"]
    )

    # Recorded, not announced.
    #
    # This used to notify the Bridge the moment a supplier said they had sent.
    # That is a claim; funds arriving on chain is a fact, and the Bridge should
    # be acting on facts (client request, 11 September 2026: "only when
    # validation of funds landing does the bot notify me").
    #
    # The claim is stored so it can surface attached to the deposit when it
    # lands, and so a claim that never materialises can be reported instead of
    # vanishing.
    await repo.record_pending_send(
        supplier_id=party["id"],
        account_id=account_id,
        hash_url=data.get("hash_url"),
    )

    if attached:
        # Their own account, not the deal reference. "SUPA1" is the Bridge's
        # internal numbering and the client asked on 10 September 2026 that
        # suppliers not see it; this message was still printing it.
        await call.message.edit_text(
            f"Noted. INR for your current trade will go to "
            f"{account['account_name']}."
        )

        # This is the moment the trade becomes actionable.
        #
        # The deposit landed first — it always does — and its notification
        # was held back because there was no account on it. Now there is, so
        # the Bridge gets one complete message instead of a bare deposit
        # followed later by the part he needed (Bridge request, 11 September
        # 2026: "can we delay notification until the supplier enters the
        # details of the trade?").
        #
        # announce_trade is a no-op if the wait already ran out and the
        # monitor sent it, so the two paths cannot double up.
        trade_id = await repo.open_trade_id_for_reference(attached)
        if trade_id is not None:
            await notifier.announce_trade(trade_id)
    else:
        await call.message.edit_text(
            "Noted. This will be applied once your deposit is detected."
        )

    # The offer to divide it.
    #
    # ASKED IN BOTH CASES, SINCE 3 DECEMBER 2026
    #
    # It used to sit only in the `else` above — the branch that runs when
    # the vendor has nothing open — reasoning that an existing order meant
    # the deposit had merged into it and must not be divided.
    #
    #     also noted by vendor, split is not showing as an option on the
    #     groups for them? — Bridge
    #
    # The monitor sees the USDT before the vendor types anything, so by this
    # point their own deposit has usually opened its own order and the
    # nomination has just attached to it. The offer was being suppressed by
    # the very order it should have been dividing. It never appeared once in
    # the four days after it shipped.
    #
    # Whether it can actually be honoured is now decided when they answer,
    # against the order itself, rather than guessed from whether one exists.
    #
    #     the option i have to split a trade, can i add that to vendor side
    #     so Hash, the choose account, then split?
    #     but not amount, we just offer split 50/50
    #     — Bridge, 27 November 2026
    #
    # The rule it still obeys is unchanged: only a FRESH order is divided.
    #
    #     fresh order, so one already there is on its own, this is new
    #     — Bridge
    #
    # A deposit that merged into a running order is refused when they tap,
    # and told so — which is better than a button that is silently absent,
    # because an absent button looks exactly like a broken one.
    await call.message.answer(
        "Do you want this to arrive as two equal orders?",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(
                text="Split into 2", callback_data="ssplit:yes"),
            InlineKeyboardButton(
                text="Keep as one", callback_data="ssplit:no"),
        ]]),
    )
    await call.answer()


# Not state-gated, and the state is cleared above in any case.
#
# The question can sit unanswered while the vendor goes back to their wallet,
# and a restart in between must not turn the button into silence — the same
# reasoning as the held-payment prompts, which were made stateless after
# 22 September. The party comes from the chat through the middleware, so a
# tap can only ever affect the tapper's own claim.
@router.callback_query(F.data == "ssplit:yes")
async def send_split_yes(call: CallbackQuery, party, repo) -> None:
    # TWO PATHS, DECIDED HERE AND NOT WHEN THE BUTTON WAS DRAWN.
    #
    # The deposit has usually landed already by the time they answer — the
    # monitor is seconds, a person is a minute — so the order exists and
    # remembering a request for it would wait for an arrival that has been
    # and gone. Those requests sat unconsumed and would have divided whatever
    # the vendor sent NEXT.
    #
    # So: an order that is still fresh is divided now. Only when there is
    # nothing yet is the request remembered for the deposit still in flight.
    fresh = await repo.splittable_fresh_trade(party["id"])

    if fresh is not None:
        total = Decimal(fresh["usdt_received"])
        ok, msg, detail = await repo.split_trade(
            trade_id=fresh["id"], actor_party_id=party["id"],
            first_usdt=round_usdt(total / 2),
        )
        if ok:
            await call.message.edit_text(
                "Done. It is now two equal orders of "
                f"{fmt_usdt_plain(detail['first']['usdt'])} USDT."
            )
        else:
            # The refusal reason is the desk's business, not the vendor's —
            # it names orders and their state. They get the fact.
            log.warning(
                "vendor split refused for %s on %s: %s",
                party["id"], fresh["reference"], msg,
            )
            await call.message.edit_text(
                "I could not divide this one. It will arrive as a single "
                "order."
            )
        await call.answer()
        return

    ok = await repo.request_split_on_latest_send(party["id"])
    if ok:
        await call.message.edit_text(
            "Noted. Your deposit will arrive as two equal orders.\n\n"
            "If it lands on top of an order you already have open, it joins "
            "that one instead and is not divided."
        )
    else:
        # Said out loud rather than swallowed. A vendor told "noted" about a
        # request that was never stored would find out when the money
        # arrived whole, and by then the order is live.
        await call.message.edit_text(
            "I could not attach that to your send. Run /send again and "
            "choose the account, then ask for the split."
        )
    await call.answer()


@router.callback_query(F.data == "ssplit:no")
async def send_split_no(call: CallbackQuery, party, repo) -> None:
    await call.message.edit_text("Noted. It will arrive as one order.")
    await call.answer()
