"""
Data access layer.

asyncpg returns NUMERIC columns as Decimal, so money stays exact all the way
from the database to the calculation engine. Nothing here ever casts to float.
"""

from __future__ import annotations

import logging
from decimal import Decimal
from typing import Any, Optional, Sequence  # noqa: F401

import asyncpg

log = logging.getLogger(__name__)


def derive_prefix(label: str) -> str:
    """
    Turn a supplier label into a deal-reference prefix.

    E2: "SUPA1 is a deal number, so Supplier, PA, transaction 1". So
    "Supplier A" must produce "SUPA", not "SUPPLIERA" — a naive
    label.replace(" ", "").upper() gets this wrong, and the wrong prefix is
    baked into every reference that supplier ever generates.

        Supplier A  -> SUPA
        Supplier B  -> SUPB
        Northgate   -> NORT      (fallback: first four alphanumerics)
    """
    import re

    m = re.fullmatch(r"\s*supplier\s+([A-Za-z0-9]{1,3})\s*", label, re.I)
    if m:
        return f"SUP{m.group(1).upper()}"
    cleaned = re.sub(r"[^A-Za-z0-9]", "", label).upper()
    if not cleaned:
        raise ValueError(f"cannot derive a deal prefix from label {label!r}")
    return cleaned[:4]


class Repo:
    def __init__(self, pool: asyncpg.Pool):
        self.pool = pool

    @classmethod
    async def connect(cls, dsn: str) -> "Repo":
        pool = await asyncpg.create_pool(dsn, min_size=1, max_size=10)
        return cls(pool)

    async def close(self) -> None:
        await self.pool.close()

    # ------------------------------------------------------------------ audit

    async def audit(
        self,
        conn: asyncpg.Connection,
        *,
        actor_party_id: Optional[int],
        action: str,
        entity_type: str | None = None,
        entity_id: int | None = None,
        detail: dict | None = None,
    ) -> None:
        """
        Append-only. Never updated, never deleted.

        Required by E5: a completed trade may be corrected, and the correction
        has to be recorded somewhere that cannot itself be rewritten.
        """
        import json

        await conn.execute(
            """
            INSERT INTO audit_log (actor_party_id, action, entity_type, entity_id, detail)
            VALUES ($1, $2, $3, $4, $5::jsonb)
            """,
            actor_party_id, action, entity_type, entity_id,
            json.dumps(detail or {}, default=str),
        )

    async def audit_standalone(
        self,
        *,
        actor_party_id: Optional[int],
        action: str,
        entity_type: str | None = None,
        entity_id: int | None = None,
        detail: dict | None = None,
    ) -> None:
        """
        The same record, for a caller with no transaction of its own.

        audit() takes a connection because almost every entry belongs inside
        the change it describes — the audit and the UPDATE stand or fall
        together. This is for the other kind: an observation that is worth
        keeping whether or not anything else happened, such as a beneficiary
        the matcher could not place.

        It must never be able to break the flow it is observing. A diagnostic
        that can fail a payment is worse than no diagnostic.
        """
        try:
            async with self.pool.acquire() as conn:
                await self.audit(
                    conn, actor_party_id=actor_party_id, action=action,
                    entity_type=entity_type, entity_id=entity_id, detail=detail,
                )
        except Exception:
            log.exception("could not write audit entry %r", action)

    # ----------------------------------------------------------------- parties

    async def party_by_chat_id(self, telegram_chat_id: int) -> Optional[asyncpg.Record]:
        """
        The authorisation lookup. Runs on every command.

        Keyed on the chat, not the individual sender: whoever the Bridge adds to
        a registered group may act as that party (client decision, 7 Sep 2026).
        Access is controlled by group membership, which the Bridge manages.
        """
        async with self.pool.acquire() as conn:
            return await conn.fetchrow(
                """
                SELECT id, role, label, display_name, telegram_user_id, telegram_chat_id
                FROM parties
                WHERE telegram_chat_id = $1 AND is_active
                """,
                telegram_chat_id,
            )

    async def list_parties(self, role: str) -> list[asyncpg.Record]:
        async with self.pool.acquire() as conn:
            return await conn.fetch(
                """
                SELECT id, label, display_name
                FROM parties
                WHERE role = $1::party_role AND is_active
                ORDER BY label
                """,
                role,
            )

    async def add_party(
        self, *, role: str, label: str, display_name: str,
        telegram_chat_id: int, telegram_user_id: int | None,
        actor_party_id: int | None, prefix: str | None = None,
    ) -> int:
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                party_id = await conn.fetchval(
                    """
                    INSERT INTO parties (role, label, display_name,
                                         telegram_chat_id, telegram_user_id)
                    VALUES ($1::party_role, $2, $3, $4, $5)
                    RETURNING id
                    """,
                    role, label, display_name, telegram_chat_id, telegram_user_id,
                )
                if role == "supplier":
                    await conn.execute(
                        """
                        INSERT INTO supplier_counters (supplier_id, prefix)
                        VALUES ($1, $2)
                        """,
                        party_id, prefix or derive_prefix(label),
                    )
                await self.audit(
                    conn, actor_party_id=actor_party_id, action="party.add",
                    entity_type="party", entity_id=party_id,
                    detail={"role": role, "label": label},
                )
                return party_id

    async def onboard_supplier(
        self, *, label: str, telegram_chat_id: int, prefix: str,
        client_id: int, wallet_address: str, actor_party_id: int,
    ) -> tuple[bool, str, Optional[dict]]:
        """
        Register a vendor: party, deal counter and internal wallet, at once.

        Client request, 18 September 2026:

            Additional FX groups: To save time, I'm going to create some more
            FX groups now so they are ready for later use add bots

        Until now this was deploy/seed-supplier.sql, run by me. Every vendor
        added since go-live has needed a developer at a terminal, which is a
        poor answer to "so they are ready for later".

        WHY ALL THREE TOGETHER

        A party with no counter looks fine until its first deposit, when
        next_reference raises and the deposit fails — the worst possible
        moment for a setup mistake to surface. A party with no internal wallet
        can never receive anything. Half an onboarding is not a vendor, so
        this is one transaction and either all of it exists or none does.

        WHAT IT REFUSES

          unknown client       the pairing would point at nothing
          chat already used    that group is already somebody
          label already used   references and every message would be ambiguous
          prefix already used  SUPB1 from two vendors is unresolvable, and
                               nothing in the schema stops it
          address registered   a deposit is attributed by which wallet
                               received it, so a shared address makes two
                               vendors indistinguishable

        The wallet is NOT adopted. The monitor adopts it on its first poll and
        records the baseline then, so whatever is already on the address is
        history. Seeding that by hand is how 38 old transfers were once
        ingested as live deposits.

        No rate is set either. /setrate shows the rate in force, warns when
        the sell rate is not above the supply rate, and records who set it;
        setting one here would bypass all three. Until a rate exists a deposit
        opens no trade and the Bridge is told why, so the gap is visible.
        """
        label = label.strip()
        prefix = prefix.strip().upper()

        async with self.pool.acquire() as conn:
            async with conn.transaction():
                client = await conn.fetchrow(
                    "SELECT id, label FROM parties "
                    "WHERE id = $1 AND role = 'client' AND is_active",
                    client_id,
                )
                if client is None:
                    return False, "That client no longer exists.", None

                clash = await conn.fetchrow(
                    "SELECT label, role FROM parties WHERE telegram_chat_id = $1",
                    telegram_chat_id,
                )
                if clash is not None:
                    return False, (
                        f"That chat is already registered as "
                        f"{clash['label']} ({clash['role']})."
                    ), None

                if await conn.fetchval(
                    "SELECT 1 FROM parties WHERE lower(label) = lower($1)", label
                ):
                    return False, f"There is already a party called {label}.", None

                # Not just an exact clash — an OVERLAPPING one.
                #
                # A reference is the prefix with a number stuck on the end,
                # so two prefixes collide whenever one is the start of the
                # other. V1 and V13 look distinct and are not: V1's
                # thirty-first trade is V131, and so is V13's first. The
                # unique index then rejects whichever comes second, and it
                # does so inside the deposit handler — the worst moment for
                # a setup mistake to surface, and one nobody would connect
                # to a vendor registered weeks earlier.
                #
                # Caught 19 September 2026 from the live table, with V13
                # registered and V5–V12 about to be. Vendors are numbered
                # sequentially here, so V1 was a matter of time.
                taken = await conn.fetchrow(
                    """
                    SELECT p.label, sc.prefix FROM supplier_counters sc
                    JOIN parties p ON p.id = sc.supplier_id
                    WHERE upper(sc.prefix) = $1
                       OR upper(sc.prefix) LIKE $1 || '%'
                       OR $1 LIKE upper(sc.prefix) || '%'
                    """,
                    prefix,
                )
                if taken is not None:
                    if taken["prefix"].upper() == prefix:
                        return False, (
                            f"{taken['label']} already uses the prefix "
                            f"{prefix}. Two vendors sharing one makes their "
                            "deal numbers impossible to tell apart."
                        ), None
                    return False, (
                        f"{prefix} overlaps with {taken['prefix']}, used by "
                        f"{taken['label']}.\n\n"
                        "A deal number is the prefix with a number after it, "
                        f"so {prefix} and {taken['prefix']} would eventually "
                        "produce the same reference for two different trades "
                        "— and that only fails when a deposit lands.\n\n"
                        "Pick something that is not the start of another "
                        "prefix, or a continuation of one."
                    ), None

                # Same filter as add_wallet, for the same reason: an address
                # freed by retirement must be usable again, including for a
                # vendor onboarded from scratch.
                if await conn.fetchval(
                    "SELECT 1 FROM wallets "
                    "WHERE address = $1 AND retired_at IS NULL",
                    wallet_address,
                ):
                    return False, "That wallet address is already registered.", None

                party_id = await conn.fetchval(
                    """
                    INSERT INTO parties (role, label, display_name,
                                         telegram_chat_id, telegram_user_id)
                    VALUES ('supplier', $1, $1, $2, NULL)
                    RETURNING id
                    """,
                    label, telegram_chat_id,
                )
                await conn.execute(
                    "INSERT INTO supplier_counters (supplier_id, prefix) "
                    "VALUES ($1, $2)",
                    party_id, prefix,
                )
                wallet_id = await conn.fetchval(
                    """
                    INSERT INTO wallets (address, is_internal, supplier_id,
                                         client_id, label, is_monitored)
                    VALUES ($1, TRUE, $2, $3, $4, TRUE)
                    RETURNING id
                    """,
                    wallet_address, party_id, client_id,
                    f"{label} → {client['label']}",
                )
                await self.audit(
                    conn, actor_party_id=actor_party_id,
                    action="supplier.onboarded",
                    entity_type="party", entity_id=party_id,
                    detail={
                        "label": label, "prefix": prefix,
                        "client": client["label"],
                        "chat_id": telegram_chat_id,
                        "wallet_id": wallet_id,
                    },
                )
                return True, f"{label} registered.", {
                    "party_id":     party_id,
                    "wallet_id":    wallet_id,
                    "label":        label,
                    "prefix":       prefix,
                    "client_label": client["label"],
                }

    # ----------------------------------------------------------- bank accounts

    async def list_bank_accounts(self, party_id: int) -> list[asyncpg.Record]:
        async with self.pool.acquire() as conn:
            return await conn.fetch(
                """
                SELECT id, account_name, account_number, ifsc
                FROM bank_accounts
                WHERE party_id = $1 AND is_active
                ORDER BY account_name
                """,
                party_id,
            )

    async def add_bank_account(
        self, *, party_id: int, account_name: str,
        account_number: str, ifsc: str,
    ) -> int:
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                account_id = await conn.fetchval(
                    """
                    INSERT INTO bank_accounts (party_id, account_name, account_number, ifsc)
                    VALUES ($1, $2, $3, $4)
                    ON CONFLICT (party_id, account_number, ifsc)
                    DO UPDATE SET is_active = TRUE, removed_at = NULL,
                                  account_name = EXCLUDED.account_name
                    RETURNING id
                    """,
                    party_id, account_name, account_number, ifsc,
                )
                await self.audit(
                    conn, actor_party_id=party_id, action="account.add",
                    entity_type="bank_account", entity_id=account_id,
                    detail={"account_name": account_name, "ifsc": ifsc},
                )
                return account_id

    async def others_sharing_account(
        self, *, party_id: int, account_number: str, ifsc: str,
    ) -> list[asyncpg.Record]:
        """
        Which OTHER vendors already collect into this same bank account.

        One account under several vendors is the single thing that makes a
        beneficiary name unanswerable: the name is identical on every slip,
        so nothing but a human can say which vendor's order a payment is
        for. Super Trading ended up registered under four vendors and Kisan
        Traders under two, and each addition made every payment to them
        ambiguous — without anyone being told it had happened.

            why and also im seeing duplicate on accounts, Kisan traers is
            not in use
            — Bridge, 7 October 2026

        It is not an error. Vendors do genuinely share a collection account,
        and the bot handles that by asking the Bridge. But it should be a
        decision he makes knowingly rather than a state he discovers.
        """
        async with self.pool.acquire() as conn:
            return await conn.fetch(
                """
                SELECT b.id, b.account_name, p.label AS vendor,
                       EXISTS (SELECT 1 FROM trades t
                               WHERE t.supplier_id = b.party_id
                                 AND t.status IN ('open','awaiting_payment'))
                           AS has_live_order
                FROM bank_accounts b
                JOIN parties p ON p.id = b.party_id
                WHERE b.account_number = $2 AND b.ifsc = $3
                  AND b.party_id <> $1 AND b.is_active
                ORDER BY p.label
                """,
                party_id, account_number, ifsc,
            )

    async def remove_bank_account(self, *, account_id: int, party_id: int) -> bool:
        """
        Soft delete. A hard delete would orphan the payments that reference this
        account and make historic summaries unreadable.
        """
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    """
                    UPDATE bank_accounts
                    SET is_active = FALSE, removed_at = now()
                    WHERE id = $1 AND party_id = $2 AND is_active
                    RETURNING id, account_name
                    """,
                    account_id, party_id,
                )
                if row:
                    await self.audit(
                        conn, actor_party_id=party_id, action="account.remove",
                        entity_type="bank_account", entity_id=account_id,
                        detail={"account_name": row["account_name"]},
                    )
                return row is not None

    # --------------------------------------------------------------- wallets

    async def list_wallets(self) -> list[asyncpg.Record]:
        """
        Backs /wallet. Shows the internal-to-client linkage the brief calls
        "very important for routing and calculations".

        RETIRED VENDORS ARE NOT LISTED

            also remove the ones i mention, leave skates, uncle, raj 2.0
            and cloud
            cloud is not showing of list of wallets
            — Bridge, 27 November 2026, 00:34

        Two complaints, one cause. This filtered retired WALLETS and not
        retired VENDORS, so eight vendors switched off the previous evening
        still had their addresses on the screen — and Cloud, which had just
        been switched back on, had none, because its only address was
        retired hours earlier.

        So the screen showed five vendors that cannot trade and omitted the
        one that can. /walletlink and /walletchange read this same list,
        which means a retired vendor's address could also be linked or
        changed from a picker it had no business being in.

        The rows are not deleted. A wallet carries the history of every
        deposit attributed through it, and an address that received real
        money is not something to remove because its vendor stopped
        trading. Reactivating the vendor brings its addresses back.
        """
        async with self.pool.acquire() as conn:
            return await conn.fetch(
                """
                SELECT w.id, w.address, w.is_internal, w.label, w.is_monitored,
                       w.supplier_id, w.client_id, w.owner_party_id,
                       s.label AS supplier_label,
                       c.label AS client_label,
                       o.label AS owner_label,
                       p.address AS payout_address
                FROM wallets w
                LEFT JOIN parties s ON s.id = w.supplier_id
                LEFT JOIN parties c ON c.id = w.client_id
                LEFT JOIN parties o ON o.id = w.owner_party_id
                LEFT JOIN wallets p ON p.id = w.payout_wallet_id
                WHERE w.retired_at IS NULL
                  -- Every party the wallet names must still be active. A
                  -- NULL join is not a failure: an internal wallet has no
                  -- owner and an external one has no supplier, so each
                  -- clause has to pass when its party is absent.
                  AND (w.supplier_id IS NULL OR s.is_active)
                  AND (w.client_id IS NULL OR c.is_active)
                  AND (w.owner_party_id IS NULL OR o.is_active)
                ORDER BY w.is_internal DESC, w.id
                """
            )

    async def all_active_parties(self) -> list[asyncpg.Record]:
        """Every party and the chat it lives in. Backs the label sync."""
        async with self.pool.acquire() as conn:
            return await conn.fetch(
                """
                SELECT id, role, label, telegram_chat_id
                FROM parties WHERE is_active ORDER BY id
                """
            )

    async def rename_party(
        self, *, party_id: int, new_label: str, old_label: str,
    ) -> bool:
        """
        Take a party's name from its Telegram group title.

        Returns False rather than raising if the name is already in use. The
        caller checks first, but two groups can be renamed to the same thing
        between the check and the write, and a label collision must not take
        down a background task.

        Audited because a name changing underneath a reconciliation has to be
        traceable: "Supplier C" in a report from last week and "Feb David
        Group" in one from today are the same party, and only this row says so.
        """
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                try:
                    await conn.execute(
                        "UPDATE parties SET label = $2 WHERE id = $1",
                        party_id, new_label,
                    )
                except asyncpg.UniqueViolationError:
                    return False
                await self.audit(
                    conn, actor_party_id=None, action="party.renamed",
                    entity_type="party", entity_id=party_id,
                    detail={"from": old_label, "to": new_label,
                            "source": "telegram group title"},
                )
        return True

    async def wallets_owned_by(self, party_id: int) -> list[asyncpg.Record]:
        """
        A party's own addresses — the ones they are paid at, not the internal
        ones deposits land on. Backs the payout picker in /walletlink.
        """
        async with self.pool.acquire() as conn:
            return await conn.fetch(
                """
                SELECT id, address, label FROM wallets
                WHERE owner_party_id = $1 AND NOT is_internal
                  AND retired_at IS NULL
                ORDER BY id
                """,
                party_id,
            )

    async def set_payout_wallet(
        self, *, wallet_id: int, payout_wallet_id: int, actor_party_id: int,
    ) -> tuple[bool, str]:
        """
        Record which client address a pairing settles to.

        Refuses anything that would not make sense rather than storing it and
        printing nonsense on a deposit notification later: the source has to
        be an internal pairing, and the destination has to be a wallet
        belonging to that pairing's own client. Paying one client's trade to
        another client's address is the kind of mistake that is obvious in a
        sentence and invisible in a foreign key.
        """
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                src = await conn.fetchrow(
                    "SELECT id, is_internal, client_id FROM wallets WHERE id = $1",
                    wallet_id,
                )
                dst = await conn.fetchrow(
                    """
                    SELECT w.id, w.is_internal, w.owner_party_id, w.address,
                           p.label AS owner_label
                    FROM wallets w LEFT JOIN parties p ON p.id = w.owner_party_id
                    WHERE w.id = $1
                    """,
                    payout_wallet_id,
                )
                if src is None or dst is None:
                    return False, "That wallet no longer exists."
                if not src["is_internal"]:
                    return False, "Only a supplier pairing can have a payout address."
                if dst["is_internal"]:
                    return False, (
                        "That is an internal wallet — deposits land there. "
                        "Pick one of the client's own addresses."
                    )
                if dst["owner_party_id"] != src["client_id"]:
                    return False, (
                        f"That address belongs to {dst['owner_label']}, not to "
                        "this pairing's client."
                    )

                await conn.execute(
                    "UPDATE wallets SET payout_wallet_id = $2 WHERE id = $1",
                    wallet_id, payout_wallet_id,
                )
                await self.audit(
                    conn, actor_party_id=actor_party_id, action="wallet.payout_set",
                    entity_type="wallet", entity_id=wallet_id,
                    detail={"payout_wallet_id": payout_wallet_id,
                            "payout_address": dst["address"]},
                )
        return True, f"Settlements for this pairing go to {dst['address']}."

    async def add_wallet(
        self, *, address: str, is_internal: bool, actor_party_id: int,
        supplier_id: Optional[int] = None, client_id: Optional[int] = None,
        owner_party_id: Optional[int] = None, label: Optional[str] = None,
    ) -> tuple[bool, str]:
        """
        Register a new wallet from the Bridge bot.

        Until 16 September 2026 there was no way to do this — /wallet showed
        them and /walletchange changed an address, but every wallet had been
        inserted by hand. The Bridge found the edge of that the only way
        anyone finds it: by needing one at three in the morning.

        The address is NOT adopted here. The monitor adopts it on its first
        poll and records the baseline then, so everything already on the
        address is treated as history. Seeding that by hand is how 38 old
        transfers were once ingested as live deposits.
        """
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                # retired_at, or a retired wallet goes on reserving its
                # address for ever and retirement frees nothing.
                #
                # 28 September 2026: the Bridge retired BIG BOSS and Uncle
                # and could not put them back — "tried add, it says already
                # registered" — with trades arriving for both. The partial
                # unique index allowed the insert; this check refused it
                # before the database was ever asked.
                clash = await conn.fetchval(
                    "SELECT id FROM wallets "
                    "WHERE address = $1 AND retired_at IS NULL",
                    address,
                )
                if clash is not None:
                    return False, "That address is already registered."

                if is_internal:
                    taken = await conn.fetchval(
                        """
                        SELECT w.id FROM wallets w
                        WHERE w.is_internal AND w.retired_at IS NULL
                          AND w.supplier_id = $1 AND w.client_id = $2
                        """,
                        supplier_id, client_id,
                    )
                    if taken is not None:
                        return False, (
                            "That pairing already has an internal wallet. Use "
                            "/walletchange to change its address."
                        )

                new_id = await conn.fetchval(
                    """
                    INSERT INTO wallets (address, is_internal, supplier_id,
                                         client_id, owner_party_id, label,
                                         is_monitored)
                    VALUES ($1, $2, $3, $4, $5, $6, TRUE)
                    RETURNING id
                    """,
                    address, is_internal, supplier_id, client_id,
                    owner_party_id, label,
                )
                await self.audit(
                    conn, actor_party_id=actor_party_id, action="wallet.added",
                    entity_type="wallet", entity_id=new_id,
                    detail={"address": address, "internal": is_internal,
                            "label": label},
                )
        return True, (
            "Wallet registered and being watched. Anything already on that "
            "address is treated as history — only transfers from now on count "
            "as deposits."
        )

    async def claim_trade_announcement(self, trade_id: int) -> Optional[asyncpg.Record]:
        """
        Win the right to announce this trade, exactly once.

        Two things race to release a held notification: the supplier running
        /send, and the monitor's timeout sweep. Both can fire in the same
        second — a supplier who runs /send nine minutes and fifty-nine
        seconds after sending is not a rare case, it is a normal one.

        Setting the stamp inside the same statement that reads it means only
        one caller ever gets a row back. The other gets None and does
        nothing, so the Bridge is told once rather than twice about the same
        deposit.

        Returns everything the notification needs, so the caller does not
        have to go back for labels and hashes.
        """
        async with self.pool.acquire() as conn:
            return await conn.fetchrow(
                """
                WITH claimed AS (
                    UPDATE trades SET announced_at = now()
                    WHERE id = $1 AND announced_at IS NULL
                    RETURNING *
                )
                SELECT c.*,
                       s.label AS supplier_label,
                       cl.label AS client_label,
                       b.account_name AS nominated_name,
                       w.address AS wallet_address,
                       pw.address AS payout_address,
                       (SELECT d.tx_hash FROM deposits d
                        WHERE d.trade_id = c.id
                        ORDER BY d.detected_at DESC LIMIT 1) AS tx_hash
                FROM claimed c
                JOIN parties s  ON s.id  = c.supplier_id
                JOIN parties cl ON cl.id = c.client_id
                JOIN wallets w  ON w.id  = c.wallet_id
                LEFT JOIN wallets pw ON pw.id = w.payout_wallet_id
                LEFT JOIN bank_accounts b ON b.id = c.nominated_account_id
                """,
                trade_id,
            )

    async def open_trade_id_for_reference(self, reference: str) -> Optional[int]:
        """
        nominate_account returns the reference it attached to, because that
        is what the supplier's confirmation used to print. Releasing a held
        announcement needs the id, and looking it up here avoids changing
        that return type and every caller that reads it.
        """
        async with self.pool.acquire() as conn:
            return await conn.fetchval(
                "SELECT id FROM trades WHERE reference = $1", reference
            )

    async def mark_trade_announced(self, trade_id: int) -> None:
        """
        Record that the Bridge has been told, when the notification went out
        on the ordinary path rather than through a held release.

        Without this a deposit that arrived WITH a nomination already in
        place would be announced immediately and then announced a second
        time by the timeout sweep, which still saw a null stamp.
        """
        async with self.pool.acquire() as conn:
            await conn.execute(
                "UPDATE trades SET announced_at = COALESCE(announced_at, now()) "
                "WHERE id = $1",
                trade_id,
            )

    async def trades_awaiting_announcement(self, older_than_minutes: int) -> list[asyncpg.Record]:
        """
        Trades whose notification has been held long enough.

        The floor under the wait. A supplier who sends USDT and then never
        runs /send would otherwise leave money recorded and nobody told —
        which is the failure this whole day was about.
        """
        async with self.pool.acquire() as conn:
            return await conn.fetch(
                """
                SELECT id FROM trades
                WHERE announced_at IS NULL
                  AND status IN ('open', 'awaiting_payment')
                  AND opened_at < now() - ($1 || ' minutes')::interval
                ORDER BY opened_at
                """,
                str(older_than_minutes),
            )

    async def party_label(self, party_id: int) -> Optional[str]:
        """The name a party is known by. Used to say whose wallet a payout
        reached, rather than describing it as 'non-internal'."""
        async with self.pool.acquire() as conn:
            return await conn.fetchval(
                "SELECT label FROM parties WHERE id = $1", party_id
            )

    async def monitored_wallets(self) -> list[asyncpg.Record]:
        async with self.pool.acquire() as conn:
            return await conn.fetch(
                """
                SELECT w.id, w.address, w.is_internal, w.supplier_id, w.client_id,
                       w.owner_party_id,
                       m.last_timestamp_ms, m.adopted_at_ms
                FROM wallets w
                LEFT JOIN monitor_state m ON m.wallet_id = w.id
                WHERE w.is_monitored AND w.retired_at IS NULL
                """
            )


    async def wallet_detail(self, wallet_id: int) -> Optional[asyncpg.Record]:
        """
        One wallet with what hangs off it, for the retire confirmation.

        The counts are read at the moment of asking rather than carried in a
        callback, so a button pressed on an old message cannot understate
        what is about to be taken out of service.
        """
        async with self.pool.acquire() as conn:
            return await conn.fetchrow(
                """
                SELECT w.id, w.address, w.is_internal, w.retired_at,
                       s.label AS supplier_label,
                       c.label AS client_label,
                       o.label AS owner_label,
                       (SELECT count(*) FROM trades t
                          WHERE t.wallet_id = w.id)                AS trades,
                       (SELECT count(*) FROM trades t
                          WHERE t.wallet_id = w.id
                            AND t.status IN ('open','awaiting_payment'))
                                                                   AS live_trades,
                       (SELECT count(*) FROM deposits d
                          WHERE d.wallet_id = w.id)                AS deposits
                FROM wallets w
                LEFT JOIN parties s ON s.id = w.supplier_id
                LEFT JOIN parties c ON c.id = w.client_id
                LEFT JOIN parties o ON o.id = w.owner_party_id
                WHERE w.id = $1
                """,
                wallet_id,
            )

    async def retire_wallet(
        self, *, wallet_id: int, actor_party_id: int,
    ) -> tuple[bool, str, Optional[dict]]:
        """
        Take a wallet out of service without losing what went through it.

        Client request, 25 September 2026: "if i needed to remove an account
        wallet for a provider, and not have an associated wallet in place,
        can you add this".

        WHAT IT DOES NOT DO

        Delete. trades.wallet_id and deposits.wallet_id are NOT NULL
        references — wallet 8 carried ALPH1 to ALPH5 — so a delete either
        fails or takes settled trades with it. The row stays, keeps its
        address, and keeps its history. retired_at is what changes, and both
        unique indexes are partial on it, so the address and the pairing slot
        are released.

        WHAT IT REFUSES

          a live trade          the counterparty may be holding an
                                instruction and about to send to this
                                address; retiring it means their USDT
                                arrives somewhere nothing is watching
          a payout target       another pairing settles its client through
                                this wallet, and that mapping would be left
                                pointing at a retired row
          already retired       so a second call cannot rewrite the date

        WHAT IT CANNOT PROTECT AGAINST

        Once retired, the address may be registered again — that is the
        point. If it is registered to a DIFFERENT pairing, a late deposit
        from the old counterparty will be attributed to the new vendor.
        Silent, and wrong rather than missing. The caller is told; the
        judgement is the Bridge's.
        """
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                w = await conn.fetchrow(
                    """
                    SELECT w.*, s.label AS supplier_label, c.label AS client_label
                    FROM wallets w
                    LEFT JOIN parties s ON s.id = w.supplier_id
                    LEFT JOIN parties c ON c.id = w.client_id
                    WHERE w.id = $1
                    FOR UPDATE OF w
                    """,
                    wallet_id,
                )
                if w is None:
                    return False, "That wallet no longer exists.", None
                if w["retired_at"] is not None:
                    return False, "That wallet is already retired.", None

                live = await conn.fetchval(
                    """
                    SELECT count(*) FROM trades
                    WHERE wallet_id = $1
                      AND status IN ('open', 'awaiting_payment')
                    """,
                    wallet_id,
                )
                if live:
                    return False, (
                        f"{w['supplier_label']} has {live} live trade"
                        f"{'' if live == 1 else 's'} on this wallet. Close or "
                        "cancel them first — retiring it now would stop the "
                        "bot watching an address they may still send to."
                    ), None

                dependants = await conn.fetchval(
                    "SELECT count(*) FROM wallets WHERE payout_wallet_id = $1",
                    wallet_id,
                )
                if dependants:
                    return False, (
                        f"{dependants} pairing"
                        f"{'' if dependants == 1 else 's'} settle their client "
                        "through this wallet. Point them elsewhere with "
                        "/walletlink first."
                    ), None

                trades = await conn.fetchval(
                    "SELECT count(*) FROM trades WHERE wallet_id = $1", wallet_id
                )
                deposits = await conn.fetchval(
                    "SELECT count(*) FROM deposits WHERE wallet_id = $1", wallet_id
                )

                await conn.execute(
                    """
                    UPDATE wallets
                    SET retired_at = now(), is_monitored = FALSE
                    WHERE id = $1
                    """,
                    wallet_id,
                )
                # The cursor belonged to an address nobody is watching now.
                await conn.execute(
                    "DELETE FROM monitor_state WHERE wallet_id = $1", wallet_id
                )

                detail = {
                    "address": w["address"],
                    "supplier": w["supplier_label"],
                    "client": w["client_label"],
                    "internal": w["is_internal"],
                    "trades_kept": trades,
                    "deposits_kept": deposits,
                }
                await self.audit(
                    conn, actor_party_id=actor_party_id, action="wallet.retired",
                    entity_type="wallet", entity_id=wallet_id, detail=detail,
                )
                return True, f"{w['supplier_label']}'s wallet retired.", detail

    async def update_wallet_address(
        self, *, wallet_id: int, new_address: str, actor_party_id: int,
    ) -> None:
        """
        /walletchange. The monitor picks the new address up on its next cycle
        because it reads the wallet table each pass rather than caching it.
        """
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                old = await conn.fetchval(
                    "SELECT address FROM wallets WHERE id = $1", wallet_id
                )
                await conn.execute(
                    "UPDATE wallets SET address = $2 WHERE id = $1",
                    wallet_id, new_address,
                )
                # The cursor belonged to the old address; clear it so the new
                # one is not scanned from a meaningless offset.
                await conn.execute(
                    "DELETE FROM monitor_state WHERE wallet_id = $1", wallet_id
                )
                await self.audit(
                    conn, actor_party_id=actor_party_id, action="wallet.change",
                    entity_type="wallet", entity_id=wallet_id,
                    detail={"old": old, "new": new_address},
                )

    async def set_monitor_cursor(
        self, wallet_id: int, last_timestamp_ms: int
    ) -> None:
        """
        Advance the cursor. UPDATE only — this must never create the row.

        /walletchange deletes monitor_state so the new address is adopted
        fresh. But the poll cycle reads every wallet once at the top and then
        works through them, so a cycle already in flight still holds the OLD
        cursor. When it used to upsert, that in-flight cycle recreated the
        row with the stale cursor and no adoption baseline.

        A cursor without a baseline is exactly the state adopt_wallet writes
        both columns together to prevent, and it is not recoverable
        afterwards: it is indistinguishable from a wallet adopted before the
        baseline column existed. Worse, a null baseline disables the history
        guard, which is what stops the two-minute overlap rewind pulling old
        transfers in as new deposits — 38 of them on 9 September 2026, and a
        trade for ₹19,851,619.

        Live on 15 September 2026: Supplier D's wallet spent four hours in
        exactly that state after an address change.

        So the rule is that ONLY adoption creates the row. If it is missing,
        this writes nothing and the next cycle — reading a fresh snapshot
        with no cursor — adopts the wallet properly.
        """
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                UPDATE monitor_state
                SET last_timestamp_ms = GREATEST(last_timestamp_ms, $2),
                    last_polled_at = now(),
                    consecutive_errors = 0
                WHERE wallet_id = $1
                """,
                wallet_id, last_timestamp_ms,
            )

    async def mark_polled(self, wallet_id: int) -> None:
        """
        Record that a wallet was reached, whether or not it had anything new.

        last_polled_at used to be written only by set_monitor_cursor and
        adopt_wallet, and set_monitor_cursor only runs when transfers come
        back. So a wallet polling perfectly well but sitting quiet never
        updated it, and the health check reported "deposits are being missed"
        about wallets that were fine.

        On 15 September 2026 that fired alongside a genuine fault on another
        wallet, which is the real cost: a check that cries wolf is one nobody
        reads on the day it matters.

        UPDATE only, for the same reason as set_monitor_cursor: a row that
        /walletchange has just deleted must stay deleted until adoption
        recreates it with both the cursor and the baseline. An unadopted
        wallet therefore reports as unpolled, which is true — it is not being
        watched yet.
        """
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                UPDATE monitor_state
                SET last_polled_at = now(), consecutive_errors = 0
                WHERE wallet_id = $1
                """,
                wallet_id,
            )

    async def adopt_wallet(
        self, wallet_id: int, *, cursor_ms: int, adopted_at_ms: int
    ) -> None:
        """
        Record that a wallet has been taken on, and where its history ends.

        Written together in one statement so a wallet can never end up with a
        cursor but no adoption baseline — that combination would look exactly
        like an established wallet and let its history back in.
        """
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO monitor_state (wallet_id, last_timestamp_ms,
                                           adopted_at_ms, last_polled_at,
                                           consecutive_errors)
                VALUES ($1, $2, $3, now(), 0)
                ON CONFLICT (wallet_id) DO UPDATE
                SET last_timestamp_ms = EXCLUDED.last_timestamp_ms,
                    adopted_at_ms = EXCLUDED.adopted_at_ms,
                    last_polled_at = now(),
                    consecutive_errors = 0
                """,
                wallet_id, cursor_ms, adopted_at_ms,
            )

    # ------------------------------------------------------------------ rates

    async def set_rate(
        self, *, supplier_id: int, client_id: int,
        supply_rate: Decimal, sell_rate: Decimal, set_by: int,
        buy_rate: Optional[Decimal] = None,
    ) -> int:
        """
        Append-only, so historic trades stay reproducible.

        buy_rate is the introducer's share of the spread and defaults to the
        supply rate, which means no introducer — see
        core.money.split_three_ways. /setrate leaves it alone and
        /specialrate supplies it, and a vendor WITH an introducer is refused
        by /setrate entirely so the buy rate cannot be dropped by using the
        wrong command.
        """
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                rate_id = await conn.fetchval(
                    """
                    INSERT INTO rates (supplier_id, client_id, supply_rate,
                                       sell_rate, buy_rate, set_by)
                    VALUES ($1, $2, $3, $4, $5, $6)
                    RETURNING id
                    """,
                    supplier_id, client_id, supply_rate, sell_rate,
                    # Defaulted here rather than as COALESCE($5, $3) in the
                    # SQL: reusing $3 in two places left Postgres deducing
                    # two types for it ("text versus numeric") and every
                    # integration test failed on the insert.
                    supply_rate if buy_rate is None else buy_rate,
                    set_by,
                )
                await self.audit(
                    conn, actor_party_id=set_by, action="rate.set",
                    entity_type="rate", entity_id=rate_id,
                    detail={
                        "supplier_id": supplier_id, "client_id": client_id,
                        "supply_rate": supply_rate, "sell_rate": sell_rate,
                        "buy_rate": buy_rate if buy_rate is not None
                        else supply_rate,
                    },
                )
                return rate_id

    # ------------------------------------------------- the introducer's view
    #
    # Three queries, all scoped by the introducer's OWN id through the vendor
    # that names them. An introducer never passes an id of anything — the
    # party comes from the chat the command arrived in, so there is nothing
    # to tamper with and no way to read another vendor's book.
    #
    # None of them select the sell rate, the margin, or the client. Asked
    # what the introducer should see, the Bridge said: "They can see utr
    # progress as well. But the rest no" (23 November 2026).

    async def set_introducer_pause(
        self, *, introducer_id: int, paused: bool, actor_party_id: int,
    ) -> tuple[bool, str]:
        """
        Silence an introducer, or let them see again.

            im looking for a pause but on recording on the introducer side,
            so they do not receive the comms or notification on chosen
            trades — Bridge, 30 November 2026

        Pausing affects what happens NEXT and nothing that has already
        happened. Orders already open were struck with the introducer in
        them and settle that way; only orders opened from now carry the
        exclusion. Resuming is the mirror of that — it reveals nothing that
        was hidden, because the hiding is recorded on each order rather than
        inferred from this flag.

        Idempotent and says so. "Paused" when they were already paused reads
        as a success and leaves somebody believing they changed something.
        """
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    """
                    SELECT id, label, role, introducer_paused_at
                      FROM parties WHERE id = $1 FOR UPDATE
                    """,
                    introducer_id,
                )
                if row is None:
                    return False, "That introducer no longer exists."
                if row["role"] != "introducer":
                    return False, f"{row['label']} is not an introducer."

                already = row["introducer_paused_at"] is not None
                if already == paused:
                    return False, (
                        f"{row['label']} is already "
                        f"{'paused' if paused else 'running'}. "
                        "Nothing changed."
                    )

                # now() rather than a Python timestamp: the pause is compared
                # against trades.opened_at, which the database also writes.
                # Two clocks would make "opened while paused" depend on which
                # of them was ahead.
                await conn.execute(
                    """
                    UPDATE parties
                       SET introducer_paused_at =
                           CASE WHEN $2 THEN now() ELSE NULL END
                     WHERE id = $1
                    """,
                    introducer_id, paused,
                )
                await self.audit(
                    conn, actor_party_id=actor_party_id,
                    action="introducer.paused" if paused else "introducer.resumed",
                    entity_type="party", entity_id=introducer_id,
                    detail={"label": row["label"]},
                )

        if paused:
            return True, (
                f"{row['label']} is paused.\n\n"
                "Orders opened from now on are invisible to them and earn "
                "them nothing — the whole spread stays with you. Orders "
                "already open are unaffected.\n\n"
                "Use /start to let them see again."
            )
        return True, (
            f"{row['label']} is running again.\n\n"
            "New orders will show on their screens and earn commission as "
            "normal. Anything opened while they were paused stays hidden."
        )

    async def introducers_with_state(self) -> list[asyncpg.Record]:
        """
        Every introducer and whether they are paused, for /stop and /start.

        Both commands read this one query. Two lists that could disagree
        about who is paused is a way to pause one and resume another.
        """
        async with self.pool.acquire() as conn:
            return await conn.fetch(
                """
                SELECT i.id, i.label, i.introducer_paused_at,
                       (SELECT count(*) FROM parties s
                         WHERE s.introducer_id = i.id AND s.is_active)
                           AS vendors,
                       (SELECT count(*) FROM trades t
                          JOIN parties s ON s.id = t.supplier_id
                         WHERE s.introducer_id = i.id
                           AND t.introducer_excluded
                           AND t.opened_at >= i.introducer_paused_at)
                           AS hidden_since_pause
                  FROM parties i
                 WHERE i.role = 'introducer' AND i.is_active
                 ORDER BY i.label
                """
            )

    async def introducer_live_trades(
        self, introducer_id: int,
    ) -> list[asyncpg.Record]:
        """Deals collecting right now on the vendor they introduced."""
        async with self.pool.acquire() as conn:
            return await conn.fetch(
                """
                SELECT t.id, t.opened_at, t.usdt_received, t.inr_expected,
                       t.introducer_usdt,
                       COALESCE((SELECT sum(p.amount_inr) FROM payments p
                                 WHERE p.trade_id = t.id), 0) AS paid_inr
                  FROM trades t
                  JOIN parties s ON s.id = t.supplier_id
                 WHERE s.introducer_id = $1
                   AND t.status IN ('open', 'awaiting_payment')
                   -- Opened while they were paused: invisible to them for
                   -- ever, and carrying no commission. See migrate-021.
                   AND NOT t.introducer_excluded
                 ORDER BY t.opened_at
                """,
                introducer_id,
            )

    async def introducer_commission_today(
        self, introducer_id: int,
    ) -> list[asyncpg.Record]:
        """
        What they have earned TODAY, newest first.

            ANd - No commission in the last 30 days. - this should be today
            not 30 days
            — Bridge, 23 November 2026

        Today means since midnight GMT, which is the same boundary the
        settlement runs on — he asked for GMT there deliberately:

            Yes for this one, as I will not be trading I will be sleeping,
            so end of day 100%

        A rolling 30 days would have shown the introducer a figure that
        never matches the one being settled against, which is how two
        people end up reconciling different numbers.

        Counted from instructed_at, not opened_at: commission is earned
        when the deal is SENT, so a deal opened yesterday and sent this
        morning is today's.

        Cancelled deals are excluded — commission reverses on cancellation.
        """
        async with self.pool.acquire() as conn:
            return await conn.fetch(
                """
                SELECT t.id, t.opened_at, t.instructed_at, t.usdt_received,
                       t.introducer_usdt
                  FROM trades t
                  JOIN parties s ON s.id = t.supplier_id
                 WHERE s.introducer_id = $1
                   AND t.status <> 'cancelled'
                   AND t.introducer_usdt > 0
                   -- Already implied: an excluded order carries no
                   -- commission, so the line above excludes it too. Stated
                   -- anyway, because "it happens to be zero" and "it must
                   -- not be shown" are different reasons and only one of
                   -- them survives somebody changing the other.
                   AND NOT t.introducer_excluded
                   AND t.instructed_at IS NOT NULL
                   AND t.instructed_at >= date_trunc('day', now() AT TIME ZONE 'UTC')
                                          AT TIME ZONE 'UTC'
                 ORDER BY t.instructed_at DESC
                """,
                introducer_id,
            )

    async def introducer_recent_payments(
        self, introducer_id: int, *, limit: int = 30,
    ) -> list[asyncpg.Record]:
        """
        The UTRs against their vendor's deals.

        Deliberately carries no beneficiary account: the vendor's banking is
        the vendor's, and the introducer's interest is in whether the money
        is arriving, not where it lands.
        """
        async with self.pool.acquire() as conn:
            return await conn.fetch(
                """
                SELECT p.utr, p.amount_inr, p.created_at
                  FROM payments p
                  JOIN trades t ON t.id = p.trade_id
                  JOIN parties s ON s.id = t.supplier_id
                 WHERE s.introducer_id = $1
                   -- A payment into an excluded order is as invisible as
                   -- the order. Showing the UTRs while hiding the deal
                   -- would be a stranger disclosure than either.
                   AND NOT t.introducer_excluded
                 ORDER BY p.created_at DESC
                 LIMIT $2
                """,
                introducer_id, limit,
            )

    async def commission_due(self) -> list[asyncpg.Record]:
        """
        What is owed to each introducer, and the deals behind it.

            Does /comms show you one combined total, or broken down per
            introducer? — Broken down, but for the 1 right now, we have a
            report similar to the utr statement, 1. XXXX Comms, 2 XXXX
            Comms, and a total.
            — Bridge, 23 November 2026

        WHEN IT COUNTS

        At the moment the trade is sent, not when the client pays — his
        answer, asked directly. So an unpaid deal is already in the total,
        and a deal cancelled tomorrow comes back out of it.

        That cuts both ways and he chose it knowingly, which is why the
        caller shows cancelled reversals separately rather than quietly
        netting them off: a settled day that later changed has to be
        visible, or the figure he paid against and the figure the ledger
        holds drift apart with nothing to point at.

        Only trades not already settled. A day marked settled stops showing
        — "Day as settled so after midnight clock resets" — which is what
        commission_settlements records.
        """
        async with self.pool.acquire() as conn:
            return await conn.fetch(
                """
                SELECT i.id AS introducer_id, i.label AS introducer,
                       s.label AS vendor,
                       t.id AS trade_id, t.reference, t.usdt_received,
                       t.introducer_usdt, t.status,
                       t.instructed_at, t.opened_at
                  FROM trades t
                  JOIN parties s ON s.id = t.supplier_id
                  JOIN parties i ON i.id = s.introducer_id
                 WHERE t.introducer_usdt > 0
                   -- Implied by the line above, stated for the same reason
                   -- it is stated on introducer_commission_today: the two
                   -- facts have different causes. See migrate-021.
                   AND NOT t.introducer_excluded
                   AND t.instructed_at IS NOT NULL
                   AND NOT EXISTS (
                         SELECT 1 FROM commission_settlements cs
                          WHERE cs.trade_id = t.id)
                 ORDER BY i.label, t.instructed_at
                """
            )

    async def settle_commission(
        self, *, introducer_id: int, actor_party_id: int,
    ) -> tuple[bool, str, Decimal]:
        """
        Mark everything currently owed to one introducer as settled.

            Day as settled so after midnight clock resets
            — Bridge, 23 November 2026

        A row per trade, not a date range. Dates are the obvious design and
        the wrong one: a trade instructed at 23:58 and settled at 00:02
        belongs to neither day under any rule simple enough to state, and
        the day he actually pays rarely lines up with the day the deal was
        sent. Naming the trades removes the question.

        Cancelled trades are deliberately still settleable. If he has paid
        on it, the payment happened, and pretending otherwise would make
        the next total wrong in the other direction.
        """
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                rows = await conn.fetch(
                    """
                    SELECT t.id, t.introducer_usdt
                      FROM trades t
                      JOIN parties s ON s.id = t.supplier_id
                     WHERE s.introducer_id = $1
                       AND t.introducer_usdt > 0
                       AND t.instructed_at IS NOT NULL
                       AND NOT EXISTS (
                             SELECT 1 FROM commission_settlements cs
                              WHERE cs.trade_id = t.id)
                     FOR UPDATE OF t
                    """,
                    introducer_id,
                )
                if not rows:
                    return False, "Nothing is outstanding for them.", Decimal(0)

                total = sum(r["introducer_usdt"] for r in rows)
                for r in rows:
                    await conn.execute(
                        """
                        INSERT INTO commission_settlements
                            (trade_id, introducer_id, usdt, settled_by)
                        VALUES ($1, $2, $3, $4)
                        """,
                        r["id"], introducer_id, r["introducer_usdt"],
                        actor_party_id,
                    )
                await self.audit(
                    conn, actor_party_id=actor_party_id,
                    action="commission.settled", entity_type="party",
                    entity_id=introducer_id,
                    detail={"trades": len(rows), "usdt": total},
                )
                return True, (
                    f"{len(rows)} deal(s) marked settled, "
                    f"{total} USDT."
                ), total

    async def list_suppliers_by_introducer(
        self, *, with_introducer: bool,
    ) -> list[asyncpg.Record]:
        """
        Vendors that have an introducer, or vendors that do not.

            1 note, when i choose special rate, all accounts show, not just
            the one that has introducer on it
            — Bridge, 23 November 2026

        Both commands refused the wrong vendor already, but only AFTER he
        had picked one — which is a list of ten where nine are mistakes
        waiting to be made. Offering only what the command can act on is
        better than explaining the refusal well.
        """
        async with self.pool.acquire() as conn:
            return await conn.fetch(
                f"""
                SELECT id, label FROM parties
                 WHERE role = 'supplier' AND is_active
                   AND introducer_id IS {'NOT NULL' if with_introducer
                                         else 'NULL'}
                 ORDER BY label
                """
            )

    async def introducer_for_supplier(
        self, supplier_id: int,
    ) -> Optional[asyncpg.Record]:
        """
        The introducer who brought this vendor in, if there is one.

        Read on every deposit and before every rate change, so it is one
        indexed column read rather than a join through a side table. One
        introducer per vendor (Bridge, 23 November 2026) is a fact of the
        schema here, not a rule anybody has to remember.
        """
        async with self.pool.acquire() as conn:
            return await conn.fetchrow(
                """
                SELECT i.id, i.label, i.telegram_chat_id, i.is_active
                  FROM parties s
                  JOIN parties i ON i.id = s.introducer_id
                 WHERE s.id = $1
                """,
                supplier_id,
            )

    async def set_introducer(
        self, *, supplier_id: int, introducer_id: int, actor_party_id: int,
    ) -> tuple[bool, str]:
        """
        Attach an introducer to a vendor.

        The database refuses a party that is not an introducer and a vendor
        that introduces itself — see the trigger in migrate-017. Those are
        caught rather than duplicated here, because a check written twice is
        a check that disagrees with itself eventually.

        Replacing an existing introducer is allowed and recorded. It does
        NOT restate commission already earned: every trade carries its own
        buy rate, so what was settled stays settled.
        """
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                supplier = await conn.fetchrow(
                    "SELECT id, label, role, introducer_id FROM parties "
                    "WHERE id = $1", supplier_id,
                )
                if supplier is None:
                    return False, "That vendor no longer exists."
                if supplier["role"] != "supplier":
                    return False, f"{supplier['label']} is not a vendor."

                introducer = await conn.fetchrow(
                    "SELECT id, label, role FROM parties WHERE id = $1",
                    introducer_id,
                )
                if introducer is None:
                    return False, "That introducer no longer exists."

                was = supplier["introducer_id"]
                try:
                    await conn.execute(
                        "UPDATE parties SET introducer_id = $2 WHERE id = $1",
                        supplier_id, introducer_id,
                    )
                except asyncpg.RaiseError as exc:
                    # The trigger's own words are better than anything this
                    # layer would invent.
                    return False, str(exc)

                await self.audit(
                    conn, actor_party_id=actor_party_id,
                    action="party.introducer_set", entity_type="party",
                    entity_id=supplier_id,
                    detail={
                        "vendor": supplier["label"],
                        "introducer": introducer["label"],
                        "introducer_id": introducer_id,
                        "replaced_introducer_id": was,
                    },
                )

                if was is not None and was != introducer_id:
                    return True, (
                        f"{introducer['label']} is now the introducer for "
                        f"{supplier['label']}, replacing the previous one. "
                        "Commission already settled is unchanged — every "
                        "trade keeps the buy rate it was struck at."
                    )
                return True, (
                    f"{introducer['label']} is now the introducer for "
                    f"{supplier['label']}. Set the rates with /specialrate."
                )

    async def current_rate(
        self, supplier_id: int, client_id: int
    ) -> Optional[asyncpg.Record]:
        async with self.pool.acquire() as conn:
            return await conn.fetchrow(
                """
                SELECT id, supply_rate, sell_rate, buy_rate, created_at,
                       EXTRACT(EPOCH FROM (now() - created_at)) / 3600 AS age_hours
                FROM rates
                WHERE supplier_id = $1 AND client_id = $2
                ORDER BY created_at DESC
                LIMIT 1
                """,
                supplier_id, client_id,
            )

    # ----------------------------------------------------------------- trades

    async def next_reference(self, conn: asyncpg.Connection, supplier_id: int) -> str:
        """
        E2: continuous per supplier, never resets. SUPA1, SUPA2, ...

        The UPDATE ... RETURNING takes a row lock, so two deposits landing at the
        same moment cannot be handed the same deal number.
        """
        row = await conn.fetchrow(
            """
            UPDATE supplier_counters
            SET last_number = last_number + 1
            WHERE supplier_id = $1
            RETURNING prefix, last_number
            """,
            supplier_id,
        )
        if row is None:
            raise RuntimeError(f"no deal counter configured for supplier {supplier_id}")
        return f"{row['prefix']}{row['last_number']}"


    async def open_trade_for_client(self, client_id: int) -> Optional[asyncpg.Record]:
        async with self.pool.acquire() as conn:
            return await conn.fetchrow(
                """
                SELECT t.*,
                       COALESCE(t.supplier_label_at_trade, s.label)
                           AS supplier_label,
                       c.label AS client_label
                FROM trades t
                JOIN parties s ON s.id = t.supplier_id
                JOIN parties c ON c.id = t.client_id
                WHERE t.client_id = $1 AND t.status IN ('open', 'awaiting_payment')
                ORDER BY t.opened_at DESC
                LIMIT 1
                """,
                client_id,
            )

    async def suppliers_for_client(self, client_id: int) -> list[asyncpg.Record]:
        """
        Every supplier this client is paired with, via the internal wallets.

        Backs /accounts when no trade is open. Before this the command needed
        an open trade and said "you have no open trade" otherwise, which reads
        as a fault to anyone who just wants to see where they pay
        (reported 10 September 2026: "Does not show accounts").
        """
        async with self.pool.acquire() as conn:
            return await conn.fetch(
                """
                SELECT DISTINCT s.id, s.label
                FROM wallets w
                JOIN parties s ON s.id = w.supplier_id
                WHERE w.is_internal AND w.retired_at IS NULL
                  AND w.client_id = $1 AND s.is_active
                ORDER BY s.label
                """,
                client_id,
            )

    async def open_trades_for_client(self, client_id: int) -> list[asyncpg.Record]:
        """
        EVERY open trade for this client, not just the newest.

        A client can be running one trade per supplier at the same time — Client
        A had SUPA1 and SUPB1 open together on 11 September 2026. Resolving
        "the" open trade with ORDER BY opened_at DESC LIMIT 1 silently charged
        every payment to whichever started most recently, so money paid against
        one supplier's instruction landed on another's trade.
        """
        async with self.pool.acquire() as conn:
            return await conn.fetch(
                """
                SELECT t.*,
                       COALESCE(t.supplier_label_at_trade, s.label)
                           AS supplier_label,
                       c.label AS client_label
                FROM trades t
                JOIN parties s ON s.id = t.supplier_id
                JOIN parties c ON c.id = t.client_id
                WHERE t.client_id = $1 AND t.status IN ('open', 'awaiting_payment')
                ORDER BY t.opened_at
                """,
                client_id,
            )

    async def open_trade_accounts_for_client(self, client_id: int) -> list[asyncpg.Record]:
        """
        The accounts this client could be paying, each carrying its trade.

        This is what makes a payment attributable. A bank account belongs to
        exactly one supplier, and a supplier's open trade is one trade — so the
        account named on a payment identifies the trade it belongs to, with no
        guessing and nothing for the client to select.

        SCOPE, and why it is narrow (client complaint, 11 September 2026)
        ----------------------------------------------------------------
        Only suppliers this client has actually been INSTRUCTED to pay. An
        instruction means a payment slot has been issued on an open trade.

        Widening this to every open trade leaked the Bridge's book: the client
        was shown a list containing both suppliers' names and all five of their
        account holders, in their own group, having been instructed to pay only
        one. A counterparty must not learn who else the Bridge deals with, how
        many accounts they hold, or whose names are on them.

        If nothing has been instructed yet there is nothing to leak and nothing
        to narrow by, so the open trades' accounts are used — the client can
        only be paying one of those.

        WHICH trade, when an account maps to more than one (11 Sep 2026)
        ----------------------------------------------------------------
        Since a deposit arriving after an instruction opens a NEW trade, one
        supplier can have two trades open at once — SUPB1 awaiting payment and
        SUPB2 behind it — and the same bank account sits on both. The account
        alone no longer names the trade.

        The tie-break is FIFO, which is what the client is actually doing:
        they pay the instruction they were given, and instructions go out in
        order. So a payment is attributed to the OLDEST instructed trade for
        that account that is not yet fully paid. Once SUPB1 is covered, the
        next payment to the same account falls through to SUPB2.

        Fully-paid trades stay in the list rather than being filtered out, so
        that a late or duplicate payment still resolves to a real trade and is
        rejected by the UTR constraint, rather than resolving to nothing and
        being reported as an unrecognised account.
        """
        async with self.pool.acquire() as conn:
            instructed = await conn.fetch(
                """
                SELECT id, account_name, account_number, ifsc, trade_id,
                       reference, outstanding
                FROM (
                    SELECT DISTINCT ON (b.id)
                           b.id, b.account_name, b.account_number, b.ifsc,
                           t.id AS trade_id, t.reference,
                           -- What is still owed on THIS instruction.
                           --
                           -- The last thing left to tell two buttons apart
                           -- when a collection account is shared: the name
                           -- matches, the number matches, and only the
                           -- amount differs. The client already holds both
                           -- figures from their own instructions, and it
                           -- says nothing about which supplier is behind
                           -- either (11 September).
                           t.inr_expected
                             - COALESCE((SELECT sum(p.amount_inr) FROM payments p
                                         WHERE p.trade_id = t.id), 0)
                             AS outstanding
                    FROM trades t
                    JOIN payment_slots ps ON ps.trade_id = t.id
                    -- THE ACCOUNT ON THE INSTRUCTION, NOT THE VENDOR'S LIST.
                    --
                    -- This joined on b.party_id = t.supplier_id, so the
                    -- payment_slots join above only proved the trade had
                    -- been instructed AT ALL and then every active account
                    -- that vendor holds was offered.
                    --
                    --     when i was correcting this morning, adding utrs
                    --     that bot did not pick up, it showed this list of
                    --     accounts to allocate to, its mirroring the
                    --     accounts on the vendors login, regardless if it
                    --     was used for this trade or not
                    --     — Bridge, 6 November 2026
                    --
                    -- Eight buttons for a trade instructed against one
                    -- account. Every extra button is a way to put money on
                    -- an account that was never part of the deal, which is
                    -- the 9 October fault (₹288,000 onto SUPA50) offered as
                    -- a menu.
                    --
                    -- The same correction was made to
                    -- matchable_accounts_for_client and
                    -- live_trades_on_account that day. This query was
                    -- missed, because the payment_slots join made it look
                    -- as though it had already been done.
                    JOIN bank_accounts b
                      ON b.id = ps.bank_account_id AND b.is_active
                    WHERE t.client_id = $1
                      AND t.status IN ('open', 'awaiting_payment')
                    ORDER BY
                        b.id,
                        -- unpaid trades first, oldest instruction first
                        (COALESCE((SELECT sum(p.amount_inr) FROM payments p
                                   WHERE p.trade_id = t.id), 0)
                         >= t.inr_expected),
                        t.instructed_at,
                        t.opened_at
                ) picked
                ORDER BY account_name
                """,
                client_id,
            )
            if instructed:
                return instructed

            return await conn.fetch(
                """
                SELECT b.id, b.account_name, b.account_number, b.ifsc,
                       t.id AS trade_id, t.reference,
                       t.inr_expected
                         - COALESCE((SELECT sum(p.amount_inr) FROM payments p
                                     WHERE p.trade_id = t.id), 0) AS outstanding
                FROM trades t
                JOIN bank_accounts b ON b.party_id = t.supplier_id AND b.is_active
                WHERE t.client_id = $1 AND t.status IN ('open', 'awaiting_payment')
                ORDER BY b.account_name
                """,
                client_id,
            )

    async def matchable_accounts_for_client(self, client_id: int) -> list[asyncpg.Record]:
        """
        Every account this client could plausibly be paying, for MATCHING —
        which is a different question from what they are shown.

        WHY THESE ARE DIFFERENT

        open_trade_accounts_for_client narrows to suppliers the client has
        actually been instructed to pay. That exists because showing the full
        list leaked the Bridge's book into a counterparty's group on
        11 September 2026, and it is still right for anything the client SEES.

        It is wrong for recognising a name the client has typed. They already
        know who they paid — reading it back to attribute a payment reveals
        nothing. On 16 September that narrowing rejected two live payments:

            unmatched beneficiary 'Barkaati Textile'
            unmatched beneficiary 'PRIME PATH ENTERPRISES GGN'

        Both are real, active, registered accounts — Malegao - Sam's and GS
        Group's. Their trades had been cancelled, so their accounts dropped
        out of the candidates and the payments could not be read at all. The
        Bridge: "bot is not reading the slips", "lots of slips keep missing".

        WHICH TRADE EACH ACCOUNT RESOLVES TO

        The supplier's best open trade: instructed before uninstructed,
        unpaid before paid, oldest first. trade_id comes back NULL when that
        supplier has nothing open — which is a real answer, not a failure.
        The caller reports it rather than recording against a guess.
        """
        async with self.pool.acquire() as conn:
            return await conn.fetch(
                """
                -- ONE CANDIDATE PER ACCOUNT ROW, AND IT MUST STAY THAT WAY.
                --
                -- A collection account can be registered under several
                -- vendors — one of them is shared by three. It is tempting
                -- to group by (account_number, ifsc) so a shared account
                -- offers a single answer, and on 28 September 2026 that was
                -- written, tested and very nearly deployed on the Bridge's
                -- own description of how they trade:
                --
                --     the bot will fill one order at a time ... the client
                --     is sending until full, then looking at next order
                --
                -- The live data said otherwise. At that moment two orders
                -- were collecting into that one account SIMULTANEOUSLY —
                -- one ₹1,734,800 short, the other ₹19,400 short. Grouping
                -- them would have sent the second one's remaining balance
                -- onto the first trade, because the ordering picks the
                -- oldest unfilled order.
                --
                -- Asked directly, the Bridge confirmed: parallel.
                --
                -- So a shared account genuinely cannot be resolved from the
                -- slip, and the honest answer is to offer every candidate
                -- and let the client say which — which is what returning
                -- one row per account row does. The "errors" reported that
                -- night were the bot asking rather than guessing, and the
                -- asking is the feature.
                SELECT DISTINCT ON (b.id)
                       b.id, b.account_name, b.account_number, b.ifsc,
                       s.label AS supplier_label,
                       t.id AS trade_id, t.reference
                FROM wallets w
                JOIN parties s ON s.id = w.supplier_id
                JOIN bank_accounts b ON b.party_id = s.id AND b.is_active
                LEFT JOIN trades t
                       ON t.supplier_id = s.id
                      AND t.client_id = w.client_id
                      AND t.status IN ('open', 'awaiting_payment')
                      -- AND the order was actually issued against THIS
                      -- account.
                      --
                      -- A deal is a supplier AND an account, not a supplier
                      -- (Bridge, 9 October 2026):
                      --
                      --     i think we need a rule to identify the
                      --     combination, different supplier + same account
                      --     = different debt
                      --
                      --     if a trade is happening, from supplier A to
                      --     account A ... Acc B which was never allocated
                      --     to this deal, should never break the expected
                      --     outcome
                      --
                      -- Without this, an account resolved to ANY open order
                      -- of its vendor. On 9 October ₹288,000 paid into
                      -- royal trading company landed on SUPA50 — an order
                      -- issued entirely against KISAN TRADERS — because
                      -- both accounts belong to IndoLondon. The figure the
                      -- client was working to and the figure the order
                      -- claimed stopped being the same thing.
                      --
                      -- An account with no instruction behind it now
                      -- resolves to no order, which routes it to the Bridge
                      -- to place rather than attaching it to a deal it was
                      -- never part of.
                      AND EXISTS (SELECT 1 FROM payment_slots ps
                                  WHERE ps.trade_id = t.id
                                    AND ps.bank_account_id = b.id)
                -- Retired pairings are DELIBERATELY still here. This is
                -- the matcher: a slip for a vendor who has since been
                -- retired must still read, or it is 16 September again —
                -- 'unmatched beneficiary Barkaati Textile', a real
                -- account dropped from the candidates because its trade
                -- was gone. Money already paid does not stop existing
                -- because a wallet was taken out of service.
                WHERE w.is_internal AND w.client_id = $1
                ORDER BY
                    b.id,
                    -- An account with a live trade beats one without.
                    (t.id IS NULL),
                    -- THE BRIDGE'S OWN ANSWER OUTRANKS EVERY RULE BELOW.
                    --
                    --     Hello Peter, the Collect button does not work, set
                    --     it and its still collecting on the other open trade
                    --     — Bridge, 23 October 2026, 08:23
                    --
                    -- /collect wrote the path and this query never read it.
                    -- collection_paths was only ever consulted in
                    -- _place_on_shared_account, and that branch runs when an
                    -- account resolves to SEVERAL candidate rows — which
                    -- happens when several VENDORS share the account.
                    --
                    -- One vendor with two orders on one account is a
                    -- different shape. DISTINCT ON (b.id) collapses it to a
                    -- single row and this ORDER BY picks the trade, so the
                    -- shared-account branch never runs and the path was
                    -- never looked at. /collect answered a question nobody
                    -- asked, and said "payments into it go there without
                    -- asking, until it is full" while the rules below went
                    -- on sending them to the older order.
                    --
                    -- Ordering FALSE first puts the order he named at the
                    -- top. It is scoped to this exact account, so a path on
                    -- one account cannot move another account's money, and
                    -- collection_path's own guard still applies: the row is
                    -- cleared when its trade closes, so a path can never
                    -- outlive its order.
                    (NOT EXISTS (SELECT 1 FROM collection_paths cp
                                  WHERE cp.cleared_at IS NULL
                                    AND cp.client_id = $1
                                    AND cp.account_number = b.account_number
                                    AND cp.ifsc = b.ifsc
                                    AND cp.trade_id = t.id)),
                    -- One the client has actually been instructed to pay
                    -- beats one they have not been told about.
                    (t.instructed_at IS NULL),
                    -- THE "ONE ORDER AT A TIME" RULE. A trade still short
                    -- of its figure beats one already filled, so payments
                    -- keep landing on the order being collected until it is
                    -- complete and only then move to the next.
                    (COALESCE((SELECT sum(p.amount_inr) FROM payments p
                               WHERE p.trade_id = t.id), 0) >= t.inr_expected),
                    -- And between two unfilled orders on the same account,
                    -- the older one. First in, first filled.
                    t.opened_at
                """,
                client_id,
            )

    async def open_trades_for_supplier(
        self, supplier_id: int,
    ) -> list[asyncpg.Record]:
        """
        Every order this vendor has running, not just the one being
        collected.

            the vendors, can they have same function as me, where they can
            see all their trades, and click a button to see statement on a
            trade, as they sometimes have multiple
            — Bridge, 17 October 2026

        /progress answers "how is the current one going" and was right when
        a vendor had one order at a time. With several open it answers about
        one of them and says nothing about the rest, so the vendor asks the
        Bridge — which is the question /progress was added to remove.

        Carries no deal reference, no rates and no client name. A vendor is
        owed the collection of their own INR and nothing else (decision D4),
        so the orders are numbered for the buttons rather than named.
        """
        async with self.pool.acquire() as conn:
            return await conn.fetch(
                """
                SELECT t.id, t.opened_at, t.instructed_at, t.inr_expected,
                       COALESCE((SELECT sum(p.amount_inr) FROM payments p
                                 WHERE p.trade_id = t.id), 0) AS paid_inr
                FROM trades t
                WHERE t.supplier_id = $1
                  AND t.status IN ('open', 'awaiting_payment')
                -- Same order as /progress: the one money is arriving on
                -- first, then the rest. Newest-first would put the untouched
                -- order at the top and bury the one they are waiting on.
                ORDER BY (t.instructed_at IS NULL), t.instructed_at, t.opened_at
                """,
                supplier_id,
            )

    async def recent_closed_trades_for_supplier(
        self, supplier_id: int, *, days: int = 4, limit: int = 10,
    ) -> list[asyncpg.Record]:
        """
        Deals this vendor has FINISHED recently, for calling one back up.

            I need a feature for the vendors. I need them to be able to view
            old trades over the last 3 to 4 days and show the summary with
            UTRs. A completed progress
            — Bridge, 23 October 2026

            Also the statement thing i mentioned, so the vendor can call up
            an old deal and see the related UTRs?
            — Bridge, 26 October 2026

        /progress only ever looked at open orders, so the moment a deal
        completed the vendor lost every way of seeing what had been paid
        against it — and asked the Bridge instead, which is the whole thing
        /progress exists to prevent.

        STILL NO REFERENCE, NO RATE, NO CLIENT.

        Decision D4 and the 11 September disclosure apply unchanged: the
        vendor is owed the collection of their own INR and nothing more. A
        finished deal is identified by the day it closed and what was
        collected, not by name. Showing SUPA61 would be a narrowing of that
        rule, and it was considered and declined on 26 October — it is not
        an accident of this query.

        CANCELLED DEALS ARE NOT HERE.

        Only 'completed'. A cancelled order has no collection to report and
        listing it invites "what happened to this one", which is a
        conversation for the Bridge, not a statement.
        """
        async with self.pool.acquire() as conn:
            return await conn.fetch(
                """
                SELECT t.id, t.opened_at, t.completed_at, t.inr_expected,
                       COALESCE((SELECT sum(p.amount_inr) FROM payments p
                                 WHERE p.trade_id = t.id), 0) AS paid_inr
                FROM trades t
                WHERE t.supplier_id = $1
                  AND t.status = 'completed'
                  AND t.completed_at IS NOT NULL
                  AND t.completed_at > now() - ($2::text || ' days')::interval
                -- Most recently finished first: "the one I just did" is the
                -- one they are nearly always asking about.
                ORDER BY t.completed_at DESC
                LIMIT $3
                """,
                supplier_id, str(days), limit,
            )

    async def trade_belongs_to_supplier(
        self, *, trade_id: int, supplier_id: int,
    ) -> bool:
        """
        Whether this order is that vendor's.

        Checked before any statement is sent, because the button carries a
        trade id and a vendor must never be able to read another vendor's
        collection by altering one.
        """
        async with self.pool.acquire() as conn:
            return bool(await conn.fetchval(
                "SELECT 1 FROM trades WHERE id = $1 AND supplier_id = $2",
                trade_id, supplier_id,
            ))

    async def open_trade_for_supplier(self, supplier_id: int) -> Optional[asyncpg.Record]:
        """
        Backs the supplier's own progress view (client request, 10 Sep 2026:
        "collection progress, can i add this to the suppliers as an option?").
        """
        async with self.pool.acquire() as conn:
            return await conn.fetchrow(
                """
                SELECT t.*, c.label AS client_label,
                       COALESCE((SELECT sum(p.amount_inr) FROM payments p
                                 WHERE p.trade_id = t.id), 0) AS paid_inr
                FROM trades t
                JOIN parties c ON c.id = t.client_id
                WHERE t.supplier_id = $1 AND t.status IN ('open', 'awaiting_payment')
                -- A supplier can now have two trades open: one being collected
                -- against an issued instruction, and a newer one holding a
                -- deposit that has not been instructed yet. "Progress" means
                -- the one money is actually coming in on, so instructed trades
                -- come first and the oldest of those wins — the same FIFO order
                -- the client pays in. Newest-first would have answered with the
                -- untouched trade and reported no progress at all.
                ORDER BY (t.instructed_at IS NULL), t.instructed_at, t.opened_at
                LIMIT 1
                """,
                supplier_id,
            )

    async def claim_completion(self, trade_id: int) -> Optional[asyncpg.Record]:
        """
        Close a trade the moment its payments cover what was expected.

        Client request, 10 September 2026: "remove /done, have it calculate".
        Waiting for someone to type a command means the supplier and the Bridge
        sit unaware of a trade that is, in fact, finished.

        The claim is a single statement for the same reason claim_near_completion
        is: several pastes can land in the same instant, and each one asks
        whether the trade is now covered. Only one of them can win, so the
        summary is distributed exactly once.

        Returns the trade if this caller closed it, None if it was already
        closed, still short, or has no expected total to compare against.
        """
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                trade = await conn.fetchrow(
                    """
                    UPDATE trades t
                    SET status = 'completed', completed_at = now()
                    WHERE t.id = $1
                      AND t.status = 'awaiting_payment'
                      AND t.inr_expected IS NOT NULL
                      AND t.inr_expected > 0
                      AND COALESCE((SELECT sum(p.amount_inr) FROM payments p
                                    WHERE p.trade_id = t.id), 0) >= t.inr_expected
                    RETURNING t.*
                    """,
                    trade_id,
                )
                if trade is None:
                    return None

                await self.audit(
                    conn, actor_party_id=None, action="trade.complete",
                    entity_type="trade", entity_id=trade_id,
                    detail={"trigger": "payments covered the expected total"},
                )

                # A finished order is not collecting for anything.
                #
                # The path the Bridge set on a shared account dies with the
                # order it pointed at, so the next order gets its own
                # decision. A path that outlived its order would quietly
                # route the next vendor's money onto a closed trade, which
                # is worse than asking.
                await conn.execute(
                    """
                    UPDATE collection_paths
                    SET cleared_at = now(), cleared_why = 'the order completed'
                    WHERE trade_id = $1 AND cleared_at IS NULL
                    """,
                    trade_id,
                )
                return trade

    async def book_progress(self) -> list[asyncpg.Record]:
        """
        Every pairing and where it stands, in one row each.

        Client request, 19 September 2026:

            can you add /progress to UI control, so it shows a summary of all
            trading progress for all groups?

        /summary already existed but answers a narrower question: pick a
        supplier, see their open trades. That is no use as a morning glance,
        and it is silent about the thing worth knowing — a pairing where
        NOTHING is open.

        WHY IT WALKS THE WALLETS

        One internal wallet is one supplier↔client pairing, so the wallet
        table is the list of relationships whether or not they are busy. A
        query over trades would only ever show groups that happen to have
        one, which is precisely the blind spot being asked about.

        WHY STRANDED USDT IS IN HERE

        A vendor with nothing open looks idle. Twice in three days that has
        meant the opposite: SUPB3 and SUPD1 on the 16th, SUPB5 and SUPD2 on
        the 19th — deposits sitting on cancelled trades, USDT already paid
        onward to the client, nothing invoiced to anybody. ₹995,495, lost
        the same way twice, and on both occasions the screen said nothing.

        A progress view that reports those as "nothing open" would be the
        third time. So the money that arrived and was never billed is on the
        same line as the money that is being collected.
        """
        async with self.pool.acquire() as conn:
            return await conn.fetch(
                """
                SELECT * FROM (
                -- One line per PAIRING, not per wallet row.
                --
                -- 4 October 2026: /progress printed Uncle twice, identically,
                -- and added him twice — ₹8,320,770 across the book where the
                -- truth was ₹6,822,885. He had two internal wallet rows for
                -- that client: one retired on 28 September and its live
                -- replacement. Every figure below is a subquery keyed on
                -- supplier_id and client_id, never on w.id, so both rows came
                -- out byte-identical and the Bridge was reading a number
                -- ₹1,497,885 too high off his own book.
                --
                -- DISTINCT ON names the key rather than relying on the whole
                -- row being equal, because the day someone selects w.address
                -- here a plain DISTINCT would quietly stop working.
                SELECT DISTINCT ON (w.supplier_id, w.client_id)
                  s.label AS supplier_label,
                  c.label AS client_label,
                  -- Which accounts the live orders are collecting into.
                  --
                  --     can you show on front screen before going into
                  --     specific? — Bridge, 4 December 2026
                  --
                  -- Asked of payment_slots rather than of payments: the
                  -- account an order was ISSUED against exists from the
                  -- moment the instruction goes out, so an order waiting on
                  -- its first rupee still names one. Reading it from
                  -- payments would leave exactly the orders he is chasing
                  -- with a blank where the account should be.
                  --
                  -- DISTINCT because two orders on one vendor often share
                  -- an account, and the front screen is a glance.
                  COALESCE((SELECT string_agg(DISTINCT b.account_name, ', ')
                    FROM payment_slots ps
                    JOIN bank_accounts b ON b.id = ps.bank_account_id
                    JOIN trades t ON t.id = ps.trade_id
                    WHERE t.supplier_id = w.supplier_id
                      AND t.client_id = w.client_id
                      AND t.status IN ('open','awaiting_payment')), '')
                    AS collecting_into,
                  (SELECT count(*) FROM trades t
                    WHERE t.supplier_id = w.supplier_id
                      AND t.client_id = w.client_id
                      AND t.status IN ('open','awaiting_payment')) AS open_trades,
                  (SELECT count(*) FROM trades t
                    WHERE t.supplier_id = w.supplier_id
                      AND t.client_id = w.client_id
                      AND t.status IN ('open','awaiting_payment')
                      AND t.instructed_at IS NULL) AS uninstructed,
                  COALESCE((SELECT sum(t.inr_expected) FROM trades t
                    WHERE t.supplier_id = w.supplier_id
                      AND t.client_id = w.client_id
                      AND t.status IN ('open','awaiting_payment')), 0) AS expected_inr,
                  COALESCE((SELECT sum(p.amount_inr)
                    FROM payments p JOIN trades t ON t.id = p.trade_id
                    WHERE t.supplier_id = w.supplier_id
                      AND t.client_id = w.client_id
                      AND t.status IN ('open','awaiting_payment')), 0) AS collected_inr,
                  COALESCE((SELECT sum(d.amount_usdt)
                    FROM deposits d JOIN trades t ON t.id = d.trade_id
                    WHERE t.supplier_id = w.supplier_id
                      AND t.client_id = w.client_id
                      AND t.status = 'cancelled'
                      AND NOT EXISTS (SELECT 1 FROM payments p
                                      WHERE p.trade_id = t.id)
                      AND NOT EXISTS (SELECT 1 FROM audit_log al
                                      WHERE al.action = 'trade.settled_by_hand'
                                        AND al.entity_id = t.id)), 0) AS stranded_usdt,
                  COALESCE((SELECT sum(t.inr_expected) FROM trades t
                    WHERE t.supplier_id = w.supplier_id
                      AND t.client_id = w.client_id
                      AND t.status = 'cancelled'
                      AND NOT EXISTS (SELECT 1 FROM payments p
                                      WHERE p.trade_id = t.id)
                      AND NOT EXISTS (SELECT 1 FROM audit_log al
                                      WHERE al.action = 'trade.settled_by_hand'
                                        AND al.entity_id = t.id)
                      AND EXISTS (SELECT 1 FROM deposits d
                                  WHERE d.trade_id = t.id)), 0) AS stranded_inr
                FROM wallets w
                JOIN parties s ON s.id = w.supplier_id
                JOIN parties c ON c.id = w.client_id
                -- Retired pairings stay in the book. A retired wallet can
                -- still hold USDT on a cancelled trade that was never
                -- invoiced, and hiding that line is how ₹995,495 went
                -- unnoticed twice. Tidiness is not worth a blind spot.
                WHERE w.is_internal AND s.is_active AND c.is_active
                -- Required by DISTINCT ON, and it decides which of the
                -- duplicate rows survives. They are identical, so it does not
                -- matter which — but the live wallet is the honest one to
                -- keep, so retired rows sort last.
                ORDER BY w.supplier_id, w.client_id,
                         (w.retired_at IS NOT NULL), w.id
                ) x
                -- The Bridge reads this top to bottom; alphabetical is how it
                -- has always been presented and the de-duplication must not
                -- change that.
                ORDER BY supplier_label, client_label
                """
            )

    async def current_rates(self) -> list[asyncpg.Record]:
        """
        The rate in force for every pairing that can still trade.

        Backs /viewrate — the Bridge asked to be able to see what is set without
        starting to change it.

        RETIRED VENDORS ARE NOT LISTED

            and please remove all of the following — IndoLondon - November,
            BIG BOSS, New Alpha, Superman, India, Tata Mahalaxmi, Cloud,
            PCompany ... only leave Uncle and Raj 2.0
            — Bridge, 26 November 2026, 23:20

        Eight vendors were retired that evening and their rates stayed on
        this screen, eight of them flagged "← CHECK THIS" because they were
        months old. A screen of rates nobody can trade on reads as eight
        things to fix, and the two that matter are lost in it.

        The ROWS are not deleted. Rates are append-only and every historical
        trade was priced off one — deleting them would quietly rewrite what
        a completed deal was worth. Retiring a vendor already stops the rate
        being used; this stops it being shown.

        Reactivating a vendor brings its rate back with it, which is the
        correct behaviour: the rate was never withdrawn, only the vendor.
        """
        async with self.pool.acquire() as conn:
            return await conn.fetch(
                """
                SELECT DISTINCT ON (r.supplier_id, r.client_id)
                       -- The LIVE label, deliberately. A rate is what is on
                       -- offer now, so it belongs to the vendor as they are
                       -- called now. Only a trade pins the name.
                       s.label AS supplier_label,
                       c.label AS client_label,
                       r.supply_rate, r.sell_rate, r.created_at,
                       EXTRACT(EPOCH FROM (now() - r.created_at)) / 3600 AS age_hours
                FROM rates r
                JOIN parties s ON s.id = r.supplier_id
                JOIN parties c ON c.id = r.client_id
                 -- Both ends. A rate to a client that has been switched off
                 -- cannot be traded either, and listing it would be the same
                 -- fault from the other side.
                WHERE s.is_active AND c.is_active
                ORDER BY r.supplier_id, r.client_id, r.created_at DESC
                """
            )

    async def complete_trade(self, trade_id: int, actor_party_id: int) -> None:
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    """
                    UPDATE trades
                    SET status = 'completed', completed_at = now()
                    WHERE id = $1
                    """,
                    trade_id,
                )
                await self.audit(
                    conn, actor_party_id=actor_party_id, action="trade.complete",
                    entity_type="trade", entity_id=trade_id,
                )

    # --------------------------------------------------------------- payments

    async def add_payment(
        self, *, trade_id: int, utr: str, amount_inr: Decimal,
        beneficiary_account_id: int, added_by: int,
    ) -> tuple[bool, str]:
        """
        Log one INR tranche.

        Returns (ok, message). E3 requires a duplicate UTR to be rejected and the
        client told; the unique index is what actually enforces it, so a race
        between two /add calls cannot slip a duplicate through.
        """
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                seq = await conn.fetchval(
                    "SELECT COALESCE(MAX(sequence_no), 0) + 1 FROM payments WHERE trade_id = $1",
                    trade_id,
                )
                try:
                    payment_id = await conn.fetchval(
                        """
                        INSERT INTO payments (trade_id, utr, amount_inr,
                                              beneficiary_account_id, added_by, sequence_no)
                        VALUES ($1, $2, $3, $4, $5, $6)
                        RETURNING id
                        """,
                        trade_id, utr, amount_inr, beneficiary_account_id, added_by, seq,
                    )
                except asyncpg.UniqueViolationError:
                    return False, f"UTR {utr} has already been recorded. Not added again."

                await self.audit(
                    conn, actor_party_id=added_by, action="payment.add",
                    entity_type="payment", entity_id=payment_id,
                    detail={"trade_id": trade_id, "utr": utr, "amount_inr": amount_inr},
                )
                return True, f"Recorded {utr}."

    async def existing_utrs(self, utrs: Sequence[str]) -> set:
        """
        Which of these references are already in the ledger.

        Used when a client edits a payment message: the edit has to be told
        apart from a new payment, and the UTR is what distinguishes them.
        """
        if not utrs:
            return set()
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT utr FROM payments WHERE utr = ANY($1::text[])", list(utrs)
            )
            return {r["utr"] for r in rows}

    async def recorded_amounts(self, utrs: Sequence[str]) -> dict:
        """
        What the ledger holds for each of these references.

        Knowing a reference exists is not enough to answer an edit. An edit
        that reads back exactly what was already recorded changed nothing and
        deserves no reply; an edit where the amount now differs is somebody
        trying to restate a figure that is already in the books, which the
        Bridge has to hear about. Only the amounts distinguish the two.
        """
        if not utrs:
            return {}
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT utr, amount_inr FROM payments WHERE utr = ANY($1::text[])",
                list(utrs),
            )
            return {r["utr"]: r["amount_inr"] for r in rows}

    async def trade_payments(self, trade_id: int) -> list[asyncpg.Record]:
        async with self.pool.acquire() as conn:
            return await conn.fetch(
                """
                SELECT p.utr, p.amount_inr, b.account_name
                FROM payments p
                JOIN bank_accounts b ON b.id = p.beneficiary_account_id
                WHERE p.trade_id = $1
                ORDER BY p.sequence_no
                """,
                trade_id,
            )

    async def trade_paid_total(self, trade_id: int) -> Decimal:
        async with self.pool.acquire() as conn:
            return await conn.fetchval(
                "SELECT COALESCE(SUM(amount_inr), 0) FROM payments WHERE trade_id = $1",
                trade_id,
            )

    # --------------------------------------------------------------- deposits

    # -------------------------------------------------- trade lifecycle

    async def trade_detail(self, trade_id: int) -> Optional[asyncpg.Record]:
        async with self.pool.acquire() as conn:
            return await conn.fetchrow(
                """
                SELECT t.*,
                       COALESCE(t.supplier_label_at_trade, s.label)
                           AS supplier_label,
                       c.label AS client_label,
                       COALESCE((SELECT SUM(amount_inr) FROM payments
                                 WHERE trade_id = t.id), 0) AS paid_inr
                FROM trades t
                JOIN parties s ON s.id = t.supplier_id
                JOIN parties c ON c.id = t.client_id
                WHERE t.id = $1
                """,
                trade_id,
            )

    async def list_open_trades(self) -> list[asyncpg.Record]:
        async with self.pool.acquire() as conn:
            return await conn.fetch(
                """
                SELECT t.id, t.reference, t.inr_expected,
                       COALESCE(t.supplier_label_at_trade, s.label)
                           AS supplier_label,
                       c.label AS client_label,
                       COALESCE((SELECT sum(p.amount_inr) FROM payments p
                                 WHERE p.trade_id = t.id), 0) AS paid_inr
                FROM trades t
                JOIN parties s ON s.id = t.supplier_id
                JOIN parties c ON c.id = t.client_id
                WHERE t.status IN ('open', 'awaiting_payment')
                ORDER BY t.opened_at
                """
            )

    async def repriceable_trades(self) -> list[asyncpg.Record]:
        """
        Every live trade, priced as it stands beside the rate now in force.

        The three facts that decide whether it may be moved travel with it —
        instructed_at, paid_inr, and whether it is already on the newest
        rate — so the Bridge is told WHY a trade cannot be repriced instead
        of simply not being offered it. Not knowing his options is what made
        him cancel on 16 September.
        """
        async with self.pool.acquire() as conn:
            return await conn.fetch(
                """
                SELECT t.id, t.reference, t.usdt_received, t.rate_id,
                       t.supply_rate, t.sell_rate,
                       t.inr_expected, t.usdt_owed_client,
                       t.instructed_at,
                       COALESCE(t.supplier_label_at_trade, s.label)
                           AS supplier_label,
                       c.label AS client_label,
                       COALESCE((SELECT sum(p.amount_inr) FROM payments p
                                 WHERE p.trade_id = t.id), 0) AS paid_inr,
                       r.id          AS current_rate_id,
                       r.supply_rate AS current_supply_rate,
                       r.sell_rate   AS current_sell_rate
                FROM trades t
                JOIN parties s ON s.id = t.supplier_id
                JOIN parties c ON c.id = t.client_id
                LEFT JOIN LATERAL (
                    SELECT id, supply_rate, sell_rate
                    FROM rates
                    WHERE supplier_id = t.supplier_id AND client_id = t.client_id
                    ORDER BY created_at DESC
                    LIMIT 1
                ) r ON TRUE
                WHERE t.status IN ('open', 'awaiting_payment')
                ORDER BY t.opened_at
                """
            )

    async def reprice_trade(
        self, *, trade_id: int, actor_party_id: int,
    ) -> tuple[bool, str, Optional[dict]]:
        """
        Move an open, uninstructed, unpaid trade onto the rate now in force.

        Bridge, 14 September 2026:

            the rate has changed but the funds have come
            Can i have the option to change the rate and it reflect

        A trade snapshots its rate on purpose, so that a later /setrate cannot
        silently rewrite arithmetic already agreed. The cost of that is a rate
        moving between the deposit landing and the instruction going out,
        leaving the trade on the old one with no way to correct it. Without
        this command his only lever is /cancel — and cancelling is what took
        Malegao - Sam and GS Group out of the client's matcher on 16 September
        and lost the slips.

        The guards are the same as deploy/reprice-open-trade.sql and are not
        negotiable:

          instructed   REFUSED. The client is holding a message naming a
                       figure. Moving the total underneath it is exactly the
                       11 September fault, where a trade instructed at
                       ₹197,054 quietly became ₹515,054.

          any payment  REFUSED. Money already in was priced at the old rate.
                       Repricing the whole trade would restate settled money.

        Everything is re-checked here under FOR UPDATE rather than trusted
        from the picker. An instruction can go out, or a payment land, in the
        seconds between the Bridge seeing the list and tapping confirm, and
        that gap is precisely where this would do harm.

        The new rate is read from the rates table, never passed in, so the
        figure applied is the one /setrate recorded — with its current-rate
        display, its loss warning and its attribution.
        """
        from core.money import inr_to_usdt, round_usdt, usdt_to_inr

        async with self.pool.acquire() as conn:
            async with conn.transaction():
                t = await conn.fetchrow(
                    """
                    SELECT t.*,
                       COALESCE(t.supplier_label_at_trade, s.label)
                           AS supplier_label,
                       c.label AS client_label
                    FROM trades t
                    JOIN parties s ON s.id = t.supplier_id
                    JOIN parties c ON c.id = t.client_id
                    WHERE t.id = $1
                    FOR UPDATE OF t
                    """,
                    trade_id,
                )
                if t is None:
                    return False, "That trade no longer exists.", None

                if t["status"] not in ("open", "awaiting_payment"):
                    return False, (
                        f"{t['reference']} is {t['status']}, not open. "
                        "Nothing was changed."
                    ), None

                if t["instructed_at"] is not None:
                    return False, (
                        f"{t['reference']} has already been issued to the "
                        "client — they are holding that figure.\n\n"
                        "Repricing it underneath them is the one thing this "
                        "will not do. Cancel and re-issue instead."
                    ), None

                paid = await conn.fetchval(
                    "SELECT COALESCE(sum(amount_inr), 0) FROM payments WHERE trade_id = $1",
                    trade_id,
                )
                if paid:
                    return False, (
                        f"{t['reference']} already has ₹{paid:,.0f} paid "
                        "against it at the old rate.\n\n"
                        "Repricing now would restate money that is already "
                        "settled. Nothing was changed."
                    ), None

                r = await conn.fetchrow(
                    """
                    SELECT id, supply_rate, sell_rate
                    FROM rates
                    WHERE supplier_id = $1 AND client_id = $2
                    ORDER BY created_at DESC
                    LIMIT 1
                    """,
                    t["supplier_id"], t["client_id"],
                )
                if r is None:
                    return False, (
                        "There is no rate set for that pairing at all. "
                        "Set one with /setrate first."
                    ), None

                if r["id"] == t["rate_id"]:
                    return False, (
                        f"{t['reference']} is already on the rate in force "
                        f"({r['supply_rate']} / {r['sell_rate']}).\n\n"
                        "Set the new rate with /setrate first, then reprice."
                    ), None

                usdt = t["usdt_received"]
                new_inr = usdt_to_inr(usdt, r["supply_rate"])
                new_owed = inr_to_usdt(new_inr, r["sell_rate"])
                new_margin = round_usdt(Decimal(usdt) - new_owed)

                await conn.execute(
                    """
                    UPDATE trades
                    SET rate_id          = $2,
                        supply_rate      = $3,
                        sell_rate        = $4,
                        inr_expected     = $5,
                        usdt_owed_client = $6,
                        margin_usdt      = $7
                    WHERE id = $1
                    """,
                    trade_id, r["id"], r["supply_rate"], r["sell_rate"],
                    new_inr, new_owed, new_margin,
                )
                await self.audit(
                    conn, actor_party_id=actor_party_id, action="trade.reprice",
                    entity_type="trade", entity_id=trade_id,
                    detail={
                        "reference":   t["reference"],
                        "usdt":        usdt,
                        "from_rates":  f"{t['supply_rate']} / {t['sell_rate']}",
                        "to_rates":    f"{r['supply_rate']} / {r['sell_rate']}",
                        "from_inr":    t["inr_expected"],
                        "to_inr":      new_inr,
                        "from_owed":   t["usdt_owed_client"],
                        "to_owed":     new_owed,
                    },
                )
                return True, f"{t['reference']} repriced.", {
                    "reference":       t["reference"],
                    "supplier_label":  t["supplier_label"],
                    "client_label":    t["client_label"],
                    "usdt":            usdt,
                    "old_supply":      t["supply_rate"],
                    "old_sell":        t["sell_rate"],
                    "new_supply":      r["supply_rate"],
                    "new_sell":        r["sell_rate"],
                    "old_inr":         t["inr_expected"],
                    "new_inr":         new_inr,
                    "old_owed":        t["usdt_owed_client"],
                    "new_owed":        new_owed,
                }

    async def prior_payouts_for_trade(self, trade_id: int) -> list[asyncpg.Record]:
        """
        USDT that already left for this client, for about this amount, since
        this trade's first deposit landed.

        WHAT THIS IS FOR (live, 18 September 2026)

        Malegao's 2,354 and GS Group's 7,000 arrived on the 16th, the Bridge
        paid the client 2,321.21 and 6,922.00 within minutes, and both trades
        were then cancelled before the client was ever invoiced. Reopening
        them as SUPB5 and SUPD2 put ₹995,495 back on the client — correctly —
        but it also put two copy-ready USDT figures in front of the Bridge for
        money he had already sent. 9,243 USDT, one tap from going twice.

        The bot could see it the whole time. A payout is recorded as a deposit
        on the client's wallet and never carries a trade_id, so the evidence
        was sitting in the table with nothing reading it.

        WHY THE WINDOW STARTS AT THE DEPOSIT

        In normal operation the Bridge pays the client just AFTER issuing —
        SUPB4 was instructed at 13:10:31 and paid at 13:11:23. So at the
        moment of issue there is usually nothing here, and a hit means the
        order of events was unusual, which is exactly when he needs telling.

        WHY IT MATCHES ON AMOUNT

        One client has one payout wallet, shared by every supplier, so the
        window alone catches every other vendor's payouts too. The amount is
        what identifies it. The tolerance is 2% because the sell rate moves
        between a hand payment and a reopened trade — 107.5 became 107.7 here,
        which is the difference between 2,321.21 and 2,321.22.

        WHY IT COUNTS RATHER THAN EXCLUDES

        Run against the live rows before anyone relied on it, this reported
        two transfers for SUPB5 — the 2,321.21 it should have, and SUPB4's
        2,321.22 from the following day. SUPB4 is a separate settled trade
        whose payout is spoken for, but nothing in the row says so: a payout
        never carries a trade_id, which is the whole reason this function has
        to exist.

        The obvious fix was to drop any payout some other instructed trade
        could account for. That is worse. One instructed trade would then
        silence ANY number of matching payouts, so a genuinely unpaid one
        would go unmentioned — and missing a real one is the failure this
        guard exists to prevent, where a spurious one only costs a tap.

        So it compares counts. If the matching payouts outnumber the other
        instructed trades that could account for them, at least one is
        unaccounted for and all of them are shown, because the bot honestly
        cannot say which. A vendor who settles the same figure five times
        over, all issued and all paid, has five of each and hears nothing.

        Live: SUPB5 sees two payouts against one claimant (SUPB4), so it
        speaks — correctly, since SUPB3's 2,321.21 went out on the 16th and
        was never billed to anyone.

        A warning, never a block. The Bridge may have good reason.
        """
        async with self.pool.acquire() as conn:
            return await conn.fetch(
                """
                WITH t AS (
                    SELECT tr.id, tr.wallet_id, tr.usdt_owed_client AS owed,
                           (SELECT min(d.detected_at) FROM deposits d
                            WHERE d.trade_id = tr.id) AS since
                    FROM trades tr
                    WHERE tr.id = $1
                ),
                pay AS (
                    SELECT d.amount_usdt, d.tx_hash, d.detected_at
                    FROM t
                    JOIN wallets iw ON iw.id = t.wallet_id
                    JOIN wallets pw ON pw.id = iw.payout_wallet_id
                    JOIN deposits d ON d.wallet_id = pw.id
                    WHERE d.trade_id IS NULL
                      AND t.since IS NOT NULL
                      AND t.owed > 0
                      AND d.detected_at >= t.since
                      AND abs(d.amount_usdt - t.owed)
                            <= greatest(t.owed * 0.02, 0.01)
                ),
                claimants AS (
                    SELECT count(*) AS n
                    FROM t
                    JOIN wallets iw ON iw.id = t.wallet_id
                    JOIN wallets ow
                      ON ow.payout_wallet_id = iw.payout_wallet_id
                    JOIN trades o
                      ON o.wallet_id = ow.id AND o.id <> t.id
                    WHERE o.instructed_at IS NOT NULL
                      AND abs(o.usdt_owed_client - t.owed)
                            <= greatest(t.owed * 0.02, 0.01)
                )
                SELECT p.amount_usdt, p.tx_hash, p.detected_at
                FROM pay p, claimants c
                WHERE (SELECT count(*) FROM pay) > c.n
                ORDER BY p.detected_at
                """,
                trade_id,
            )

    async def recent_completed_trades(self, limit: int = 10) -> list[asyncpg.Record]:
        async with self.pool.acquire() as conn:
            return await conn.fetch(
                """
                SELECT t.id, t.reference, t.completed_at,
                       COALESCE(t.supplier_label_at_trade, s.label)
                           AS supplier_label,
                       c.label AS client_label
                FROM trades t
                JOIN parties s ON s.id = t.supplier_id
                JOIN parties c ON c.id = t.client_id
                WHERE t.status = 'completed'
                ORDER BY t.completed_at DESC
                LIMIT $1
                """,
                limit,
            )

    async def correctable_trades(self, limit: int = 15) -> list[asyncpg.Record]:
        """
        Trades a correction can reach: the live ones AND the recently closed.

        /correct offered only completed trades until 5 October 2026, on the
        reasoning that a live trade can be fixed by carrying on. It cannot. A
        payment recorded against the wrong OPEN order is wrong now, and the
        Bridge had no way to touch it:

            Supa44 not on list
            also on /correct, it only shows list of completed
            not live
            — Bridge, 5 October 2026, 12:07am

        ₹255,000 had landed on the wrong vendor's order and the only way out
        was hand-written SQL at midnight. Live trades come first because a
        live mistake is the urgent one.
        """
        async with self.pool.acquire() as conn:
            return await conn.fetch(
                """
                SELECT t.id, t.reference, t.status::text AS status,
                       t.completed_at, t.inr_expected,
                       COALESCE(t.supplier_label_at_trade, s.label)
                           AS supplier_label,
                       c.label AS client_label,
                       COALESCE((SELECT sum(p.amount_inr) FROM payments p
                                 WHERE p.trade_id = t.id), 0) AS paid_inr
                FROM trades t
                JOIN parties s ON s.id = t.supplier_id
                JOIN parties c ON c.id = t.client_id
                WHERE t.status IN ('open', 'awaiting_payment', 'completed')
                ORDER BY (t.status = 'completed'),
                         COALESCE(t.completed_at, t.opened_at) DESC
                LIMIT $1
                """,
                limit,
            )

    async def _reopen_if_short(self, conn, trade_id: int) -> Optional[str]:
        """
        A completed trade that is no longer covered goes back to open.

        Taking money off a trade and leaving it marked completed is how an
        order comes to claim it was paid when it was not — and unlike a
        missing message, nothing on screen says so. 4 October 2026: ₹255,000
        bounced, was removed from BRAV14, and the trade sat `completed` and
        ₹255,000 short until it was reopened by hand. The Bridge found it:

            actually no it doesnt, can we ensure that it does in future?

        So reopening stops being a second step the operator has to remember.
        Returns the reference if it reopened, None if nothing needed doing.

        Deliberately one-way. A trade that is still covered is left alone:
        closing one is claim_completion's job, and two things deciding a
        trade is finished is two things that can disagree.
        """
        t = await conn.fetchrow(
            """
            SELECT t.reference, t.status::text AS status, t.inr_expected,
                   COALESCE((SELECT sum(p.amount_inr) FROM payments p
                             WHERE p.trade_id = t.id), 0) AS paid
            FROM trades t WHERE t.id = $1
            """,
            trade_id,
        )
        if t is None or t["status"] != "completed":
            return None
        if t["paid"] >= t["inr_expected"]:
            return None

        await conn.execute(
            "UPDATE trades SET status = 'awaiting_payment', completed_at = NULL "
            "WHERE id = $1",
            trade_id,
        )
        await self.audit(
            conn, actor_party_id=None, action="trade.reopened_when_short",
            entity_type="trade", entity_id=trade_id,
            detail={"reference": t["reference"], "paid": t["paid"],
                    "expected": t["inr_expected"]},
        )
        return t["reference"]

    async def move_payment(
        self, *, payment_id: int, to_trade_id: int, actor_party_id: int,
        reason: str,
    ) -> tuple[bool, str]:
        """
        Re-attribute a payment to the order it actually belongs to.

        Promised to the Bridge on 1 October as the backstop for when the bot
        puts money on the wrong order, and not built. On 4 October it was
        needed: a ₹255,000 replacement landed on IndoLondon's order because
        Uncle's was still wrongly marked complete, and the only route back was
        SQL written by hand at ten past midnight.

        Removing and re-pasting is not the same thing. UTRs are globally
        unique, so the client has to be asked to send a slip again for money
        they already sent — and the trail of what actually happened is lost.

        The beneficiary account moves with it where it can: the destination
        vendor's registration of the SAME physical account. That is the whole
        shape of this problem — one account, several vendors — so the account
        number stays true and only the vendor changes. If the destination has
        no such registration the original is kept, because a payment pointing
        at the account it was genuinely paid into is better than one pointing
        at the right vendor's wrong account.

        Both ends are then checked: the source may no longer be covered, and
        the destination may now be. The first is put right here; the second is
        left to claim_completion, so the closing summaries go out the way they
        always do.
        """
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                p = await conn.fetchrow(
                    """
                    SELECT p.id, p.utr, p.amount_inr, p.trade_id,
                           p.beneficiary_account_id,
                           b.account_number, b.ifsc,
                           t.reference AS from_reference
                    FROM payments p
                    LEFT JOIN bank_accounts b ON b.id = p.beneficiary_account_id
                    JOIN trades t ON t.id = p.trade_id
                    WHERE p.id = $1
                    FOR UPDATE OF p
                    """,
                    payment_id,
                )
                if p is None:
                    return False, "That payment no longer exists."
                if p["trade_id"] == to_trade_id:
                    return False, (
                        f"{p['utr']} is already on {p['from_reference']}."
                    )

                dest = await conn.fetchrow(
                    "SELECT id, reference, supplier_id, status::text AS status "
                    "FROM trades WHERE id = $1 FOR UPDATE",
                    to_trade_id,
                )
                if dest is None:
                    return False, "That order no longer exists."
                if dest["status"] == "cancelled":
                    return False, (
                        f"{dest['reference']} is cancelled. Money cannot be "
                        "moved onto a trade that was abandoned."
                    )

                # The destination vendor's registration of the same physical
                # account, if they have one.
                new_account = p["beneficiary_account_id"]
                if p["account_number"] is not None:
                    same = await conn.fetchval(
                        """
                        SELECT id FROM bank_accounts
                        WHERE party_id = $1 AND account_number = $2
                          AND ifsc = $3 AND is_active
                        LIMIT 1
                        """,
                        dest["supplier_id"], p["account_number"], p["ifsc"],
                    )
                    if same is not None:
                        new_account = same

                await conn.execute(
                    "UPDATE payments SET trade_id = $2, beneficiary_account_id = $3 "
                    "WHERE id = $1",
                    payment_id, to_trade_id, new_account,
                )

                detail = {
                    "utr": p["utr"], "amount_inr": p["amount_inr"],
                    "from_trade": p["from_reference"],
                    "to_trade": dest["reference"], "reason": reason,
                }
                await self.audit(
                    conn, actor_party_id=actor_party_id, action="payment.moved",
                    entity_type="payment", entity_id=payment_id, detail=detail,
                )

                reopened = await self._reopen_if_short(conn, p["trade_id"])

                msg = (f"Moved {p['utr']} (₹{p['amount_inr']:,.0f}) from "
                       f"{p['from_reference']} to {dest['reference']}.")
                if reopened:
                    msg += f"\n\n{reopened} is no longer covered, so it is open again."
                return True, msg

    async def nominate_account(
        self, *, supplier_id: int, account_id: int, actor_party_id: int,
    ) -> Optional[str]:
        """
        Attach the supplier's chosen account to their open trade.

        Returns the trade reference if one was open, or None if the deposit has
        not been detected yet. The nomination is not lost in that case - the
        most recent one is applied when the trade opens.
        """
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    """
                    UPDATE trades SET nominated_account_id = $2
                    WHERE id = (
                        SELECT id FROM trades
                        WHERE supplier_id = $1
                          AND status IN ('open', 'awaiting_payment')
                          -- Never re-nominate a trade whose instruction has
                          -- already been sent. The client is holding a message
                          -- naming an account; changing it here changes nothing
                          -- in their chat and leaves the record disagreeing
                          -- with what they were actually told.
                          --
                          -- Live on 11 September 2026: SUPB1 was instructed at
                          -- 16:37 and re-nominated at 17:14 by a /send that was
                          -- really about the next deposit.
                          --
                          -- With no uninstructed trade this returns nothing,
                          -- which is the correct answer — the claim stays in
                          -- pending_sends and latest_nomination hands it to
                          -- the next trade that opens.
                          AND instructed_at IS NULL
                        ORDER BY opened_at DESC LIMIT 1
                    )
                    RETURNING reference
                    """,
                    supplier_id, account_id,
                )
                await self.audit(
                    conn, actor_party_id=actor_party_id, action="trade.account_nominated",
                    entity_type="bank_account", entity_id=account_id,
                    detail={
                        "supplier_id": supplier_id,
                        "trade_reference": row["reference"] if row else None,
                    },
                )
                return row["reference"] if row else None

    async def latest_nomination(self, supplier_id: int) -> Optional[int]:
        """
        An account this supplier has nominated and NOT yet used.

        Used when a deposit is detected after the supplier has already run
        /send, so their choice is not lost to the ordering of the two events.

        WHY IT READS pending_sends AND NOT THE AUDIT LOG

        It used to take the most recent 'trade.account_nominated' entry in the
        audit log. That log is a permanent record of everything that has ever
        happened, so the query returned a nomination made hours earlier for a
        trade long since closed — and every new deposit from that supplier
        arrived pre-filled with it.

        Live, 11 September 2026: Supplier A nominated Ekta traders at 15:42
        for SUPA1. At 21:36 a fresh 14,151 USDT deposit opened SUPA3 and the
        Bridge was shown "Supplier nominated: Ekta traders" for a trade nobody
        had said anything about. The supplier then chose a different account
        entirely. The Bridge: "money sent, but no one chose supplier... why
        did it default? its should not do that."

        A default that looks like a decision is worse than no default at all —
        it invites the Bridge to confirm an account the supplier never asked
        for, and the money goes to the wrong place.

        pending_sends holds exactly the right thing: a claim made and not yet
        attached to a trade. on_supplier_deposit matches it immediately after
        opening the trade, so each nomination is offered once and then stops
        being offered. No claim outstanding means no nomination, and the
        Bridge is told so plainly.
        """
        async with self.pool.acquire() as conn:
            return await conn.fetchval(
                """
                SELECT bank_account_id FROM pending_sends
                WHERE supplier_id = $1
                  AND matched_trade_id IS NULL
                  AND bank_account_id IS NOT NULL
                ORDER BY created_at DESC
                LIMIT 1
                """,
                supplier_id,
            )

    # ----------------------------------------------------------- pending sends

    async def record_pending_send(
        self, *, supplier_id: int, account_id: int, hash_url: str | None,
    ) -> None:
        """
        A supplier's claim that they have sent. Quiet until funds land.

        If a trade for this supplier is ALREADY open, the funds have landed
        first and the claim is answered the moment it is made.

        Suppliers do it in both orders, and the deposit arriving first is the
        common one — the monitor sees the chain within seconds, while /send is
        typed by a person afterwards. Matching only on the deposit side left
        those claims unmatched for ever, and thirty minutes later the Bridge
        was told a supplier had not sent when the money was already in.
        That happened live on 11 September 2026 with SUPA1.
        """
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                open_trade = await conn.fetchval(
                    """
                    SELECT id FROM trades
                    WHERE supplier_id = $1 AND status IN ('open', 'awaiting_payment')
                    ORDER BY opened_at DESC LIMIT 1
                    """,
                    supplier_id,
                )
                await conn.execute(
                    """
                    INSERT INTO pending_sends (supplier_id, bank_account_id,
                                               hash_url, matched_trade_id)
                    VALUES ($1, $2, $3, $4)
                    """,
                    supplier_id, account_id, hash_url, open_trade,
                )
                await self.audit(
                    conn, actor_party_id=supplier_id, action="send.claimed",
                    entity_type="party", entity_id=supplier_id,
                    detail={"account_id": account_id, "hash": hash_url},
                )

    async def request_split_on_latest_send(self, supplier_id: int) -> bool:
        """
        Mark the claim this vendor has just made as wanting two orders.

            so Hash, the choose account, then split?
            but not amount, we just offer split 50/50
            — Bridge, 27 November 2026

        Set on the newest claim from this supplier, because it is written
        immediately after record_pending_send in the same conversation. Taking
        the newest rather than passing an id keeps the /send flow from having
        to carry one through two more screens, where a stale button could
        point at somebody else's claim after a restart.

        Returns False if there is nothing to mark, which the caller says out
        loud. A vendor told "noted" about a request that was never stored is
        the silent non-action this project keeps paying for.
        """
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    """
                    SELECT id FROM pending_sends
                     WHERE supplier_id = $1
                     ORDER BY id DESC
                     LIMIT 1
                     FOR UPDATE
                    """,
                    supplier_id,
                )
                if row is None:
                    return False

                await conn.execute(
                    "UPDATE pending_sends SET split_requested = TRUE "
                    "WHERE id = $1",
                    row["id"],
                )
                await self.audit(
                    conn, actor_party_id=supplier_id,
                    action="send.split_requested",
                    entity_type="party", entity_id=supplier_id,
                    detail={"pending_send_id": row["id"]},
                )
                return True

    async def take_split_request(self, supplier_id: int) -> bool:
        """
        Claim this vendor's outstanding split request, if they have one.

        Consuming and reading are one statement on purpose. Two polls can see
        the same deposit, and a read followed by a write would let both decide
        to split the same order — which split_trade would refuse on the
        second attempt, but only after the first had already run. Doing it in
        one UPDATE ... RETURNING means exactly one caller is told yes.

        Oldest first, matching match_pending_send: two sends in quick
        succession resolve in the order they were made.

        Marked applied BEFORE the split is attempted, deliberately. If the
        split then refuses — the order was instructed or paid in the
        meantime — the request is spent rather than retried against the next
        deposit, which would divide an order the vendor never asked about.
        A request that could not be honoured is a thing to say once, not to
        carry forward.
        """
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                UPDATE pending_sends
                   SET split_applied_at = now()
                 WHERE id = (
                     SELECT id FROM pending_sends
                      WHERE supplier_id = $1
                        AND split_requested
                        AND split_applied_at IS NULL
                      ORDER BY created_at, id
                      LIMIT 1
                      FOR UPDATE SKIP LOCKED
                 )
                RETURNING id
                """,
                supplier_id,
            )
            return row is not None

    # --------------------------------------------------------- the run-offs
    #
    # Two queries, both scoped by the observer's OWN id through the vendor
    # they were registered against. An observer passes no id of anything —
    # the party comes from the chat the command arrived in.
    #
    # NEITHER SELECTS inr_expected, usdt_received, A RATE, OR margin.
    #
    # Not "does not show" — does not select. A column that is fetched is a
    # column a later formatter can print by accident, and the whole point of
    # this role is that it is given less rather than shown less. The same
    # reasoning as vendor_statement_rows, and the same test reads the SELECT.

    async def observer_recent_payments(
        self, observer_id: int, *, limit: int = 30,
    ) -> list[asyncpg.Record]:
        """
        Payments on the watched vendor's deals, newest last.

        collected_inr is the running total on THAT deal at the time of
        reading — not a percentage and not a figure out of a total, because
        both of those state the size of the deal.
        """
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT p.utr, p.amount_inr, p.created_at,
                       t.reference,
                       (SELECT sum(q.amount_inr) FROM payments q
                         WHERE q.trade_id = t.id
                           AND q.id <= p.id)         AS collected_inr
                  FROM payments p
                  JOIN trades t ON t.id = p.trade_id
                  JOIN parties o ON o.observes_supplier_id = t.supplier_id
                 WHERE o.id = $1
                 ORDER BY p.created_at DESC
                 LIMIT $2
                """,
                observer_id, limit,
            )
            return list(reversed(rows))

    async def observer_today(self, observer_id: int) -> Optional[asyncpg.Record]:
        """
        What the watched vendor has collected today, and over how many
        payments. Counted to midnight in the desk's own day.
        """
        async with self.pool.acquire() as conn:
            return await conn.fetchrow(
                """
                SELECT count(*)              AS payments,
                       sum(p.amount_inr)     AS total_inr
                  FROM payments p
                  JOIN trades t ON t.id = p.trade_id
                  JOIN parties o ON o.observes_supplier_id = t.supplier_id
                 WHERE o.id = $1
                   AND p.created_at >= date_trunc('day', now())
                """,
                observer_id,
            )

    async def payments_to_tell_observers(self) -> list[asyncpg.Record]:
        """
        Payments on a watched vendor that the run-offs have not been sent.

        Only vendors somebody is actually watching. A desk with no observer
        groups at all does no work here, and a payment on an unwatched
        vendor is stamped by take_... below so it is not re-examined for
        ever.
        """
        async with self.pool.acquire() as conn:
            return await conn.fetch(
                """
                SELECT p.id, p.utr, p.amount_inr, p.created_at,
                       t.reference, t.supplier_id,
                       (SELECT sum(q.amount_inr) FROM payments q
                         WHERE q.trade_id = t.id
                           AND q.id <= p.id)        AS collected_inr
                  FROM payments p
                  JOIN trades t ON t.id = p.trade_id
                 WHERE p.observed_at IS NULL
                   AND EXISTS (SELECT 1 FROM parties o
                                WHERE o.observes_supplier_id = t.supplier_id
                                  AND o.role = 'observer' AND o.is_active)
                 ORDER BY p.id
                 LIMIT 50
                """
            )

    async def mark_payment_observed(self, payment_id: int) -> bool:
        """
        Claim one payment for sending, exactly once.

        Stamped in the same statement that reads it, so two sweeps landing
        together cannot both send the same payment. The caller sends only
        if this returns True.
        """
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                UPDATE payments SET observed_at = now()
                 WHERE id = $1 AND observed_at IS NULL
                RETURNING id
                """,
                payment_id,
            )
            return row is not None

    async def completions_to_tell_observers(self) -> list[asyncpg.Record]:
        """Finished deals on a watched vendor that have not been announced."""
        async with self.pool.acquire() as conn:
            return await conn.fetch(
                """
                SELECT t.id, t.reference, t.supplier_id,
                       COALESCE((SELECT sum(p.amount_inr) FROM payments p
                                  WHERE p.trade_id = t.id), 0) AS collected_inr
                  FROM trades t
                 WHERE t.status = 'completed'
                   AND t.observer_closed_at IS NULL
                   AND EXISTS (SELECT 1 FROM parties o
                                WHERE o.observes_supplier_id = t.supplier_id
                                  AND o.role = 'observer' AND o.is_active)
                 ORDER BY t.id
                 LIMIT 20
                """
            )

    async def mark_completion_observed(self, trade_id: int) -> bool:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                UPDATE trades SET observer_closed_at = now()
                 WHERE id = $1 AND observer_closed_at IS NULL
                RETURNING id
                """,
                trade_id,
            )
            return row is not None

    async def stamp_unwatched(self) -> int:
        """
        Stamp payments and completions belonging to vendors nobody watches.

        Housekeeping, not a disclosure decision. Without it every sweep
        re-reads the same growing set of rows that will never be sent, and
        the day somebody registers an observer the backlog goes out at once
        — months of a vendor's collections into a group created that
        morning. The migration does this for everything existing; this
        keeps it true afterwards.
        """
        async with self.pool.acquire() as conn:
            a = await conn.execute(
                """
                UPDATE payments p SET observed_at = now()
                  FROM trades t
                 WHERE t.id = p.trade_id
                   AND p.observed_at IS NULL
                   AND NOT EXISTS (SELECT 1 FROM parties o
                                    WHERE o.observes_supplier_id = t.supplier_id
                                      AND o.role = 'observer' AND o.is_active)
                """
            )
            b = await conn.execute(
                """
                UPDATE trades SET observer_closed_at = now()
                 WHERE status = 'completed'
                   AND observer_closed_at IS NULL
                   AND NOT EXISTS (SELECT 1 FROM parties o
                                    WHERE o.observes_supplier_id = trades.supplier_id
                                      AND o.role = 'observer' AND o.is_active)
                """
            )
            return int(a.split()[-1]) + int(b.split()[-1])

    async def set_observed_supplier(
        self, *, observer_id: int, supplier_id: int, actor_party_id: int,
    ) -> None:
        """
        Point a run-off group at the vendor it watches.

        Separate from add_party because add_party knows nothing about roles
        that carry a reference. The trigger on the column refuses anything
        that is not a supplier, so this cannot quietly point a group at the
        client.
        """
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    "UPDATE parties SET observes_supplier_id = $2 WHERE id = $1",
                    observer_id, supplier_id,
                )
                await self.audit(
                    conn, actor_party_id=actor_party_id,
                    action="observer.attached", entity_type="party",
                    entity_id=observer_id,
                    detail={"observes_supplier_id": supplier_id},
                )

    async def observers_of(self, supplier_id: int) -> list[asyncpg.Record]:
        """
        The groups watching this vendor, for pushing a payment to them.

        A list rather than one row: the column is on the observer, so a
        vendor may be watched by more than one group without this needing
        to change.
        """
        async with self.pool.acquire() as conn:
            return await conn.fetch(
                """
                SELECT id, label, telegram_chat_id
                  FROM parties
                 WHERE observes_supplier_id = $1
                   AND role = 'observer'
                   AND is_active
                 ORDER BY id
                """,
                supplier_id,
            )

    async def splittable_fresh_trade(
        self, supplier_id: int,
    ) -> Optional[asyncpg.Record]:
        """
        This vendor's order that could still be divided, if they have one.

        WHY THIS EXISTS — 3 DECEMBER 2026

            also noted by vendor, split is not showing as an option on the
            groups for them? — Bridge

        It never showed. The offer was written into the branch of /send
        that runs when the vendor has NOTHING open, on the reasoning that an
        existing order means the deposit merged into it and must not be
        divided.

        That reasoning missed the ordinary sequence. The monitor sees the
        USDT before the vendor types anything — twelve seconds before, on
        3 December — so by the time they reach the account step, their own
        deposit has already opened its own fresh order. The nomination
        attaches to that, and the offer was suppressed by the very order it
        should have been dividing. Fifteen claims over three days, not one
        split request among them.

        So the question is asked of the order rather than of whether one
        exists: is it fresh, untouched, and still only this deposit?

        THE CONDITIONS ARE split_trade's OWN

        Not a second opinion. If this says yes and split_trade then refuses,
        the vendor is told nothing happened and nobody knows why — so these
        mirror its guards exactly, and tests/test_split_into_two_orders.py
        is what stops the two drifting.
        """
        async with self.pool.acquire() as conn:
            return await conn.fetchrow(
                """
                SELECT t.id, t.reference, t.usdt_received
                  FROM trades t
                 WHERE t.supplier_id = $1
                   AND t.status IN ('open', 'awaiting_payment')
                   AND t.instructed_at IS NULL
                   AND t.usdt_received > 0
                   AND t.split_from_trade_id IS NULL
                   AND NOT EXISTS (SELECT 1 FROM payments p
                                    WHERE p.trade_id = t.id)
                   AND NOT EXISTS (SELECT 1 FROM trades c
                                    WHERE c.split_from_trade_id = t.id)
                   -- One deposit only. A second tranche means the vendor
                   -- sent twice into one order, and halving that total
                   -- divides money they did not ask about.
                   AND (SELECT count(*) FROM deposits d
                         WHERE d.trade_id = t.id) = 1
                 ORDER BY t.opened_at DESC
                 LIMIT 1
                """,
                supplier_id,
            )

    async def deposit_opened_a_fresh_trade(
        self, deposit_id: int,
    ) -> Optional[asyncpg.Record]:
        """
        The trade this deposit opened, or None if it joined an existing one.

        "Fresh" is asked of the data rather than remembered from the code
        path: a trade carrying exactly one deposit is one this deposit
        opened. on_supplier_deposit knows the same thing while it runs, but
        passing it out would mean the answer depended on nobody changing the
        control flow there later — and that function has an early return in
        the middle of it.

        It matters because a deposit that MERGED must never be divided:

            fresh order, so one already there is on its own, this is new
            — Bridge, 27 November 2026

        Splitting a merged total would move figures the Bridge has already
        been issuing against.
        """
        async with self.pool.acquire() as conn:
            return await conn.fetchrow(
                """
                SELECT t.id AS trade_id, t.supplier_id, t.reference,
                       t.usdt_received
                  FROM deposits d
                  JOIN trades t ON t.id = d.trade_id
                 WHERE d.id = $1
                   AND (SELECT count(*) FROM deposits x
                         WHERE x.trade_id = t.id) = 1
                """,
                deposit_id,
            )

    async def match_pending_send(self, *, supplier_id: int, trade_id: int) -> None:
        """
        Tie the oldest outstanding claim from this supplier to a real deposit.

        Oldest first, so two sends in quick succession resolve in the order
        they were made rather than leaving the earlier one to be reported as
        missing while the later one is matched.
        """
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                UPDATE pending_sends SET matched_trade_id = $2
                WHERE id = (
                    SELECT id FROM pending_sends
                    WHERE supplier_id = $1 AND matched_trade_id IS NULL
                    ORDER BY created_at
                    LIMIT 1
                )
                """,
                supplier_id, trade_id,
            )

    async def stale_pending_sends(self, older_than_minutes: int) -> list[asyncpg.Record]:
        """Claims with no deposit behind them, not yet reported."""
        async with self.pool.acquire() as conn:
            return await conn.fetch(
                """
                SELECT ps.id, ps.hash_url, ps.created_at,
                       p.label AS supplier_label,
                       b.account_name
                FROM pending_sends ps
                JOIN parties p ON p.id = ps.supplier_id
                LEFT JOIN bank_accounts b ON b.id = ps.bank_account_id
                WHERE ps.matched_trade_id IS NULL
                  AND ps.alerted_at IS NULL
                  AND ps.created_at < now() - make_interval(mins => $1)
                  -- Belt and braces. Even if a claim somehow escaped matching,
                  -- a supplier with a live trade has plainly sent, and telling
                  -- the Bridge otherwise is worse than staying quiet: a false
                  -- "they have not sent" makes them doubt every true one.
                  AND NOT EXISTS (
                      SELECT 1 FROM trades t
                      WHERE t.supplier_id = ps.supplier_id
                        AND t.status IN ('open', 'awaiting_payment')
                  )
                ORDER BY ps.created_at
                """,
                older_than_minutes,
            )

    async def outstanding_claims(self) -> list[asyncpg.Record]:
        """
        Every "I have sent" with no deposit behind it yet.

        Unlike stale_pending_sends this ignores age and whether it has been
        reported — it is the Bridge asking what is outstanding, not the
        monitor deciding what to raise.
        """
        async with self.pool.acquire() as conn:
            return await conn.fetch(
                """
                SELECT ps.id, ps.hash_url, ps.created_at,
                       p.label AS supplier_label,
                       b.account_name
                FROM pending_sends ps
                JOIN parties p ON p.id = ps.supplier_id
                LEFT JOIN bank_accounts b ON b.id = ps.bank_account_id
                WHERE ps.matched_trade_id IS NULL
                ORDER BY ps.created_at
                """
            )

    async def drop_pending_send(
        self, *, pending_id: int, actor_party_id: int,
    ) -> tuple[bool, str]:
        """
        Withdraw a claim that is never going to be matched.

        WHY THIS EXISTS (live, 19 September 2026)

        The Bridge ran a test /send from Malegao - Sam with the hash
        "1234test", the monitor correctly reported that nothing had arrived,
        and then:

            i did a test, but i am unable to cancel it myself?

        He was right. /cancel only ever listed trades, and a claim is not a
        trade. There was no way to withdraw one at all.

        WHY IT MATTERS MORE THAN THE NAGGING

        An unmatched claim is what latest_nomination reads. So the test
        nomination — "Afrin fathima" — would have been pre-selected on
        Malegao's NEXT REAL deposit, with the Bridge shown "Supplier
        nominated: Afrin fathima" for a trade nobody had said that about.

        That is the 11 September fault exactly, arriving through a test
        instead of through the audit log: a default that reads as a decision
        is one tap away from sending a client to pay the wrong account.

        The row is deleted rather than flagged, because latest_nomination and
        stale_pending_sends both key on matched_trade_id IS NULL and a
        withdrawn claim must disappear from both. What it was survives in the
        audit log, which is the permanent record.
        """
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    """
                    SELECT ps.*, p.label AS supplier_label, b.account_name
                    FROM pending_sends ps
                    JOIN parties p ON p.id = ps.supplier_id
                    LEFT JOIN bank_accounts b ON b.id = ps.bank_account_id
                    WHERE ps.id = $1
                    FOR UPDATE OF ps
                    """,
                    pending_id,
                )
                if row is None:
                    return False, "That claim no longer exists."
                if row["matched_trade_id"] is not None:
                    return False, (
                        "That claim has already been matched to a deposit. "
                        "Nothing to withdraw."
                    )

                await conn.execute(
                    "DELETE FROM pending_sends WHERE id = $1", pending_id
                )
                await self.audit(
                    conn, actor_party_id=actor_party_id,
                    action="send.withdrawn", entity_type="party",
                    entity_id=row["supplier_id"],
                    detail={
                        "supplier": row["supplier_label"],
                        "account": row["account_name"],
                        "hash": row["hash_url"],
                        "claimed_at": row["created_at"].isoformat(),
                    },
                )
                return True, (
                    f"Withdrawn {row['supplier_label']}'s claim"
                    + (f" ({row['hash_url']})" if row["hash_url"] else "")
                    + ".\n\nIt will no longer be offered as a nomination on "
                      "their next deposit."
                )

    async def mark_pending_alerted(self, pending_id: int) -> bool:
        """Claim the right to report this one, exactly once."""
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                UPDATE pending_sends SET alerted_at = now()
                WHERE id = $1 AND alerted_at IS NULL
                RETURNING id
                """,
                pending_id,
            )
            return row is not None

    async def issue_slots(
        self, *, trade_id: int, slots: Sequence[tuple[int, Decimal]], actor_party_id: int,
    ) -> None:
        """
        Persist the payment instructions issued to the client.

        `slots` is a sequence of (bank_account_id, amount_inr). Re-issuing
        replaces the previous set rather than appending, so a corrected
        instruction does not leave the superseded one visible alongside it.
        """
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    "DELETE FROM payment_slots WHERE trade_id = $1", trade_id
                )
                for account_id, amount in slots:
                    await conn.execute(
                        """
                        INSERT INTO payment_slots (trade_id, bank_account_id, amount_inr)
                        VALUES ($1, $2, $3)
                        """,
                        trade_id, account_id, amount,
                    )
                # instructed_at is set once and never moved. Re-issuing a
                # corrected instruction for the same trade must not reopen it
                # to deposits — COALESCE keeps the original moment.
                await conn.execute(
                    """
                    UPDATE trades
                    SET status = 'awaiting_payment',
                        instructed_at = COALESCE(instructed_at, now())
                    WHERE id = $1
                    """,
                    trade_id,
                )
                await self.audit(
                    conn, actor_party_id=actor_party_id, action="trade.slots_issued",
                    entity_type="trade", entity_id=trade_id,
                    detail={"slots": [{"account_id": a, "amount_inr": m} for a, m in slots]},
                )

    async def trade_slots(self, trade_id: int) -> list[asyncpg.Record]:
        async with self.pool.acquire() as conn:
            return await conn.fetch(
                """
                SELECT ps.amount_inr, b.account_name, b.account_number, b.ifsc
                FROM payment_slots ps
                JOIN bank_accounts b ON b.id = ps.bank_account_id
                WHERE ps.trade_id = $1
                ORDER BY ps.id
                """,
                trade_id,
            )

    async def cancel_trade(
        self, *, trade_id: int, actor_party_id: int, reason: str,
    ) -> tuple[bool, str]:
        """
        E4: only the Bridge may cancel, and only before completion.

        Payments already logged are kept. Deleting them would destroy the record
        of money the client has genuinely sent, which is exactly what someone
        would need to see when working out why a trade was abandoned.
        """
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                trade = await conn.fetchrow(
                    "SELECT status, reference FROM trades WHERE id = $1 FOR UPDATE",
                    trade_id,
                )
                if trade is None:
                    return False, "That trade no longer exists."
                if trade["status"] == "completed":
                    return False, (
                        f"{trade['reference']} is already completed. "
                        "Use /correct to reopen it instead."
                    )
                if trade["status"] == "cancelled":
                    return False, f"{trade['reference']} is already cancelled."

                await conn.execute(
                    "UPDATE trades SET status = 'cancelled' WHERE id = $1", trade_id
                )
                # Same rule as completion: a dead order collects nothing, so
                # the shared-account path pointing at it is closed and the
                # next payment asks again.
                await conn.execute(
                    """
                    UPDATE collection_paths
                    SET cleared_at = now(), cleared_why = 'the order was cancelled'
                    WHERE trade_id = $1 AND cleared_at IS NULL
                    """,
                    trade_id,
                )
                await self.audit(
                    conn, actor_party_id=actor_party_id, action="trade.cancel",
                    entity_type="trade", entity_id=trade_id,
                    detail={"reason": reason, "previous_status": trade["status"]},
                )
                return True, f"{trade['reference']} cancelled."

    async def stranded_deposits(self, trade_id: int) -> list[asyncpg.Record]:
        """Deposits still sitting on a cancelled trade, with nothing to pay them."""
        async with self.pool.acquire() as conn:
            return await conn.fetch(
                """
                SELECT d.id, d.amount_usdt, d.tx_hash, d.detected_at
                FROM deposits d
                JOIN trades t ON t.id = d.trade_id
                WHERE d.trade_id = $1 AND t.status = 'cancelled'
                ORDER BY d.detected_at
                """,
                trade_id,
            )

    async def covered_but_open_trades(self) -> list[int]:
        """
        Trades whose payments already cover what was expected, yet which are
        still open. On a healthy system this is always empty.

        It is not empty when a payment path records money without claiming
        completion. The condition mirrors claim_completion's own WHERE clause
        exactly, so the sweep never offers it a trade it would refuse, and
        the claim remains the single place that decides.
        """
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT t.id
                FROM trades t
                WHERE t.status = 'awaiting_payment'
                  AND t.inr_expected IS NOT NULL
                  AND t.inr_expected > 0
                  AND COALESCE((SELECT sum(p.amount_inr) FROM payments p
                                WHERE p.trade_id = t.id), 0) >= t.inr_expected
                ORDER BY t.opened_at
                """
            )
            return [r["id"] for r in rows]

    async def split_parts(self, trade_id: int) -> list[asyncpg.Record]:
        """
        The second halves carved out of this trade. Empty for every trade
        that has never been split, which is almost all of them.
        """
        async with self.pool.acquire() as conn:
            return await conn.fetch(
                """
                SELECT id, reference, usdt_received, status
                FROM trades
                WHERE split_from_trade_id = $1
                ORDER BY id
                """,
                trade_id,
            )

    async def split_trade(
        self, *, trade_id: int, actor_party_id: int,
        first_usdt: Optional[Decimal] = None,
        first_inr: Optional[Decimal] = None,
    ) -> tuple[bool, str, Optional[dict]]:
        """
        Carve one order into two, the Bridge choosing where the line falls.

        Bridge, 1 October 2026:

            if usdt is deposited, i want the option my end to split the
            payment ... so 10000 usdt comes in ... i have option to send in
            2 parts ... it only splits in 2 not anymore than this ... it
            just needs to let me decide how much the first order is and the
            ability to send the second part later

        This has been done once already, by hand. On 11 September 2026 a
        3,000 USDT deposit merged into SUPB1 ten minutes after the client had
        been instructed to pay for 1,859, and fix-supb1-split.sql carved
        SUPB2 back out of it in a transaction written line by line with the
        bot stopped. Every figure in that script was typed by a person.

        WHERE THE DEPOSIT GOES

        Nowhere. A deposit row points at one trade, and deposits_tx_unique is
        what stops the same transfer being credited twice when the monitor
        sees it again — neither is worth bending for this. The deposit stays
        whole on the FIRST part, and the second part records in
        split_from_trade_id where its USDT came from. The invariant that
        replaces "every trade's USDT is the sum of its deposits" is

            sum(deposits on parent) = parent.usdt_received
                                    + sum(children.usdt_received)

        WHERE THE LINE IS DRAWN — USDT OR INR

        first_usdt splits on the deposit. first_inr splits on what the client
        will be asked to pay, and is used VERBATIM as the first part's
        inr_expected.

        The second is for picking a round figure, and it exists because of
        16 November 2026. A 66,843.569 USDT deposit halved into orders of
        ₹3,549,394 and ₹3,549,393 — a rupee apart. Both halves collect into
        the same account, so nothing on a slip says which is which, and the
        client paid them the other way round:

            1 dollar over on 1 trade, another 1 dollar under ... it was the
            first split trade i have done
            — Bridge

        Nothing was lost; the pair summed exactly. But one order sat open a
        rupee short while its twin sat a rupee over, and no amount of care at
        the desk prevents that when the two figures are adjacent. Asked for a
        round number he gets ₹3,550,000 and ₹3,548,787, which cannot be
        transposed by accident.

        WHY BOTH PARTS ARE PRICED AT THE PARENT'S OWN RATES

        The snapshot on the trade row, never the current rate. The USDT
        arrived once, under one deal, and a rate change between the deposit
        landing and the Bridge splitting it must not make half of it worth
        more than the other half.

        THE SECOND PART IS THE REMAINDER, NOT A SECOND CALCULATION

        This used to read: "Each part is priced independently from its own
        USDT rather than the second being the first subtracted from the
        total, because a difference of rounded figures is not the rounding of
        the difference."

        True about rounding, and the wrong invariant to protect. Pricing both
        halves independently means three roundings — the parent's, the
        first's and the second's — and the two children need not add back to
        the parent. usdt_received is already the remainder and conserves; INR
        and the client's USDT were not and did not. On 16 November they
        happened to land exactly, which is luck, not design: the second
        part's USDT is itself rounded to 2dp from a deposit carried to 6, so
        up to half a rupee of drift is available on every split.

        So the first part is priced from its own figure and is exactly right,
        and the second part takes what is left of every column. The second
        part's implied rate is then off by a fraction of a cent, which nobody
        can see. A split that does not add up is visible, and he was looking
        at it.

        WHAT IT REFUSES

          a trade already issued       the client is holding an instruction
                                       for the old, larger figure; moving
                                       the goalposts underneath it is the
                                       exact fault that made SUPB1 need
                                       splitting in the first place
          a trade with payments on it  the money is already attributed, and
                                       re-attributing payments means moving
                                       UTRs, which are globally unique
          a part of an earlier split   "it only splits in 2 not anymore
          or a trade already split     than this"
          cancelled or completed       there is nothing live to divide
          an amount of nothing, or     a part of zero is not a part, and a
          the whole thing              part of everything is not a split
        """
        from core.money import (inr_to_usdt, round_inr, round_usdt,
                                usdt_to_inr)

        async with self.pool.acquire() as conn:
            async with conn.transaction():
                t = await conn.fetchrow(
                    "SELECT * FROM trades WHERE id = $1 FOR UPDATE", trade_id
                )
                if t is None:
                    return False, "That trade no longer exists.", None

                ref = t["reference"]

                if t["status"] in ("cancelled", "completed"):
                    return False, (
                        f"{ref} is {t['status']}. There is nothing live to split."
                    ), None

                if t["split_from_trade_id"] is not None:
                    parent = await conn.fetchval(
                        "SELECT reference FROM trades WHERE id = $1",
                        t["split_from_trade_id"],
                    )
                    return False, (
                        f"{ref} is already the second half of {parent}. "
                        "An order splits in two, and no further."
                    ), None

                child = await conn.fetchval(
                    "SELECT reference FROM trades WHERE split_from_trade_id = $1 "
                    "ORDER BY id LIMIT 1",
                    trade_id,
                )
                if child is not None:
                    return False, (
                        f"{ref} has already been split — {child} is its second "
                        "half. An order splits in two, and no further."
                    ), None

                if t["instructed_at"] is not None:
                    return False, (
                        f"{ref} has already been sent to the client, who is "
                        "holding an instruction for the full amount. Splitting "
                        "it now would leave them paying against a figure that no "
                        "longer exists. Cancel it with /cancel and reopen the "
                        "deposit, or collect it as one order."
                    ), None

                paid = await conn.fetchval(
                    "SELECT COALESCE(sum(amount_inr), 0) FROM payments "
                    "WHERE trade_id = $1",
                    trade_id,
                ) or Decimal(0)
                if paid > 0:
                    return False, (
                        f"{ref} already has ₹{paid:,.2f} logged against it. "
                        "Splitting it would leave that money attached to half a "
                        "trade. Use /correct to move the payment first."
                    ), None

                if (first_usdt is None) == (first_inr is None):
                    return False, (
                        "Split by USDT or by INR, not both and not neither."
                    ), None

                total = Decimal(t["usdt_received"])
                supply, sell = t["supply_rate"], t["sell_rate"]

                # The parent's own figures, which the two parts must add back
                # to. Taken from the row rather than recomputed: the row is
                # what every other reader has been using.
                parent_inr = Decimal(t["inr_expected"])
                parent_owed = Decimal(t["usdt_owed_client"])
                parent_margin = Decimal(t["margin_usdt"])

                if first_inr is not None:
                    first_inr = round_inr(Decimal(first_inr))
                    if first_inr <= 0:
                        return False, (
                            "The first part has to be more than zero."
                        ), None
                    if first_inr >= parent_inr:
                        return False, (
                            f"{ref} is ₹{parent_inr:,.0f} in total. The first "
                            "part has to be less than that, or there is no "
                            "second part."
                        ), None
                    first = round_usdt(first_inr / Decimal(supply))
                else:
                    first = round_usdt(Decimal(first_usdt))
                    if first <= 0:
                        return False, (
                            "The first part has to be more than zero."
                        ), None
                    if first >= total:
                        return False, (
                            f"{ref} holds {total:f} USDT in total. The first "
                            "part has to be less than that, or there is no "
                            "second part."
                        ), None
                    first_inr = usdt_to_inr(first, supply)

                first_owed = inr_to_usdt(first_inr, sell)
                first_margin = round_usdt(first - first_owed)

                # Everything left over, so the pair conserves by construction
                # rather than by the three roundings happening to agree.
                second = round_usdt(total - first)
                second_inr = parent_inr - first_inr
                second_owed = parent_owed - first_owed
                second_margin = parent_margin - first_margin

                if second <= 0 or second_inr <= 0 or second_owed <= 0:
                    return False, (
                        "That leaves nothing for the second part. Choose a "
                        "smaller first part."
                    ), None

                new_ref = await self.next_reference(conn, t["supplier_id"])

                new_id = await conn.fetchval(
                    """
                    INSERT INTO trades (
                        reference, supplier_id, client_id, wallet_id, rate_id,
                        supply_rate, sell_rate, supplier_label_at_trade,
                        usdt_received, inr_expected, usdt_owed_client,
                        margin_usdt, nominated_account_id,
                        split_from_trade_id, status, opened_at, announced_at)
                    VALUES ($1,$2,$3,$4,$5,$6,$7,
                            -- The name the deal was struck under, carried
                            -- across rather than looked up again: both halves
                            -- are the same deal and must read back the same
                            -- way even if the vendor is renamed tomorrow.
                            --
                            -- The fallback is for a parent opened before the
                            -- column existed, where NULL means "we never
                            -- recorded it" and the live label is what every
                            -- reader already shows for it. Taken off the
                            -- supplier_id this INSERT is using, so it cannot
                            -- disagree with the vendor being billed.
                            COALESCE($8, (SELECT label FROM parties WHERE id = $2)),
                            $9,$10,$11,$12,$13,$14,'awaiting_payment',$15,now())
                    RETURNING id
                    """,
                    new_ref, t["supplier_id"], t["client_id"], t["wallet_id"],
                    t["rate_id"], supply, sell, t["supplier_label_at_trade"],
                    second, second_inr, second_owed, second_margin,
                    t["nominated_account_id"], trade_id, t["opened_at"],
                )

                await conn.execute(
                    """
                    UPDATE trades
                    SET usdt_received = $2, inr_expected = $3,
                        usdt_owed_client = $4, margin_usdt = $5,
                        -- The threshold is a proportion of a total that has
                        -- just changed, so the one warning this trade gets is
                        -- owed against the new figure, not the old one.
                        nearing_completion_notified = FALSE
                    WHERE id = $1
                    """,
                    trade_id, first, first_inr, first_owed, first_margin,
                )

                detail = {
                    "from_usdt": total,
                    "first": {
                        "reference": ref, "trade_id": trade_id, "usdt": first,
                        "inr_expected": first_inr, "usdt_owed": first_owed,
                    },
                    "second": {
                        "reference": new_ref, "trade_id": new_id, "usdt": second,
                        "inr_expected": second_inr, "usdt_owed": second_owed,
                    },
                    "supply_rate": supply, "sell_rate": sell,
                }

                await self.audit(
                    conn, actor_party_id=actor_party_id, action="trade.split",
                    entity_type="trade", entity_id=trade_id, detail=detail,
                )
                await self.audit(
                    conn, actor_party_id=actor_party_id,
                    action="trade.split_created", entity_type="trade",
                    entity_id=new_id, detail=detail,
                )

                return True, f"{ref} split into {ref} and {new_ref}.", detail

    # The largest gap this will close on its own. Above it, something other
    # than a transposed rupee has happened and the payment itself should be
    # moved with /correct, where the UTR is named and the trail says which
    # payment went where.
    REBALANCE_LIMIT_INR = Decimal("1000")

    async def split_pair_imbalance(
        self, trade_id: int,
    ) -> Optional[dict]:
        """
        Is this order one of a split pair that is out by a few rupees, with
        the other half out by the same the other way?

        Returns the makings of the offer, or None when this is not that
        situation — which is almost always.

            if you can think of something to add for me to do instances like
            this — Bridge, 16 November 2026

        He is describing the hour he had just spent. BRAV81 expected
        ₹3,549,394 and held ₹3,549,393; BRAV82 expected ₹3,549,393 and held
        ₹3,549,394. The pair was exactly right and neither order was, and
        fixing it took me a hand-written transaction.

        WHAT MAKES IT SAFE TO OFFER AT ALL

        The pair total. Both halves are moved to what they actually hold, so
        their sum is unchanged — the money is not being written off, it is
        being put on the side it landed on. If the two do not already sum to
        the pair's expected total then money is genuinely missing or extra,
        this is not a transposition, and the offer is not made.
        """
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                WITH pair AS (
                    SELECT t.id, t.reference, t.inr_expected,
                           COALESCE((SELECT sum(p.amount_inr) FROM payments p
                                     WHERE p.trade_id = t.id), 0) AS paid
                      FROM trades t
                     WHERE t.id = $1
                        OR t.id = (SELECT split_from_trade_id FROM trades
                                    WHERE id = $1)
                        OR t.split_from_trade_id = $1
                )
                SELECT json_agg(json_build_object(
                           'id', id, 'reference', reference,
                           'expected', inr_expected, 'paid', paid)) AS parts,
                       count(*) AS n,
                       sum(inr_expected) AS expected_total,
                       sum(paid) AS paid_total
                  FROM pair
                """,
                trade_id,
            )

        if row is None or row["n"] != 2:
            return None
        if row["expected_total"] != row["paid_total"]:
            return None

        import json
        parts = json.loads(row["parts"])
        for p in parts:
            p["expected"] = Decimal(str(p["expected"]))
            p["paid"] = Decimal(str(p["paid"]))
            p["diff"] = p["paid"] - p["expected"]

        if all(p["diff"] == 0 for p in parts):
            return None
        if any(abs(p["diff"]) > self.REBALANCE_LIMIT_INR for p in parts):
            return None

        return {"parts": parts, "total": Decimal(str(row["paid_total"]))}

    async def rebalance_split_pair(
        self, trade_id: int, *, actor_party_id: int,
    ) -> tuple[bool, str]:
        """
        Put each half of a split pair onto the figure it actually holds.

        Re-read and re-checked inside the transaction rather than trusting
        what the button was drawn from: the screen may have been sitting
        there for an hour, and a payment arriving in between would change
        every figure on it.
        """
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                rows = await conn.fetch(
                    """
                    SELECT t.id, t.reference, t.inr_expected,
                           COALESCE((SELECT sum(p.amount_inr) FROM payments p
                                     WHERE p.trade_id = t.id), 0) AS paid
                      FROM trades t
                     WHERE t.id = $1
                        OR t.id = (SELECT split_from_trade_id FROM trades
                                    WHERE id = $1)
                        OR t.split_from_trade_id = $1
                     ORDER BY t.id
                     FOR UPDATE
                    """,
                    trade_id,
                )

                if len(rows) != 2:
                    return False, (
                        "That order is not one half of a split, so there is "
                        "nothing to rebalance it against."
                    )

                expected_total = sum(r["inr_expected"] for r in rows)
                paid_total = sum(r["paid"] for r in rows)
                if expected_total != paid_total:
                    return False, (
                        f"The two halves hold ₹{paid_total:,.0f} between "
                        f"them against ₹{expected_total:,.0f} expected. "
                        "That is not a rupee on the wrong side — something "
                        "is genuinely short or over, so nothing has been "
                        "changed."
                    )

                diffs = [r["paid"] - r["inr_expected"] for r in rows]
                if all(d == 0 for d in diffs):
                    return False, "Both halves already match. Nothing to do."
                if any(abs(d) > self.REBALANCE_LIMIT_INR for d in diffs):
                    return False, (
                        "The gap is too big to be a rounding crossover. Move "
                        "the payment itself with /correct instead, so the "
                        "trail says which one moved."
                    )

                for r in rows:
                    await conn.execute(
                        "UPDATE trades SET inr_expected = $2 WHERE id = $1",
                        r["id"], r["paid"],
                    )
                    await self.audit(
                        conn, actor_party_id=actor_party_id,
                        action="trade.split_pair_rebalanced",
                        entity_type="trade", entity_id=r["id"],
                        detail={
                            "reference": r["reference"],
                            "was": r["inr_expected"], "now": r["paid"],
                            "pair_total": paid_total,
                            "why": "the two halves of a split were a few "
                                   "rupees apart and the client paid them "
                                   "the other way round; each half moved to "
                                   "what it holds, pair total unchanged",
                        },
                    )

                a, b = rows
                return True, (
                    f"{a['reference']} and {b['reference']} now match what "
                    f"they hold. Together they are still ₹{paid_total:,.0f}, "
                    "the same as before."
                )

    async def live_trades_on_account(
        self, *, client_id: int, account_number: str, ifsc: str,
    ) -> list[asyncpg.Record]:
        """
        Every live order collecting into one PHYSICAL bank account.

        Keyed on the number and IFSC rather than an account row, because the
        case this exists for is one account registered under several vendors
        — each row is a different vendor's claim on the same account.

        `collected` is what that order has already taken, and it is what
        decides the established path: an order that has started collecting
        into this account is the one the client is working through.
        """
        async with self.pool.acquire() as conn:
            return await conn.fetch(
                """
                SELECT DISTINCT ON (t.id)
                       t.id, t.reference, t.opened_at, t.instructed_at,
                       t.supplier_id, t.inr_expected,
                       COALESCE((SELECT sum(p.amount_inr) FROM payments p
                                 WHERE p.trade_id = t.id), 0) AS collected,
                       t.inr_expected
                         - COALESCE((SELECT sum(p.amount_inr) FROM payments p
                                     WHERE p.trade_id = t.id), 0) AS outstanding,
                       b.id AS account_id,
                       COALESCE(t.supplier_label_at_trade, s.label) AS vendor
                FROM trades t
                JOIN parties s       ON s.id = t.supplier_id
                JOIN bank_accounts b ON b.party_id = t.supplier_id
                                    AND b.account_number = $2 AND b.ifsc = $3
                WHERE t.client_id = $1
                  AND t.status IN ('open', 'awaiting_payment')
                  -- Issued against this account, not merely belonging to a
                  -- vendor who owns it. Same rule as the matcher: a deal is
                  -- a supplier AND an account (Bridge, 9 October 2026).
                  AND EXISTS (SELECT 1 FROM payment_slots ps
                              WHERE ps.trade_id = t.id
                                AND ps.bank_account_id = b.id)
                ORDER BY t.id, b.is_active DESC, t.opened_at
                """,
                client_id, account_number, ifsc,
            )

    async def dismiss_held_payment(
        self, *, held_id: int, actor_party_id: int, reason: str,
    ) -> tuple[bool, str]:
        """
        Close a held payment without recording it anywhere.

        Some payments belong on no order of ours. 15 October 2026: ₹243,000
        arrived named "INDURKAR TEXTILES PRIVATE LIMITED", an account nobody
        has registered. There was nothing to place it against and no way to
        say so, so it sat on the waiting list being chased:

            they sent an incorrect trade to our channel, but now, how would
            i remove this
            i think an ignore button ... may be ideal
            — Bridge, 15-16 October 2026

        Until now a hold had exactly one ending: placed on an order. A
        question with no acceptable answer is a question that never stops
        being asked, and a chaser nobody can satisfy is one he learns to
        ignore — which defeats the only job it has.

        Nothing is deleted and no payment is created. The row records that he
        looked at it and said it was not ours, with his reason, so a figure
        that never reached the ledger can still be accounted for later.
        """
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                h = await conn.fetchrow(
                    "SELECT * FROM held_payments WHERE id = $1 FOR UPDATE",
                    held_id,
                )
                if h is None:
                    return False, "That payment is no longer waiting."
                if h["resolved_at"] is not None:
                    return False, (
                        f"{h['utr']} has already been dealt with. Nothing "
                        "changed."
                    )

                await conn.execute(
                    """
                    UPDATE held_payments
                    SET resolved_at = now(), resolved_trade_id = NULL
                    WHERE id = $1
                    """,
                    held_id,
                )
                await self.audit(
                    conn, actor_party_id=actor_party_id,
                    action="payment.dismissed",
                    entity_type="held_payment", entity_id=held_id,
                    detail={"utr": h["utr"], "amount_inr": h["amount_inr"],
                            "typed_beneficiary": h["typed_beneficiary"],
                            "reason": reason,
                            "why": "the Bridge said this payment is not ours "
                                   "to record"},
                )
                return True, (
                    f"{h['utr']} (₹{h['amount_inr']:,.0f}) set aside. It is "
                    "not on any order and you will not be asked about it "
                    "again."
                )

    async def shared_accounts_with_live_orders(
        self, client_id: int,
    ) -> list[asyncpg.Record]:
        """
        Accounts this client could pay that more than one live order is
        collecting into — the ones where "which order?" is a real question.

        Backs the command that lets the Bridge set the answer BEFORE a
        payment arrives, rather than only when one does:

            can you move uncle 30 to the front of the line?
            — Bridge, 16 October 2026
        """
        async with self.pool.acquire() as conn:
            return await conn.fetch(
                """
                SELECT b.account_number, b.ifsc,
                       min(b.account_name) AS account_name,
                       count(DISTINCT t.id) AS live_orders,
                       (SELECT cp.trade_id FROM collection_paths cp
                        WHERE cp.cleared_at IS NULL
                          AND cp.client_id = $1
                          AND cp.account_number = b.account_number
                          AND cp.ifsc = b.ifsc) AS current_trade_id
                FROM trades t
                JOIN payment_slots ps ON ps.trade_id = t.id
                JOIN bank_accounts b ON b.id = ps.bank_account_id
                WHERE t.client_id = $1
                  AND t.status IN ('open', 'awaiting_payment')
                GROUP BY b.account_number, b.ifsc
                HAVING count(DISTINCT t.id) > 1
                ORDER BY min(b.account_name)
                """,
                client_id,
            )

    async def collection_path(
        self, *, client_id: int, account_number: str, ifsc: str,
    ) -> Optional[asyncpg.Record]:
        """
        Which order this shared account is currently collecting for, if the
        Bridge has said.

        Returns None when nobody has decided yet, or when the order he chose
        is no longer live — a path must never outlive its order, or money
        lands on something closed.
        """
        async with self.pool.acquire() as conn:
            return await conn.fetchrow(
                """
                SELECT cp.id, cp.trade_id, cp.set_at,
                       t.reference, t.supplier_id,
                       t.inr_expected,
                       COALESCE((SELECT sum(p.amount_inr) FROM payments p
                                 WHERE p.trade_id = t.id), 0) AS collected
                FROM collection_paths cp
                JOIN trades t ON t.id = cp.trade_id
                WHERE cp.cleared_at IS NULL
                  AND cp.client_id = $1
                  AND cp.account_number = $2
                  AND cp.ifsc = $3
                  AND t.status IN ('open', 'awaiting_payment')
                """,
                client_id, account_number, ifsc,
            )

    async def set_collection_path(
        self, *, client_id: int, account_number: str, ifsc: str,
        trade_id: int, actor_party_id: Optional[int],
    ) -> None:
        """
        Record the Bridge's answer so he is not asked it again.

        Any previous live path for the account is closed first: one account
        collects for one order at a time, and two live rows would be two
        answers to the same question.
        """
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    """
                    UPDATE collection_paths
                    SET cleared_at = now(), cleared_why = 'replaced by a new choice'
                    WHERE cleared_at IS NULL AND client_id = $1
                      AND account_number = $2 AND ifsc = $3
                      AND trade_id <> $4
                    """,
                    client_id, account_number, ifsc, trade_id,
                )
                path_id = await conn.fetchval(
                    """
                    INSERT INTO collection_paths
                        (client_id, account_number, ifsc, trade_id, set_by)
                    VALUES ($1,$2,$3,$4,$5)
                    ON CONFLICT (client_id, account_number, ifsc)
                        WHERE cleared_at IS NULL
                    DO NOTHING
                    RETURNING id
                    """,
                    client_id, account_number, ifsc, trade_id, actor_party_id,
                )
                if path_id is not None:
                    await self.audit(
                        conn, actor_party_id=actor_party_id,
                        action="collection_path.set",
                        entity_type="trade", entity_id=trade_id,
                        detail={"account_number": account_number,
                                "ifsc": ifsc,
                                "why": "the Bridge chose which order this "
                                       "shared account is collecting for"},
                    )

    async def clear_collection_paths_for_trade(
        self, trade_id: int, *, why: str,
    ) -> int:
        """
        An order that is no longer live cannot be collecting for anything.

        Called whenever a trade closes or is cancelled. Without it the next
        order's payments would follow a dead path, which is worse than
        asking.
        """
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                """
                UPDATE collection_paths
                SET cleared_at = now(), cleared_why = $2
                WHERE trade_id = $1 AND cleared_at IS NULL
                RETURNING id
                """,
                trade_id, why,
            )
            return len(rows)

    async def hold_payment(
        self, *, client_id: int, utr: str, amount_inr: Decimal,
        account_number: Optional[str] = None, ifsc: Optional[str] = None,
        typed_beneficiary: Optional[str] = None, why: Optional[str] = None,
        chat_id: Optional[int] = None, message_id: Optional[int] = None,
    ) -> tuple[bool, Optional[int]]:
        """
        Park a payment the bot will not allocate on its own.

        Returns (held, id). `held` is False when this UTR is already waiting
        or already recorded — a client re-pasting an unanswered slip must not
        queue it twice, or answering once would record it twice.

        TWO KINDS OF HELD PAYMENT, ONE TABLE (amended 5 October 2026)

          account known, name ambiguous
                Two vendors collect into it and neither order has started.
                The Bridge is asked which order. This is what the table was
                built for on 1 October and it has not lost a rupee since.

          name known, account not recognised
                The client is asked which account, because they can answer
                that. Until 5 October this case was held in MEMORY and
                nothing else — no row, no reminder, nothing to find after a
                restart. ₹902,460 went that way on 11 September and ₹250,000
                on 4 October.

        Who gets asked still differs. Whether the money is written down does
        not, because that was never the part either case disagreed about.
        """
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                if await conn.fetchval(
                    "SELECT 1 FROM payments WHERE utr = $1", utr
                ):
                    return False, None
                try:
                    held_id = await conn.fetchval(
                        """
                        INSERT INTO held_payments
                            (client_id, utr, amount_inr, account_number, ifsc,
                             typed_beneficiary, chat_id, message_id)
                        VALUES ($1,$2,$3,$4,$5,$6,$7,$8)
                        RETURNING id
                        """,
                        client_id, utr, amount_inr, account_number, ifsc,
                        typed_beneficiary, chat_id, message_id,
                    )
                except asyncpg.UniqueViolationError:
                    return False, None

                await self.audit(
                    conn, actor_party_id=client_id, action="payment.held",
                    entity_type="held_payment", entity_id=held_id,
                    detail={"utr": utr, "amount_inr": amount_inr,
                            "account_number": account_number,
                            "typed_beneficiary": typed_beneficiary,
                            # NO DEFAULT. The caller says why, or the row
                            # says it does not know.
                            #
                            # This defaulted to "two vendors have a live
                            # order on this account and neither has started
                            # collecting", and the shared-account branch
                            # passes no `why` — so EVERY hold of that kind
                            # recorded that sentence whether or not it was
                            # true. It was written on 1 October when it was
                            # the only case; the 9 October gate added
                            # another and nobody updated the string.
                            #
                            # 7 November 2026 it cost a diagnosis. Eleven
                            # holds all read "neither has started
                            # collecting", so the Bridge was told that was
                            # the cause — while he was saying, correctly,
                            # "on ALL occasions it has been a trade is
                            # midway". He was right and the audit log was
                            # not, and it nearly bought the wrong fix.
                            #
                            # A diagnostic that states an assumption as a
                            # finding is worse than no diagnostic: it is
                            # believed, and it is believed precisely when
                            # somebody is trying to work out what happened.
                            "why": why or "not recorded by the caller"},
                )
                return True, held_id

    async def is_known_payout_source(self, address: Optional[str]) -> bool:
        """
        Did this USDT come from the desk?

        Two ways an address counts: it is on the confirmed list, or it is one
        of the desk's own wallets — a vendor's receiving wallet used to
        forward a settlement is the desk's money moving, and listing those
        separately would mean maintaining the same fact twice.

        An unknown sender is not an error. It is somebody else's business
        arriving in somebody else's wallet, and the only wrong answer is to
        tell a counterparty the desk paid them when it did not.
        """
        if not address:
            return False
        async with self.pool.acquire() as conn:
            return bool(await conn.fetchval(
                """
                SELECT 1 WHERE EXISTS (
                    SELECT 1 FROM payout_sources WHERE address = $1
                ) OR EXISTS (
                    SELECT 1 FROM wallets WHERE address = $1
                )
                """,
                address,
            ))

    async def add_payout_source(
        self, *, address: str, actor_party_id: int, note: Optional[str] = None,
    ) -> bool:
        """
        Remember an address as the desk's own. Returns False if already known.
        """
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                added = await conn.fetchval(
                    """
                    INSERT INTO payout_sources (address, added_by, note)
                    VALUES ($1, $2, $3)
                    ON CONFLICT (address) DO NOTHING
                    RETURNING address
                    """,
                    address, actor_party_id, note,
                )
                if added is None:
                    return False
                await self.audit(
                    conn, actor_party_id=actor_party_id,
                    action="payout_source.added", entity_type="payout_source",
                    entity_id=None, detail={"address": address, "note": note},
                )
                return True

    async def deposit_detail(self, deposit_id: int) -> Optional[asyncpg.Record]:
        """A deposit with the wallet it landed on and who owns that wallet."""
        async with self.pool.acquire() as conn:
            return await conn.fetchrow(
                """
                SELECT d.id, d.amount_usdt, d.tx_hash, d.from_address,
                       d.detected_at, w.is_internal, w.owner_party_id
                FROM deposits d JOIN wallets w ON w.id = d.wallet_id
                WHERE d.id = $1
                """,
                deposit_id,
            )

    async def placeable_trades_for_client(
        self, client_id: int
    ) -> list[asyncpg.Record]:
        """
        Every open order of this client's, with an account to book a payment
        against — for a held payment whose beneficiary matched nothing.

        live_trades_on_account answers the other case, where the account IS
        known and the only question is which of two vendors. Here the account
        is what failed, so the question has to be put the other way round: the
        Bridge picks the ORDER, and the account follows from it.

        beneficiary_account_id is NOT NULL on payments, so an account has to
        be produced for every row offered. In order of how well it reflects
        what the client was actually told:

          the account on an issued instruction   what they were asked to pay
          the vendor's nominated account         what the vendor asked for
          the vendor's first active account      better than refusing

        An order whose vendor has no active account at all is left out
        entirely rather than offered as a button that cannot work.
        """
        async with self.pool.acquire() as conn:
            return await conn.fetch(
                """
                SELECT t.id, t.reference, t.opened_at,
                       COALESCE(t.supplier_label_at_trade, s.label) AS vendor,
                       round(t.inr_expected, 2)
                         - COALESCE((SELECT sum(p.amount_inr) FROM payments p
                                     WHERE p.trade_id = t.id), 0) AS outstanding,
                       COALESCE(
                         (SELECT ps.bank_account_id FROM payment_slots ps
                          WHERE ps.trade_id = t.id ORDER BY ps.id LIMIT 1),
                         t.nominated_account_id,
                         (SELECT b.id FROM bank_accounts b
                          WHERE b.party_id = t.supplier_id AND b.is_active
                          ORDER BY b.id LIMIT 1)
                       ) AS account_id
                FROM trades t
                JOIN parties s ON s.id = t.supplier_id
                WHERE t.client_id = $1
                  AND t.status IN ('open', 'awaiting_payment')
                ORDER BY t.opened_at
                """,
                client_id,
            )

    async def release_held_payments(self, utrs: list[str]) -> int:
        """
        Close the holds for payments that have since been recorded.

        The hold is a safety net, not a second ledger. When the client answers
        the question in their own chat the payment lands by the ordinary path,
        and the row that was watching it has to stop watching — otherwise the
        Bridge is chased about money that is already on the books, and a
        chaser nobody believes is worse than no chaser.

        Matched on the UTR because that is the one thing both halves share and
        it is globally unique.
        """
        if not utrs:
            return 0
        async with self.pool.acquire() as conn:
            return len(await conn.fetch(
                """
                UPDATE held_payments h
                SET resolved_at = now(),
                    resolved_trade_id = p.trade_id
                FROM payments p
                WHERE p.utr = h.utr
                  AND h.utr = ANY($1::text[])
                  AND h.resolved_at IS NULL
                RETURNING h.id
                """,
                utrs,
            ))

    async def held_payment(self, held_id: int) -> Optional[asyncpg.Record]:
        async with self.pool.acquire() as conn:
            return await conn.fetchrow(
                "SELECT * FROM held_payments WHERE id = $1", held_id
            )

    async def waiting_held_payments(
        self, *, older_than_minutes: int, repeat_after_minutes: int = 360,
    ) -> list[asyncpg.Record]:
        """
        Held payments nobody has answered, for the chaser.

        CHASED ONCE A CYCLE, NOT ONCE EVER.

        This read `AND chased_at IS NULL`, which is not "once a cycle" — it
        is once, permanently. One notice went out and the payment was never
        mentioned again, however long it sat there.

        23 October 2026: held row 38, ₹243,000, asked 15 October at 17:22.
        Eight days. One notice on the first sweep, silence after that, and
        nobody looked at it again until this table was read by hand.

        That money turned out not to be ours — the orders around it were
        square to the rupee. That was luck. The mechanism would have
        swallowed money that WAS ours exactly as quietly, which is the
        ₹902,460 failure this table was built on 5 October to end: not a
        payment nobody was told about, a payment everybody forgot.

        So it repeats, slowly. Every six hours is loud enough to outlast a
        busy afternoon and quiet enough to stay readable — and it can always
        be stopped, because stopping it is a decision: answer it, place it,
        or tap "Not ours — ignore it", all of which set resolved_at.
        """
        async with self.pool.acquire() as conn:
            return await conn.fetch(
                """
                SELECT * FROM held_payments
                WHERE resolved_at IS NULL
                  AND asked_at < now() - ($1::text || ' minutes')::interval
                  AND (chased_at IS NULL
                       OR chased_at < now()
                                      - ($2::text || ' minutes')::interval)
                -- Oldest first: the one that has been ignored longest is the
                -- one most likely to have been forgotten entirely.
                ORDER BY asked_at
                """,
                str(older_than_minutes), str(repeat_after_minutes),
            )

    async def mark_held_chased(self, held_id: int) -> None:
        async with self.pool.acquire() as conn:
            await conn.execute(
                "UPDATE held_payments SET chased_at = now() WHERE id = $1",
                held_id,
            )

    async def resolve_held_payment(
        self, *, held_id: int, trade_id: int, account_id: int,
        actor_party_id: int,
    ) -> tuple[bool, str]:
        """
        Record a held payment against the order the Bridge chose.

        The write and the release happen together: a payment cannot be
        recorded without the hold being closed, nor the hold closed without
        the payment landing.
        """
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                h = await conn.fetchrow(
                    "SELECT * FROM held_payments WHERE id = $1 FOR UPDATE",
                    held_id,
                )
                if h is None:
                    return False, "That payment is no longer waiting."
                if h["resolved_at"] is not None:
                    return False, (
                        f"{h['utr']} has already been placed. Nothing changed."
                    )

                seq = await conn.fetchval(
                    "SELECT COALESCE(MAX(sequence_no), 0) + 1 FROM payments "
                    "WHERE trade_id = $1",
                    trade_id,
                )
                try:
                    payment_id = await conn.fetchval(
                        """
                        INSERT INTO payments (trade_id, utr, amount_inr,
                                              beneficiary_account_id,
                                              added_by, sequence_no)
                        VALUES ($1,$2,$3,$4,$5,$6)
                        RETURNING id
                        """,
                        trade_id, h["utr"], h["amount_inr"], account_id,
                        h["client_id"], seq,
                    )
                except asyncpg.UniqueViolationError:
                    await conn.execute(
                        "UPDATE held_payments SET resolved_at = now() "
                        "WHERE id = $1",
                        held_id,
                    )
                    return False, (
                        f"{h['utr']} was already recorded elsewhere. The hold "
                        "has been cleared and nothing was added twice."
                    )

                await conn.execute(
                    """
                    UPDATE held_payments
                    SET resolved_at = now(), resolved_trade_id = $2
                    WHERE id = $1
                    """,
                    held_id, trade_id,
                )
                ref = await conn.fetchval(
                    "SELECT reference FROM trades WHERE id = $1", trade_id
                )
                await self.audit(
                    conn, actor_party_id=actor_party_id, action="payment.add",
                    entity_type="payment", entity_id=payment_id,
                    detail={"trade_id": trade_id, "utr": h["utr"],
                            "amount_inr": h["amount_inr"],
                            "placed_by": "Bridge chose the order; the account "
                                         "is shared and the slip could not say"},
                )
                return True, f"{h['utr']} recorded against {ref}."

    async def other_open_trades_for_pairing(
        self, *, supplier_id: int, client_id: int, exclude_trade_id: int,
    ) -> list[asyncpg.Record]:
        """
        Other live trades on the same pairing, for the overpaid notice.

        WHY (Bridge audit, 1 October 2026)

        SUPA38 closed ₹180,439 over and BRAV9 ₹329,561 over, and both were
        reported as overpayments needing "resolving with the client". Neither
        was. The money belonged to the next order — which was already open,
        instructed, and collecting into the same account.

        The Bridge found it two days later by reconciling by hand:

            The allocation logic must prevent a payment for a newly opened
            trade being consumed by the previous open trade merely because
            the beneficiary account is the same.

        The allocation itself is defensible — a trade still short should take
        the next payment — and changing it would break the ordinary case
        where a client finishes one order before starting the next. What was
        missing is that the overpaid notice ended the conversation. It said
        "chase the client" when the far likelier answer was sitting one trade
        away.

        So the notice now names the other open trades. Nothing moves on its
        own; the Bridge is simply told where to look.
        """
        async with self.pool.acquire() as conn:
            return await conn.fetch(
                """
                SELECT t.id, t.reference, t.inr_expected,
                       t.inr_expected
                         - COALESCE((SELECT sum(p.amount_inr) FROM payments p
                                     WHERE p.trade_id = t.id), 0) AS outstanding,
                       t.instructed_at
                FROM trades t
                WHERE t.supplier_id = $1 AND t.client_id = $2
                  AND t.id <> $3
                  AND t.status IN ('open', 'awaiting_payment')
                ORDER BY t.opened_at
                """,
                supplier_id, client_id, exclude_trade_id,
            )

    async def pairing_for_deposit(self, deposit_id: int) -> Optional[asyncpg.Record]:
        """
        Which pairing a deposit landed on.

        Backs the "reopen under a different vendor" choice: the client is
        fixed by the address the money arrived at, the supplier is the one
        being questioned.
        """
        async with self.pool.acquire() as conn:
            return await conn.fetchrow(
                """
                SELECT w.supplier_id, w.client_id, w.address,
                       s.label AS supplier_label
                FROM deposits d
                JOIN wallets w ON w.id = d.wallet_id
                JOIN parties s ON s.id = w.supplier_id
                -- No retired filter: this answers 'where did this deposit
                -- land', which is history and does not change when the
                -- wallet is taken out of service.
                WHERE d.id = $1 AND w.is_internal
                """,
                deposit_id,
            )

    async def reopen_deposit_as_trade(
        self, *, deposit_id: int, actor_party_id: int,
        supplier_id: Optional[int] = None,
    ) -> tuple[bool, str, Optional[dict]]:
        """
        Give a deposit its own trade at the rate in force, and correct the
        one it came from.

        Client request, 18 September 2026:

            Cancellation control: There needs to be a way to cancel or correct
            a transaction cleanly if something changes mid-process, while
            keeping the related records linked correctly.

        Cancelling was always clean. What happened afterwards was not. On
        16 September SUPB3 and SUPD1 were cancelled over a rate change, and
        their suppliers' 2,354 and 7,000 USDT stayed attached to dead trades:
        9,354 USDT that had arrived, been paid onward to the client, and was
        billed to nobody. ₹992,924 went missing from the ledger and nothing
        said a word. The repair took two hand-written SQL scripts two days
        later, which is the definition of not keeping the records linked.

        TWO HALVES, ONE TRANSACTION

        Moving the deposit is only half of it. The trade it came from keeps
        claiming USDT it no longer holds — SUPA5 read 66,038 for days after
        its 37,736 went to SUPA6, so ₹4,000,016 was counted on both and every
        export overstated the period by that much. So the source trade is
        restated to whatever deposits it still has, at its own rates, in the
        same transaction. Half a repair is how the last one got missed.

        WHEN THE MONEY LANDED ON THE WRONG SUPPLIER'S ADDRESS

        Normally the deposit's own wallet names both sides: an internal
        wallet exists per supplier-client pairing, so where the USDT arrived
        is who sent it. `supplier_id` overrides that, and exists because on
        TRON the arriving transaction carries a destination and nothing
        else.

        22 September 2026: 4,708 USDT arrived for Tata Mahalaxmi on
        Malegao - Sam's address. The two suppliers send from a shared wallet,
        so the bot had no way to tell them apart and opened SUPB7 against
        Malegao — wrong supplier, wrong accounts, wrong prefix. The Bridge:
        "cancel it and reopen under Tata."

        WHAT THE OVERRIDE DOES AND DOES NOT MOVE

        The new trade is opened on the NAMED supplier's pairing: their
        wallet, their rate, their reference prefix, their bank accounts. The
        deposit keeps its own wallet_id, because that is a statement about
        where the money physically arrived and it is true. So
        deposit.wallet_id and trade.wallet_id differ on a re-attributed
        trade, deliberately.

        Both readers of trade.wallet_id stay correct under that split. The
        merge window (notifier) asks which open trade a NEW deposit on this
        address should join, and a re-attributed trade is no longer on this
        address — right, because the next deposit there is a fresh trade for
        whoever that address belongs to. The double-send guard resolves the
        payout address through the trade's pairing, which is the client
        address for the supplier actually being billed — also right.

        Rewriting deposit.wallet_id instead would make the record claim the
        USDT arrived somewhere it did not, and the on-chain history would
        disagree with the ledger for ever. This system has already paid for
        one set of figures that looked tidy and were false.

        WHAT IT REFUSES

          a deposit on a live trade     it already has one, and moving it
                                        would strip a trade the client may
                                        be holding an instruction for
          a counterparty wallet         only internal wallets open trades
          a pairing with no rate        nothing to price it at
          a supplier not paired with    there is no pairing to open the
          this client                   trade on, so no wallet and no rate

        The new trade is stamped announced_at because the Bridge is doing
        this himself and already knows. Leaving it null would have the
        monitor post a notice saying the supplier had not entered details,
        which is not what happened.
        """
        from core.money import inr_to_usdt, round_usdt, usdt_to_inr

        async with self.pool.acquire() as conn:
            async with conn.transaction():
                d = await conn.fetchrow(
                    "SELECT * FROM deposits WHERE id = $1 FOR UPDATE", deposit_id
                )
                if d is None:
                    return False, "That deposit no longer exists.", None

                source_id = d["trade_id"]
                if source_id is not None:
                    status = await conn.fetchval(
                        "SELECT status FROM trades WHERE id = $1", source_id
                    )
                    if status != "cancelled":
                        return False, (
                            f"That deposit is on a trade that is {status}. "
                            "It already has one."
                        ), None

                    # Part of this deposit is already funding a second trade.
                    # Reopening it would open a trade for the WHOLE amount
                    # while that second one is still live and still owed, and
                    # the same USDT would be billed twice. The deposit is only
                    # stranded to the extent the cancelled trade claimed it.
                    sibling = await conn.fetchrow(
                        """
                        SELECT reference, status FROM trades
                        WHERE split_from_trade_id = $1
                        ORDER BY id LIMIT 1
                        """,
                        source_id,
                    )
                    if sibling is not None and sibling["status"] != "cancelled":
                        return False, (
                            f"That deposit was split, and {sibling['reference']} "
                            f"is still {sibling['status']} on part of it. "
                            f"Reopening the whole deposit would bill the same "
                            f"USDT twice. Cancel {sibling['reference']} first if "
                            f"the whole send is to be reopened."
                        ), None

                w = await conn.fetchrow(
                    "SELECT * FROM wallets WHERE id = $1", d["wallet_id"]
                )
                if w is None or not w["is_internal"]:
                    return False, (
                        "That deposit landed on a counterparty wallet, not an "
                        "internal one. Only internal wallets open trades."
                    ), None

                # Where it landed stays on the deposit. Who gets billed can
                # be overridden, because a shared sending wallet makes the
                # destination a poor witness to the sender's identity.
                landed_on = w
                reattributed = (
                    supplier_id is not None
                    and supplier_id != landed_on["supplier_id"]
                )
                if reattributed:
                    w = await conn.fetchrow(
                        """
                        SELECT * FROM wallets
                        WHERE is_internal AND retired_at IS NULL
                          AND supplier_id = $1 AND client_id = $2
                        """,
                        supplier_id, landed_on["client_id"],
                    )
                    if w is None:
                        return False, (
                            "That supplier has no wallet with this client, so "
                            "there is no pairing to open the trade on. Add one "
                            "with /addvendor first."
                        ), None

                r = await conn.fetchrow(
                    """
                    SELECT id, supply_rate, sell_rate FROM rates
                    WHERE supplier_id = $1 AND client_id = $2
                    ORDER BY created_at DESC LIMIT 1
                    """,
                    w["supplier_id"], w["client_id"],
                )
                if r is None:
                    return False, (
                        "There is no rate for that pairing. Set one with "
                        "/setrate first."
                    ), None

                ref = await self.next_reference(conn, w["supplier_id"])

                usdt = d["amount_usdt"]
                new_inr = usdt_to_inr(usdt, r["supply_rate"])
                new_owed = inr_to_usdt(new_inr, r["sell_rate"])
                new_margin = round_usdt(Decimal(usdt) - new_owed)

                new_id = await conn.fetchval(
                    """
                    INSERT INTO trades (
                        reference, supplier_id, client_id, wallet_id, rate_id,
                        supply_rate, sell_rate, usdt_received, inr_expected,
                        usdt_owed_client, margin_usdt, status, opened_at,
                        announced_at, supplier_label_at_trade)
                    VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,
                            'awaiting_payment',$12, now(),
                            -- The vendor being billed, which on a
                            -- re-attribution is not the one the USDT
                            -- arrived from.
                            (SELECT label FROM parties WHERE id = $2))
                    RETURNING id
                    """,
                    ref, w["supplier_id"], w["client_id"], w["id"], r["id"],
                    r["supply_rate"], r["sell_rate"], usdt, new_inr,
                    new_owed, new_margin, d["detected_at"],
                )
                await conn.execute(
                    "UPDATE deposits SET trade_id = $2 WHERE id = $1",
                    deposit_id, new_id,
                )

                # The other half. Whatever the source trade still holds is
                # what it should say it holds.
                restated = None
                if source_id is not None:
                    src = await conn.fetchrow(
                        "SELECT * FROM trades WHERE id = $1 FOR UPDATE", source_id
                    )
                    remaining = await conn.fetchval(
                        "SELECT COALESCE(sum(amount_usdt), 0) FROM deposits "
                        "WHERE trade_id = $1",
                        source_id,
                    ) or Decimal(0)
                    if remaining != src["usdt_received"]:
                        if remaining > 0:
                            src_inr = usdt_to_inr(remaining, src["supply_rate"])
                            src_owed = inr_to_usdt(src_inr, src["sell_rate"])
                            src_margin = round_usdt(Decimal(remaining) - src_owed)
                        else:
                            src_inr = src_owed = src_margin = Decimal(0)
                        await conn.execute(
                            """
                            UPDATE trades
                            SET usdt_received = $2, inr_expected = $3,
                                usdt_owed_client = $4, margin_usdt = $5
                            WHERE id = $1
                            """,
                            source_id, remaining, src_inr, src_owed, src_margin,
                        )
                        restated = {
                            "reference": src["reference"],
                            "from_usdt": src["usdt_received"],
                            "to_usdt":   remaining,
                            "from_inr":  src["inr_expected"],
                            "to_inr":    src_inr,
                        }
                        await self.audit(
                            conn, actor_party_id=actor_party_id,
                            action="trade.restated", entity_type="trade",
                            entity_id=source_id, detail=restated,
                        )

                await self.audit(
                    conn, actor_party_id=actor_party_id,
                    action="trade.reopened_from_deposit",
                    entity_type="trade", entity_id=new_id,
                    detail={
                        "reference": ref, "usdt": usdt,
                        "rates": f"{r['supply_rate']} / {r['sell_rate']}",
                        "inr_expected": new_inr, "usdt_owed": new_owed,
                        "from_cancelled_trade": source_id,
                        "tx_hash": d["tx_hash"],
                        # Always recorded, not only when overridden, so the
                        # log answers "where did this actually arrive?"
                        # without a join to a table that may have moved on.
                        "landed_on_wallet": landed_on["id"],
                        "landed_on_address": landed_on["address"],
                        "reattributed": reattributed,
                    },
                )
                if reattributed:
                    await self.audit(
                        conn, actor_party_id=actor_party_id,
                        action="deposit.reattributed", entity_type="deposit",
                        entity_id=deposit_id,
                        detail={
                            "tx_hash": d["tx_hash"],
                            "usdt": usdt,
                            "from_supplier_id": landed_on["supplier_id"],
                            "to_supplier_id": w["supplier_id"],
                            "landed_on_address": landed_on["address"],
                            "billed_as": ref,
                        },
                    )
                return True, f"{ref} opened.", {
                    "reference": ref, "trade_id": new_id, "usdt": usdt,
                    "supply_rate": r["supply_rate"], "sell_rate": r["sell_rate"],
                    "inr_expected": new_inr, "usdt_owed": new_owed,
                    "restated": restated,
                    "reattributed": reattributed,
                }

    async def mark_settled_by_hand(
        self, *, deposit_id: int, actor_party_id: int,
    ) -> tuple[bool, str]:
        """
        Record that a stranded deposit was settled outside the bot.

        WHY THIS HAD TO EXIST (19 September 2026)

        /progress gained a line for USDT that arrived on a trade which was
        then cancelled without the client ever being invoiced. It found
        84,799 USDT against IndoLondon — and most of that is not lost, it is
        trades the Bridge settled by hand, which he does often. SUPA5 was
        settled that way before any of this week's work.

        A warning that fires on normal business is worse than no warning. He
        would have read the first one, checked it, found nothing wrong, and
        stopped reading it — and the next real one would have gone by with
        the rest.

        The "Leave it — settling by hand" button already existed on the
        cancel flow. It just said "left as it is" and recorded nothing, so
        the bot had no way to tell the two cases apart. Now it says so, and
        /progress stops counting that trade.

        Nothing is deleted and no figure moves. This only records a judgement
        the Bridge has made, in the one place that survives.
        """
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    """
                    SELECT d.id, d.amount_usdt, d.trade_id, t.reference, t.status
                    FROM deposits d
                    LEFT JOIN trades t ON t.id = d.trade_id
                    WHERE d.id = $1
                    """,
                    deposit_id,
                )
                if row is None:
                    return False, "That deposit no longer exists."
                if row["trade_id"] is None:
                    return False, "That deposit has no trade to mark."
                if row["status"] != "cancelled":
                    return False, (
                        f"{row['reference']} is {row['status']}, not "
                        "cancelled. Only an abandoned trade can be marked "
                        "settled by hand."
                    )

                await self.audit(
                    conn, actor_party_id=actor_party_id,
                    action="trade.settled_by_hand", entity_type="trade",
                    entity_id=row["trade_id"],
                    detail={
                        "reference": row["reference"],
                        "usdt": row["amount_usdt"],
                        "deposit_id": deposit_id,
                    },
                )
                return True, (
                    f"{row['reference']} marked as settled by hand. It will "
                    "stop showing as uninvoiced in /progress."
                )

    async def reopen_trade(
        self, *, trade_id: int, actor_party_id: int, reason: str,
    ) -> tuple[bool, str]:
        """
        E5: a completed trade may be corrected, with the correction recorded.

        Guarded against the one-open-trade-per-wallet rule. Reopening a trade on
        a wallet that already has a live trade would violate that index, and the
        error would surface as an unexplained failure rather than a clear reason.
        """
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                trade = await conn.fetchrow(
                    "SELECT status, reference, wallet_id FROM trades WHERE id = $1 FOR UPDATE",
                    trade_id,
                )
                if trade is None:
                    return False, "That trade no longer exists."
                if trade["status"] != "completed":
                    return False, f"{trade['reference']} is not completed, so there is nothing to reopen."

                clash = await conn.fetchval(
                    """
                    SELECT reference FROM trades
                    WHERE wallet_id = $1 AND id <> $2
                      AND status IN ('open', 'awaiting_payment')
                    """,
                    trade["wallet_id"], trade_id,
                )
                if clash:
                    return False, (
                        f"Cannot reopen {trade['reference']}: {clash} is already open "
                        "on the same wallet. Close or cancel that one first."
                    )

                await conn.execute(
                    """
                    UPDATE trades SET status = 'awaiting_payment', completed_at = NULL
                    WHERE id = $1
                    """,
                    trade_id,
                )
                await self.audit(
                    conn, actor_party_id=actor_party_id, action="trade.reopen",
                    entity_type="trade", entity_id=trade_id,
                    detail={"reason": reason},
                )
                return True, f"{trade['reference']} reopened for correction."

    async def void_payment(
        self, *, payment_id: int, actor_party_id: int, reason: str,
        returned: bool = False,
    ) -> tuple[bool, str]:
        """
        Remove a mis-entered payment, or one the bank sent back.

        The row is deleted so the UTR can be re-entered correctly, but the full
        detail is written to the audit log first. The record survives even
        though the row does not.

        `returned` separates two different events that were one button until
        5 October 2026. A mis-entered payment is a bookkeeping error: the
        money is where it always was. A RETURNED payment is a fact about the
        world — the money went back, and the order is not paid:

            Also - One returned ( bounced back) ... so how do we deal with
            something like this.
            — Bridge, 4 October 2026

        They differ in the record, not the mechanics, and the audit log is
        where that difference has to survive: an export showing a trade short
        by ₹255,000 means nothing without knowing whether someone typed it
        wrong or the bank rejected it.

        AND THE TRADE IS REOPENED IF IT IS NO LONGER COVERED

        This used to delete the payment and leave the trade exactly as it was,
        so a completed order could sit claiming it was paid while being
        ₹255,000 short — which is what BRAV14 did on 4 October until it was
        reopened by hand. Nothing on screen contradicted it. See
        _reopen_if_short.
        """
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    """
                    SELECT p.trade_id, p.utr, p.amount_inr, t.reference
                    FROM payments p JOIN trades t ON t.id = p.trade_id
                    WHERE p.id = $1
                    """,
                    payment_id,
                )
                if row is None:
                    return False, "That payment no longer exists."

                await self.audit(
                    conn, actor_party_id=actor_party_id,
                    action="payment.returned" if returned else "payment.void",
                    entity_type="payment", entity_id=payment_id,
                    detail={
                        "trade_reference": row["reference"],
                        "utr": row["utr"],
                        "amount_inr": row["amount_inr"],
                        "reason": reason,
                        "returned_by_bank": returned,
                    },
                )
                await conn.execute("DELETE FROM payments WHERE id = $1", payment_id)

                reopened = await self._reopen_if_short(conn, row["trade_id"])

                verb = "Returned" if returned else "Removed"
                msg = (f"{verb} {row['utr']} (₹{row['amount_inr']:,.0f}) from "
                       f"{row['reference']}.")
                if reopened:
                    msg += (f"\n\n{reopened} is no longer covered, so it is open "
                            "again and will close itself when the balance lands.")
                return True, msg

    async def claim_near_completion(
        self, trade_id: int, threshold_inr: Decimal
    ) -> Optional[asyncpg.Record]:
        """
        Claim the right to send the near-completion notice for this trade.

        Returns the trade if this call is the one that should notify, or None if
        the threshold is not reached or another call already claimed it.

        The check and the flag are set in a single statement. Two payments
        landing at the same moment would otherwise both see an unnotified trade
        and the supplier would be told twice — the sort of thing that never
        shows up in testing and always shows up in production.
        """
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    """
                    UPDATE trades t
                    SET nearing_completion_notified = TRUE
                    WHERE t.id = $1
                      AND NOT t.nearing_completion_notified
                      AND t.status IN ('open', 'awaiting_payment')
                      AND t.inr_expected > 0
                      AND t.inr_expected - COALESCE(
                            (SELECT SUM(amount_inr) FROM payments WHERE trade_id = t.id), 0
                          ) <= $2
                    RETURNING t.id, t.reference, t.supplier_id, t.inr_expected
                    """,
                    trade_id, threshold_inr,
                )
                if row is not None:
                    await self.audit(
                        conn, actor_party_id=None, action="trade.near_completion",
                        entity_type="trade", entity_id=trade_id,
                        detail={"threshold_inr": threshold_inr},
                    )
                return row

    async def trade_payment_rows(self, trade_id: int) -> list[asyncpg.Record]:
        """Payments with ids, for the correction picker."""
        async with self.pool.acquire() as conn:
            return await conn.fetch(
                """
                SELECT p.id, p.utr, p.amount_inr, b.account_name
                FROM payments p
                -- LEFT, so a payment with no beneficiary recorded is still
                -- correctable. An inner join hid exactly the payments most
                -- likely to need correcting: the ones the bot could not
                -- attribute to an account in the first place.
                LEFT JOIN bank_accounts b ON b.id = p.beneficiary_account_id
                WHERE p.trade_id = $1
                ORDER BY p.sequence_no
                """,
                trade_id,
            )

    # ------------------------------------------------------------- export

    async def export_rows(self, days: int = 90) -> list[asyncpg.Record]:
        """
        G3: flat export of trades and their payments, one row per payment.

        Trades with no payments still appear, via the LEFT JOIN, so an export is
        a complete picture rather than only the trades that got paid.
        """
        async with self.pool.acquire() as conn:
            return await conn.fetch(
                """
                SELECT t.reference, t.status, t.opened_at, t.completed_at,
                       s.label AS supplier, c.label AS client,
                       t.supply_rate, t.sell_rate,
                       t.usdt_received, t.inr_expected, t.usdt_owed_client, t.margin_usdt,
                       p.utr, p.amount_inr, b.account_name AS beneficiary
                FROM trades t
                JOIN parties s ON s.id = t.supplier_id
                JOIN parties c ON c.id = t.client_id
                LEFT JOIN payments p ON p.trade_id = t.id
                LEFT JOIN bank_accounts b ON b.id = p.beneficiary_account_id
                WHERE t.opened_at > now() - ($1::text || ' days')::interval
                ORDER BY t.opened_at, p.sequence_no
                """,
                str(days),
            )

    async def vendor_statement_rows(
        self, supplier_id: int, days: int = 90,
    ) -> list[asyncpg.Record]:
        """
        One vendor's own deals and payments, safe to hand to that vendor.

            i need from you something also, the statement ability i have on
            my end, i need an adjusted one for the vendor

            no rates shown only the attached, for exporting the last 90 days

            set up a test area first, so we can be sure no errors, as RATES
            AND AMOUNTS MUST NOT BE SHOWN
            — Bridge, 13 November 2026

        A SEPARATE QUERY, NOT export_rows WITH COLUMNS DROPPED.

        Filtering the wide export down at the caller would work until someone
        adds a column to export_rows — which is a normal, correct thing to do
        to the Bridge's own export — and it would appear here silently. The
        forbidden fields are not selected at all, so the only way to leak one
        is to come here and type it, and the test below reads this SELECT.

        WHAT IS LEFT OUT, AND WHY EACH ONE

          supply_rate, sell_rate        the margin, in two pieces. The whole
          usdt_received, inr_expected   point of the request.
          usdt_owed_client, margin_usdt

          client                        A vendor must never learn who the
                                        Bridge's counterparty is. His own
                                        example file still carried this
                                        column, because it was his own
                                        export filtered to one vendor rather
                                        than something built to be handed
                                        over. 11 September 2026 is what that
                                        costs: a list went out reading
                                        "Supplier A — …" and told a
                                        counterparty the shape of the book.

          supplier                      Themselves. Harmless, and noise.

        WHAT IS KEPT

          reference                     Their own deal number. New to them —
                                        /progress and /history deliberately
                                        number the orders instead — but he
                                        asked for it and it is the only
                                        thing that lets him and a vendor
                                        name the same deal on a phone call.

          status, opened, completed     Which deals, and when.

          utr, amount_inr, beneficiary  The collection. Every line is already
                                        on that vendor's own bank statement.

        Deals with no payments still appear, through the LEFT JOIN, so the
        statement is a complete picture and not only the deals that got paid.
        """
        async with self.pool.acquire() as conn:
            return await conn.fetch(
                """
                SELECT t.reference, t.status, t.opened_at, t.completed_at,
                       -- WHEN THE PAYMENT LANDED, not when the deal did.
                       --
                       --     they just need a full UTR and Value run for
                       --     the account they are in. with dates
                       --     — Bridge, 13 November 2026
                       --
                       -- A UTR run is reconciled against a bank statement
                       -- one line at a time, and the date on that line is
                       -- the payment's. Opened and completed belong to the
                       -- deal and can be days either side of it, so a
                       -- statement carrying only those is one the vendor
                       -- cannot tie to their own book — which is the
                       -- entire job of handing it over.
                       p.created_at AS paid_at,
                       p.utr, p.amount_inr, b.account_name AS beneficiary
                FROM trades t
                LEFT JOIN payments p ON p.trade_id = t.id
                LEFT JOIN bank_accounts b ON b.id = p.beneficiary_account_id
                WHERE t.supplier_id = $1
                  AND t.opened_at > now() - ($2::text || ' days')::interval
                ORDER BY t.opened_at, p.sequence_no
                """,
                supplier_id, str(days),
            )

    # --------------------------------------------------------------- deposits

    async def confirm_deposit(
        self, *, tx_hash: str, wallet_id: int, block_number: int | None = None,
    ) -> bool:
        """
        Promote a detected deposit to confirmed.

        B4: the client chose "notify immediately on detection, then confirm
        separately". This is the second half. Until a deposit is confirmed the
        Bridge is acting on a transaction that, in principle, could still
        disappear.

        Returns True only on the transition, so the caller can act once.
        """
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                UPDATE deposits
                SET status = 'confirmed',
                    confirmed_at = now(),
                    block_number = COALESCE($3, block_number)
                WHERE tx_hash = $1 AND wallet_id = $2 AND status = 'detected'
                RETURNING id
                """,
                tx_hash, wallet_id, block_number,
            )
            return row is not None

    async def unconfirmed_deposits(self, older_than_minutes: int) -> list[asyncpg.Record]:
        """
        Deposits still unconfirmed after a while.

        A transaction that has been sitting unconfirmed for many minutes is
        unusual on TRON, and the Bridge may already have acted on the
        notification. Better to say so than to leave it silent.
        """
        async with self.pool.acquire() as conn:
            return await conn.fetch(
                """
                SELECT d.id, d.tx_hash, d.amount_usdt, d.detected_at,
                       t.reference, w.address
                FROM deposits d
                JOIN wallets w ON w.id = d.wallet_id
                LEFT JOIN trades t ON t.id = d.trade_id
                WHERE d.status = 'detected'
                  AND d.detected_at < now() - ($1::text || ' minutes')::interval
                ORDER BY d.detected_at
                """,
                str(older_than_minutes),
            )

    async def flag_unconfirmed(self, deposit_id: int) -> bool:
        """
        Mark an unconfirmed deposit as reported, so the Bridge is warned once
        rather than on every polling cycle.
        """
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                UPDATE deposits SET status = 'orphaned'
                WHERE id = $1 AND status = 'detected'
                RETURNING id
                """,
                deposit_id,
            )
            return row is not None

    async def record_deposit(
        self, *, tx_hash: str, wallet_id: int, amount_usdt: Decimal,
        from_address: str | None, block_number: int | None,
        confirmed: bool = False,
    ) -> Optional[int]:
        """
        Insert a detected deposit.

        Returns the new id, or None if this transaction was already recorded.
        The monitor is at-least-once by design, so this path is hit routinely
        after any restart - it is a normal outcome, not an error.
        """
        async with self.pool.acquire() as conn:
            return await conn.fetchval(
                """
                INSERT INTO deposits (tx_hash, wallet_id, amount_usdt,
                                      from_address, block_number, status,
                                      confirmed_at)
                VALUES ($1, $2, $3, $4, $5,
                        CASE WHEN $6 THEN 'confirmed'::deposit_status
                             ELSE 'detected'::deposit_status END,
                        CASE WHEN $6 THEN now() ELSE NULL END)
                ON CONFLICT (tx_hash, wallet_id) DO NOTHING
                RETURNING id
                """,
                tx_hash, wallet_id, amount_usdt, from_address, block_number,
                confirmed,
            )
