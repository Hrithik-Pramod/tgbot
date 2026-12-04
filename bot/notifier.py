"""
Outbound messaging and the deposit → trade pipeline.

The Notifier owns every message the system sends unprompted, and the logic that
turns a detected deposit into an open trade with a payment instruction. It sits
here rather than in the monitor so the monitor stays a dumb, reliable poller.
"""

from __future__ import annotations

import logging
from decimal import Decimal

from aiogram import Bot
from aiogram.types import LinkPreviewOptions

from core.clock import fmt_when
from core.money import (fmt_inr, inr_to_usdt, margin_usdt,
                        split_three_ways, usdt_to_inr)
from core.summary import (
    CLIENT_CLOSING_SUMMARY, Payment, render_completion_notice,
    render_deposit_notification, render_supplier_summary, render_trade_summary,
)

log = logging.getLogger(__name__)


class Notifier:
    def __init__(self, *, bridge_bot: Bot, supplier_bot: Bot, client_bot: Bot,
                 repo, config):
        self.bridge_bot = bridge_bot
        self.supplier_bot = supplier_bot
        self.client_bot = client_bot
        # Set by main.py only when INTRODUCER_BOT_TOKEN is present. Every
        # send to an introducer checks it first, so the desk runs normally
        # when the fourth bot does not exist.
        self.introducer_bot = None
        # The same, for the run-off groups and OBSERVER_BOT_TOKEN. A desk
        # with no observer groups needs no fifth token and notices nothing.
        self.observer_bot = None
        self.repo = repo
        self.config = config

    # ------------------------------------------------------------- delivery

    async def to_bridge(self, text: str, reply_markup=None, *,
                        html: bool = False) -> None:
        try:
            await self.bridge_bot.send_message(
                self.config.bridge_channel_id, text, reply_markup=reply_markup,
                parse_mode="HTML" if html else None,
                # Telegram would otherwise render a card for the explorer link
                # and push the figures off the screen.
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
        except Exception:
            # A failed notification must never take down the caller - the
            # deposit is already recorded, and losing the message is recoverable
            # where losing the deposit is not.
            log.exception("failed to notify bridge channel")

    async def ask_which_order(
        self, *, held_id: int, utr: str, amount_inr, account_number: str,
        trades,
    ) -> None:
        """
        One account, two live orders. Ask the Bridge which this belongs to.

        THE REQUEST (Bridge, 1 October 2026)

            think the bot asks something, on my side ... it asks, which
            trade ... but if the bot asks me, it needs to tell me the time or
            the age of each trade ... so it say send to XXX or XXX buttons,
            with a time it was added. i choose, it sets the bot off on the
            right path

        The time is on the buttons as he asked. The OUTSTANDING figure is on
        them too, because on 30 September that was the decisive fact and the
        age was not: a ₹390,000 slip went onto an order with ₹60,439 left to
        collect, and the balance would have made that obviously wrong at a
        glance where "opened at 16:38" would not.

        This goes to the Bridge and never to the client. The client does not
        know these orders exist, and showing them would hand a counterparty
        the shape of the book (11 September 2026).
        """
        from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

        rows = [[InlineKeyboardButton(
            text=(f"{t['reference']} · {fmt_when(t['opened_at'])} · "
                  f"₹{fmt_inr(t['outstanding'])} left"),
            callback_data=f"hp:{held_id}:{t['id']}",
        )] for t in trades]
        # A question with no acceptable answer never stops being asked.
        # Some payments belong on no order of ours at all — 15 October, a
        # client's ₹243,000 to an account nobody has registered — and
        # without this the chaser pursues him for ever over money he cannot
        # place (Bridge: "i think an ignore button ... may be ideal").
        rows.append([InlineKeyboardButton(
            text="Not ours — ignore it", callback_data=f"hpx:{held_id}")])

        await self.to_bridge(
            "WHICH ORDER?\n\n"
            f"₹{fmt_inr(amount_inr)} arrived into an account two vendors "
            "share, and both have an order open. The slip cannot say which "
            "one it is for.\n\n"
            f"UTR {utr}\n"
            f"Account ...{account_number[-4:]}\n\n"
            "Nothing is recorded until you pick. Once you do, the rest of "
            "this order's payments follow the same path without asking "
            "again.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        )

    async def chase_held_payments(self, older_than_minutes: int = 15) -> int:
        """
        Remind the Bridge about payments still waiting on an answer.

        A held payment is money the client has sent and the ledger does not
        know about. On 11 September 2026 four of them, ₹902,460, sat in an
        unanswered prompt until a restart discarded them, and the first
        anyone knew was the client asking about a balance.

        Once a cycle, not on every sweep and not once ever. Until
        23 October 2026 this really was once ever — row 38 sat unanswered
        for eight days after a single notice. See waiting_held_payments.

        It now comes back every six hours until somebody decides: place it,
        answer it, or say it is not ours. All three end the reminder.
        """
        from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

        waiting = await self.repo.waiting_held_payments(
            older_than_minutes=older_than_minutes
        )
        for h in waiting:
            head = (
                "STILL WAITING — a payment is not recorded.\n\n"
                f"₹{fmt_inr(h['amount_inr'])}   UTR {h['utr']}\n"
            )
            markup = None

            if h["account_number"] is not None:
                # Asked NOW, not when the money arrived.
                #
                # A hold on a known account used to print one fixed sentence
                # — "two vendors share this account" — which was true at the
                # moment it was written and said nothing about the world
                # since. The common case is that it has changed: money lands
                # in the gap between one order finishing and the next being
                # issued, and the next order shows up minutes later.
                #
                # 26 October 2026: BRAV42 filled at 18:04 and ₹200,000 for
                # Royal Trading arrived at 18:20. A client paying in a
                # continuous stream lands in that gap constantly.
                #
                # So the reminder re-reads the account every time it goes
                # out. The moment an order opens on it, this becomes a
                # one-tap placement instead of a standing complaint — and
                # since it repeats every six hours, the money places itself
                # without anybody hunting for it.
                on_account = await self.repo.live_trades_on_account(
                    client_id=h["client_id"],
                    account_number=h["account_number"], ifsc=h["ifsc"],
                )
                body = (
                    f"Account ...{h['account_number'][-4:]}\n"
                    f"Asked {fmt_when(h['asked_at'])}\n\n"
                )
                rows = [[InlineKeyboardButton(
                    text=(f"{t['reference']} · {t['vendor']} · "
                          f"₹{fmt_inr(t['outstanding'])} left"),
                    callback_data=f"hp:{h['id']}:{t['id']}",
                )] for t in on_account]

                if len(on_account) > 1:
                    body += (
                        "More than one order is collecting into this "
                        "account and I will not guess between them. Until "
                        "you pick one, this money is not on anyone's books."
                    )
                elif on_account:
                    body += (
                        "An order is now collecting into this account. Put "
                        "it on there:"
                    )
                else:
                    body += (
                        "Nothing is collecting into this account at the "
                        "moment — the last order on it finished before this "
                        "arrived. I will offer it again as soon as one "
                        "opens."
                    )

                rows.append([InlineKeyboardButton(
                    text="Not ours — ignore it",
                    callback_data=f"hpx:{h['id']}")])
                markup = InlineKeyboardMarkup(inline_keyboard=rows)
            else:
                # The client was asked which account and has not answered.
                #
                # Chasing him to chase them is a message that moves nothing.
                # He can place it himself and usually knows better than they
                # do — they are picking from a list of names, he knows which
                # order is live. So the reminder carries the orders.
                trades = await self.repo.placeable_trades_for_client(
                    h["client_id"]
                )
                typed = h["typed_beneficiary"] or "nothing readable"
                body = (
                    f"Written as \"{typed}\", which matches no registered "
                    "account.\n"
                    f"Asked {fmt_when(h['asked_at'])}\n\n"
                )
                rows = [[InlineKeyboardButton(
                    text=(f"{t['reference']} · {t['vendor']} · "
                          f"₹{fmt_inr(t['outstanding'])} left"),
                    callback_data=f"hp:{h['id']}:{t['id']}",
                )] for t in trades if t["account_id"] is not None]

                if rows:
                    body += "The client has not answered. Place it yourself:"
                else:
                    body += (
                        "There is no open order to put it against. Check the "
                        "account is registered and a trade is open."
                    )
                # Offered either way, and especially when there is nothing to
                # place it on: a name nobody has registered is usually a
                # payment that is not ours, and this is the only way to stop
                # being asked about it.
                rows.append([InlineKeyboardButton(
                    text="Not ours — ignore it",
                    callback_data=f"hpx:{h['id']}")])
                markup = InlineKeyboardMarkup(inline_keyboard=rows)

            await self.to_bridge(head + body, reply_markup=markup)
            await self.repo.mark_held_chased(h["id"])
        return len(waiting)

    async def to_party(self, party_id: int, text: str, *, html: bool = False) -> None:
        async with self.repo.pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT role, telegram_chat_id, telegram_user_id
                FROM parties WHERE id = $1 AND is_active
                """,
                party_id,
            )
        if row is None:
            log.warning("cannot notify unknown or inactive party %s", party_id)
            return

        # One bot per role, matching bot/auth.py — which refuses a chat
        # registered as anything but its own role. Sending with the wrong
        # bot produces a message from a bot the group has never seen, or
        # nothing at all if it is not a member.
        #
        # The fallthrough was `client_bot` for everything that was not a
        # supplier, which was true while there were three roles. An observer
        # reached by the client bot would be a run-off group messaged by the
        # bot that serves the client — and silence, since it is not in that
        # group.
        bot = {
            "supplier": self.supplier_bot,
            "observer": self.observer_bot,
            "introducer": self.introducer_bot,
        }.get(row["role"], self.client_bot)

        if bot is None:
            # The role's bot is not configured — no token for it. Said out
            # loud rather than swallowed: a group registered for a bot that
            # is not running looks exactly like a bot that is broken.
            log.warning(
                "no bot configured for role %s; party %s was not notified",
                row["role"], party_id,
            )
            return

        chat_id = row["telegram_chat_id"]
        try:
            await bot.send_message(
                chat_id, text, parse_mode="HTML" if html else None,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
        except Exception:
            log.exception("failed to notify party %s", party_id)

    # ------------------------------------------------ near-completion notice

    async def check_near_completion(self, trade_id: int) -> None:
        """
        Tell the supplier to prepare the next batch when a trade is nearly paid.

        Client request, 8 September 2026: "when we are 300,000 or less remaining
        on trade, can we notify in bot to Supplier — Prepare next batch, close to
        completion". The point is lead time: the supplier can have the next
        deposit ready rather than starting from cold once this trade closes.

        Called after every payment. The claim is atomic, so it fires once per
        trade however many payments land together.
        """
        trade = await self.repo.claim_near_completion(
            trade_id, self.config.near_completion_inr
        )
        if trade is None:
            return

        paid = await self.repo.trade_paid_total(trade_id)
        outstanding = trade["inr_expected"] - paid

        # No deal reference. The supplier's completion summary already omits it
        # (client request, 10 September 2026: "remove the SUPA1 as dont want
        # them to see that") and this message was still carrying it.
        await self.to_party(
            trade["supplier_id"],
            "Prepare next batch — close to completion\n\n"
            f"Outstanding: ₹{fmt_inr(outstanding)} of ₹{fmt_inr(trade['inr_expected'])}",
        )
        await self.to_bridge(
            f"{trade['reference']} is close to completion "
            f"(₹{fmt_inr(outstanding)} outstanding). Supplier has been asked to "
            "prepare the next batch."
        )
        log.info("near-completion notice sent for trade %s", trade["reference"])

    # --------------------------------------------------- automatic completion

    async def check_completion(self, trade_id: int) -> bool:
        """
        Close and distribute the moment the payments cover the expected total.

        Client request, 10 September 2026: "yes, remove /done, have it
        calculate". Until now a trade stayed open until someone typed the
        command, so a fully paid trade could sit there with the supplier and the
        Bridge none the wiser.

        /done still exists as the way to close a trade that will never be paid
        in full — a shortfall the Bridge has decided to accept. This handles the
        ordinary case, which is every trade that is actually paid.

        Returns True if this call is the one that closed it.
        """
        trade = await self.repo.claim_completion(trade_id)
        if trade is None:
            return False

        rows = await self.repo.trade_payments(trade_id)
        if not rows:
            # Cannot happen — the claim requires payments covering the total —
            # but a summary with no payments would raise, and this must never
            # take down the paste that triggered it.
            log.error("trade %s claimed as complete with no payments",
                      trade["reference"])
            return False

        payments = [
            Payment(utr=r["utr"], amount_inr=r["amount_inr"],
                    beneficiary_name=r["account_name"])
            for r in rows
        ]
        total = sum(p.amount_inr for p in payments)

        expected = trade["inr_expected"] or None

        # The deal reference goes to the Bridge only.
        #
        # "SUPA1" names the supplier: SUPA is Supplier A, SUPB is Supplier B.
        # A client holding summaries for both can read off how many suppliers
        # sit behind the Bridge and tell one from the other — the same
        # disclosure as the labelled account list, in a different place. The
        # supplier's copy already omits it at the client's request on
        # 10 September 2026; the client's copy should never have carried it.
        summary = render_trade_summary(
            payments,
            reference=trade["reference"],
            expected_inr=expected,
        )
        counterparty_summary = render_trade_summary(
            payments, expected_inr=expected, include_header=False
        )

        # The client is told nothing when a trade closes by itself.
        #
        # Bridge request, 11 September 2026: "stop for client / any completion
        # message". Their team already has a thumbs up against every payment
        # they sent, which is the acknowledgement they asked for and the one
        # they act on; the closing document is for the two parties who have to
        # reconcile it.
        if CLIENT_CLOSING_SUMMARY:
            await self.to_party(trade["client_id"], counterparty_summary)
            await self.to_party(
                trade["client_id"], render_completion_notice(total, expected)
            )
        await self.to_bridge(summary)

        # An overpayment is money that has to go back to someone. It closes —
        # the obligation is more than met — but it is called out separately
        # rather than left to be spotted inside a summary (11 September 2026:
        # a trade expecting ₹212,000 took ₹414,400 and closed quietly).
        if expected is not None and total > expected:
            # Say where the surplus probably belongs, not just that it exists.
            #
            # 1 October 2026: SUPA38 closed ₹180,439 over and BRAV9 ₹329,561
            # over. Both notices said the difference needed resolving with the
            # client. Neither did — the money belonged to the next order,
            # already open and collecting into the same account. The Bridge
            # found it two days later by reconciling every payment by hand.
            #
            # A trade still short taking the next payment is correct, and the
            # ordinary case is a client finishing one order before starting
            # the next. What was wrong was this message ending the
            # conversation at "chase the client".
            others = await self.repo.other_open_trades_for_pairing(
                supplier_id=trade["supplier_id"],
                client_id=trade["client_id"],
                exclude_trade_id=trade["id"],
            )
            lines = [
                f"OVERPAID — {trade['reference']}",
                "",
                f"Expected ₹{fmt_inr(expected)}",
                f"Received ₹{fmt_inr(total)}",
                f"Over by ₹{fmt_inr(total - expected)}",
                "",
            ]
            if others:
                lines.append(
                    "This vendor has another order open, so the surplus may "
                    "belong there rather than being money owed back:"
                )
                lines.append("")
                for o in others:
                    lines.append(
                        f"  {o['reference']}   ₹{fmt_inr(o['outstanding'])} "
                        "outstanding"
                    )
                lines += [
                    "",
                    "Check the last payment on this trade before treating it "
                    "as an overpayment.",
                ]
            else:
                lines.append(
                    "The trade is closed and nothing else is open for this "
                    "vendor, so the difference needs resolving with the client."
                )
            await self.to_bridge("\n".join(lines))
        await self.to_party(
            trade["supplier_id"],
            render_supplier_summary(payments, expected_inr=trade["inr_expected"] or None),
        )

        log.info("trade %s completed automatically, total %s",
                 trade["reference"], total)
        return True

    async def alert_no_open_trade(self, pairs) -> None:
        """
        Tell the Bridge a payment landed on an account with nothing open.

        Lives here rather than in the client handler for a reason that is not
        cosmetic. The Bridge needs the supplier's NAME — "no open trade for
        Malegao - Sam" is actionable, "no open trade" is not — but the
        disclosure tests forbid a supplier label appearing anywhere in a
        client-facing handler, bluntly and on purpose, because that bluntness
        is what caught the 11 September leak.

        So the handler passes the rows and this reads the name off them. The
        rule stays strict, and the Bridge still gets the one fact he needs.

        `pairs` is (staged payment, account row).
        """
        lines = [
            f"  {p['utr']}  ₹{fmt_inr(Decimal(p['amount']))}  → {a['supplier_label']}"
            for p, a in pairs
        ]
        await self.to_bridge(
            "A payment was made to an account with NO OPEN TRADE.\n\n"
            + "\n".join(lines)
            + "\n\nNothing is logged. Open or re-issue that supplier's trade, "
              "then ask the client to send it again."
        )

    # ------------------------------------------------ held announcements

    async def announce_trade(self, trade_id: int, *, waited: bool = False) -> bool:
        """
        Send the deposit notification that was held back, once.

        A trade is announced when it becomes actionable — the supplier has
        run /send and named an account — or when the wait runs out, whichever
        comes first. `waited` says which, because the Bridge needs to know
        whether he is looking at a complete instruction or at a supplier who
        has gone quiet.

        The figures come from the trade as it now stands rather than from the
        deposit that triggered it. If two transfers arrived before the
        supplier said anything, that is one trade with one total, and one
        message describing it is both truer and less to read than two.

        Returns False when somebody else already announced it.
        """
        trade = await self.repo.claim_trade_announcement(trade_id)
        if trade is None:
            return False

        from bot.bridge_trade import confirm_keyboard

        note = ""
        if waited:
            note = (
                "\n\nThe supplier has not entered the trade details yet. "
                "This is being reported anyway so the deposit is not sitting "
                "here unseen — chase them for the account before confirming."
            )

        await self.to_bridge(
            render_deposit_notification(
                reference=trade["reference"],
                supplier_label=trade["supplier_label"],
                client_label=trade["client_label"],
                usdt_in=trade["usdt_received"],
                inr_out=trade["inr_expected"],
                tx_hash=trade["tx_hash"],
                wallet_address=trade["wallet_address"],
                supply_rate=trade["supply_rate"],
                sell_rate=trade["sell_rate"],
                usdt_out=trade["usdt_owed_client"],
                nominated_account=trade["nominated_name"],
                payout_address=trade["payout_address"],
                # Tap-to-copy on the settlement figure. Both halves are
                # needed — the renderer emits <code> only when html=True,
                # and to_bridge sends parse_mode only when told to. Either
                # one alone gives literal <code> tags or no markup at all.
                html=True,
            )
            + note,
            reply_markup=confirm_keyboard(trade_id),
            html=True,
        )
        log.info("announced trade %s (waited=%s)", trade["reference"], waited)
        return True

    # ------------------------------------------------- deposit → trade flow

    async def on_supplier_deposit(
        self, *, wallet, deposit_id: int, amount_usdt: Decimal, tx_hash: str,
    ) -> None:
        """
        A supplier deposit landed on an internal wallet.

        C3: the pairing is inferred from the wallet, so no manual selection is
        needed. B6: if a trade is already open for this wallet, the deposit
        accumulates against it rather than opening a second one.
        """
        supplier_id = wallet["supplier_id"]
        client_id = wallet["client_id"]

        rate = await self.repo.current_rate(supplier_id, client_id)
        if rate is None:
            await self.to_bridge(
                f"Deposit of {amount_usdt} USDT received, but NO RATE is set for "
                f"this pairing. No trade was opened.\nHash {tx_hash}"
            )
            return

        # C5: warn on a stale rate rather than silently applying it.
        stale_note = ""
        if float(rate["age_hours"]) > self.config.rate_staleness_hours:
            stale_note = (
                f"\n\nWARNING: this rate was set {float(rate['age_hours']):.0f} "
                "hours ago. Check it is still correct."
            )

        async with self.repo.pool.acquire() as conn:
            async with conn.transaction():
                # Only a trade that has NOT been instructed can take a new
                # deposit.
                #
                # Once the client has been told to pay a figure, that figure is
                # the trade. A deposit landing afterwards is the start of the
                # next one (client rule, 11 September 2026: "once the trade is
                # issued, any new deposit is a new trade"). Before this, 3,000
                # USDT arriving ten minutes after an instruction for ₹197,054
                # grew the same trade to ₹515,054, leaving a trade that could
                # not close on the amount the client had actually been asked
                # for.
                #
                # ORDER BY opened_at with the uniqueness index behind it means
                # there is at most one such row, but the ordering makes the
                # intent explicit rather than relying on the index to hold.
                # ...and only while it is still the trade in progress.
                #
                # Accumulating is right for one send split into two transfers
                # minutes apart. It is wrong days later. SUPA5 opened on
                # 12 September, was never issued, and on the 15th absorbed a
                # fresh 37,736 USDT — so a deposit the Bridge had just taken
                # was reported as a 66,038 total whose earlier half he had
                # already settled by hand. He was mid-trade with a client
                # waiting: "ITS STILL STORED PREVIOUS TRADE".
                #
                # The window runs from the LAST deposit, not from opening, so
                # a supplier sending in three parts over an afternoon still
                # gets one trade. Past it, the deposit starts its own.
                trade = await conn.fetchrow(
                    """
                    SELECT * FROM trades t
                    WHERE t.wallet_id = $1
                      AND t.status IN ('open', 'awaiting_payment')
                      AND t.instructed_at IS NULL
                      AND COALESCE(
                            (SELECT max(d.detected_at) FROM deposits d
                             WHERE d.trade_id = t.id),
                            t.opened_at
                          ) > now() - ($2 || ' minutes')::interval
                    ORDER BY t.opened_at
                    LIMIT 1
                    FOR UPDATE
                    """,
                    wallet["id"], str(self.config.merge_window_minutes),
                )

                if trade is None:
                    reference = await self.repo.next_reference(conn, supplier_id)
                    # If the supplier ran /send before the deposit was detected,
                    # carry their nominated account onto the new trade so the
                    # order of those two events does not matter.
                    nominated = await self.repo.latest_nomination(supplier_id)

                    # Is this vendor's introducer paused?
                    #
                    #     im looking for a pause but on recording on the
                    #     introducer side ... on the trade thats happened
                    #     during the pause, this is not recorded to them
                    #     — Bridge, 30 November 2026
                    #
                    # Read ONCE, here, and stamped on the order. Asking the
                    # question later — when the commission report runs, or
                    # when they open /earned — would mean resuming them
                    # retroactively revealed every order that had been
                    # hidden, and re-earned commission on deals already
                    # settled without it.
                    #
                    # Read inside this transaction, on the same connection
                    # that inserts the row, so a pause landing mid-deposit
                    # cannot be half applied.
                    excluded = await conn.fetchval(
                        """
                        SELECT i.introducer_paused_at IS NOT NULL
                          FROM parties s
                          JOIN parties i ON i.id = s.introducer_id
                         WHERE s.id = $1
                        """,
                        supplier_id,
                    ) or False

                    # The money, closed through the rate rather than as a
                    # special case in the arithmetic. buy equal to supply is
                    # what the two rates meant before introducers existed:
                    # split_three_ways then gives the introducer exactly
                    # nothing and hands the whole spread to the desk.
                    #
                    # Doing it here also makes a later top-up behave. A
                    # second deposit merging into this order is priced from
                    # the order's own stored rates, so it stays excluded
                    # without anybody remembering to check.
                    buy_for_trade = (
                        rate["supply_rate"] if excluded else rate["buy_rate"]
                    )

                    trade_id = await conn.fetchval(
                        """
                        INSERT INTO trades (reference, supplier_id, client_id, wallet_id,
                                            rate_id, supply_rate, sell_rate,
                                            buy_rate, status,
                                            nominated_account_id,
                                            introducer_excluded,
                                            supplier_label_at_trade)
                        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, 'open', $9, $10,
                                -- Pinned here rather than passed in, so a
                                -- caller cannot open a trade without it.
                                (SELECT label FROM parties WHERE id = $2))
                        RETURNING id
                        """,
                        reference, supplier_id, client_id, wallet["id"],
                        rate["id"], rate["supply_rate"], rate["sell_rate"],
                        # Snapshotted with the other two, for the reason the
                        # schema gives: a later rate change must not rewrite
                        # history. It matters more here than for the other
                        # two, because commission is settled daily and
                        # signed off.
                        buy_for_trade, nominated, excluded,
                    )
                    running_usdt = amount_usdt
                else:
                    trade_id = trade["id"]
                    reference = trade["reference"]
                    running_usdt = trade["usdt_received"] + amount_usdt

                # Recompute from the running total, never incrementally - a
                # sum of rounded parts is not the rounding of the sum.
                #
                # All three rates come from the TRADE once it exists, and
                # from the rate row only when opening it. A second deposit
                # topping up an open trade must be priced at what that trade
                # was struck at, including its buy rate.
                supply = trade["supply_rate"] if trade else rate["supply_rate"]
                sell = trade["sell_rate"] if trade else rate["sell_rate"]
                # buy_for_trade, NOT rate["buy_rate"] — this read the rate
                # row and stamped the order excluded while still paying
                # commission at the introducer's rate. The CHECK added with
                # migrate-021 refused the row, which is the only reason it
                # was caught before it reached a commission report.
                buy = trade["buy_rate"] if trade else buy_for_trade

                # One division, three shares, guaranteed to sum to the
                # deposit. With no introducer buy equals supply, the
                # introducer's share is zero and margin is what it has
                # always been. See core.money.split_three_ways.
                division = split_three_ways(running_usdt, supply, buy, sell)
                inr_expected = division.inr_expected
                usdt_owed = division.client_usdt
                margin = division.bridge_usdt

                await conn.execute(
                    """
                    UPDATE trades
                    SET usdt_received = $2, inr_expected = $3,
                        usdt_owed_client = $4, margin_usdt = $5,
                        introducer_usdt = $6,
                        status = 'awaiting_payment'
                    WHERE id = $1
                    """,
                    trade_id, running_usdt, inr_expected, usdt_owed, margin,
                    division.introducer_usdt,
                )
                await conn.execute(
                    "UPDATE deposits SET trade_id = $2 WHERE id = $1",
                    deposit_id, trade_id,
                )
                await self.repo.audit(
                    conn, actor_party_id=None, action="deposit.allocated",
                    entity_type="trade", entity_id=trade_id,
                    detail={
                        "tx_hash": tx_hash,
                        "amount_usdt": amount_usdt,
                        "running_usdt": running_usdt,
                    },
                )

        # This deposit answers the supplier's claim, if they made one.
        await self.repo.match_pending_send(
            supplier_id=supplier_id, trade_id=trade_id
        )

        async with self.repo.pool.acquire() as conn:
            labels = await conn.fetchrow(
                """
                -- Read through the trade, not the parties directly, so the
                -- announcement carries the same pinned name that every
                -- later screen will show for this deal. Taking it from
                -- parties would make the first message drift away from the
                -- rest the moment the group is renamed.
                SELECT COALESCE(t.supplier_label_at_trade, s.label)
                           AS supplier_label,
                       c.label AS client_label
                FROM trades t
                JOIN parties s ON s.id = t.supplier_id
                JOIN parties c ON c.id = t.client_id
                WHERE t.id = $1
                """,
                trade_id,
            )
            # Where this pairing settles to, so the Bridge does not have to
            # look it up while acting on the message.
            payout_address = await conn.fetchval(
                """
                SELECT p.address FROM wallets w
                JOIN wallets p ON p.id = w.payout_wallet_id
                WHERE w.id = $1
                """,
                wallet["id"],
            )
            # The supplier's nominated account, named on the notification the
            # Bridge acts on rather than in a message of its own.
            nominated_name = await conn.fetchval(
                """
                SELECT b.account_name FROM trades t
                JOIN bank_accounts b ON b.id = t.nominated_account_id
                WHERE t.id = $1
                """,
                trade_id,
            )

        # Hold the message when there is nothing to act on yet.
        #
        # The intended order was /send first, deposit second. Suppliers do the
        # opposite every time (Bridge, 11 September 2026: "they are always
        # sending usdt first then entering the details"), so announcing on
        # detection hands the Bridge a trade with no account on it, followed
        # later by the part he actually needed.
        #
        # So: if this trade has never been announced and nobody has nominated
        # an account, say nothing now. /send releases it with the account
        # filled in; the monitor releases it anyway once the wait runs out.
        # The deposit is already recorded either way — only the message waits.
        #
        # A trade that HAS been announced keeps notifying on every further
        # deposit, as before. The Bridge already knows it exists, and a second
        # tranche changing the total is exactly what he needs telling about.
        already_announced = trade is not None and trade["announced_at"] is not None

        if not already_announced and nominated_name is None:
            log.info(
                "holding announcement for %s — no account nominated yet",
                reference,
            )
            return

        await self.repo.mark_trade_announced(trade_id)

        # The confirm button is attached here so the Bridge can go straight from
        # "a deposit landed" to issuing the client's payment instruction without
        # hunting for a command.
        from bot.bridge_trade import confirm_keyboard

        await self.to_bridge(
            render_deposit_notification(
                reference=reference,
                supplier_label=labels["supplier_label"],
                client_label=labels["client_label"],
                usdt_in=amount_usdt,
                inr_out=inr_expected,
                tx_hash=tx_hash,
                wallet_address=wallet["address"],
                # Both rates and the onward amount, so the Bridge can act on
                # this message without looking anything up (client request,
                # 10 September 2026).
                supply_rate=trade["supply_rate"] if trade else rate["supply_rate"],
                sell_rate=sell,
                usdt_out=usdt_owed,
                # Set only when this lands on a trade that was already open, so
                # the message distinguishes a second tranche from a new trade.
                previous_usdt=trade["usdt_received"] if trade else None,
                nominated_account=nominated_name,
                payout_address=payout_address,
                html=True,
            )
            + stale_note,
            reply_markup=confirm_keyboard(trade_id),
            html=True,
        )
