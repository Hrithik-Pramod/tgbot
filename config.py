"""
Configuration, loaded from the environment.

Three bot tokens, one per role (decision D3). One codebase and one database
serve all three: separate tokens exist so that Telegram shows each party only
its own command menu, and so a leaked supplier token cannot reach the Bridge.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from decimal import Decimal


def _req(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"required environment variable {name} is not set")
    return value


def _opt(name: str, default: str) -> str:
    return os.environ.get(name, "").strip() or default


@dataclass(frozen=True)
class Config:
    # --- Telegram -----------------------------------------------------------
    bridge_bot_token: str
    supplier_bot_token: str
    client_bot_token: str

    # The Bridge's own Telegram user id. Retained as a reference, and used only
    # when strict_bridge_user is on.
    bridge_user_id: int

    # Authorisation is by chat membership, not by individual user
    # (client decision, 7 Sep 2026). Turning this on restores per-user checking
    # for the Bridge bot alone, without a code change.
    strict_bridge_user: bool

    # The channel that receives deposit notifications and trade summaries.
    bridge_channel_id: int

    # --- Database -----------------------------------------------------------
    database_url: str

    # --- TRON ---------------------------------------------------------------
    # B7: the client uses the free TronScan API and has run it successfully
    # before. TronGrid is configured as an automatic fallback so a rate-limit
    # or outage does not blind the monitor.
    tronscan_api_base: str
    trongrid_api_base: str
    trongrid_api_key: str
    usdt_contract: str
    poll_interval_seconds: int

    # TESTING ONLY. "TRX" switches the monitor to native TRX so end-to-end tests
    # can be run for a fraction of a TRX instead of the 13-27 TRX of energy a
    # USDT transfer burns (client request, 9 September 2026). Production is
    # USDT and this must be USDT before go-live.
    monitor_asset: str

    # --- Behaviour ----------------------------------------------------------
    # C5: warn when the rate in force for a pairing is older than this.
    rate_staleness_hours: int

    # How long an uninstructed trade stays open to further deposits.
    #
    # Accumulating is right for a supplier splitting one send into two
    # transfers minutes apart (client question, 10 September 2026). It is
    # wrong days later: on 15 September a trade opened on the 12th and never
    # issued absorbed a fresh 37,736 USDT, so the Bridge was shown a total of
    # 66,038 for a deposit he had just received and had already settled the
    # earlier half of. "ITS STILL STORED PREVIOUS TRADE."
    #
    # Past this window a deposit starts its own trade instead.
    merge_window_minutes: int

    # Tell the supplier to prepare the next batch once the outstanding INR on a
    # trade falls to this (client request, 8 Sep 2026).
    near_completion_inr: Decimal

    # Ignore deposits below this. TRON wallets attract dust — tiny unsolicited
    # transfers, often address-poisoning attempts. Without a floor, one of them
    # opens a trade, consumes a reference number, and puts a notification in
    # front of the Bridge for a fraction of a rupee. Observed on a live wallet
    # while testing on 9 September 2026: transfers of 0.00001 and 0.000101.
    min_deposit_amount: Decimal

    # OPTIONAL, and that is the point. Last in the list because a dataclass
    # field with a default may not precede one without.
    #
    # The introducer bot is a fourth Telegram identity and its token is
    # created by hand in BotFather. Making it required would mean the whole
    # settlement bot refuses to start until that has happened — a feature
    # nobody is using yet able to take the desk offline.
    #
    # Absent, the fourth dispatcher is never built and every introducer
    # command simply does not exist; the other three bots run exactly as
    # before. See main.py.
    observer_bot_token: str
    introducer_bot_token: str | None = None

    @classmethod
    def from_env(cls) -> "Config":
        return cls(
            bridge_bot_token=_req("BRIDGE_BOT_TOKEN"),
            supplier_bot_token=_req("SUPPLIER_BOT_TOKEN"),
            client_bot_token=_req("CLIENT_BOT_TOKEN"),
            observer_bot_token=_opt("OBSERVER_BOT_TOKEN", ""),
            introducer_bot_token=_opt("INTRODUCER_BOT_TOKEN", "") or None,
            bridge_user_id=int(_opt("BRIDGE_USER_ID", "0")),
            strict_bridge_user=_opt("STRICT_BRIDGE_USER", "false").lower()
            in ("1", "true", "yes"),
            bridge_channel_id=int(_req("BRIDGE_CHANNEL_ID")),
            database_url=_req("DATABASE_URL"),
            tronscan_api_base=_opt(
                "TRONSCAN_API_BASE", "https://apilist.tronscanapi.com/api"
            ),
            trongrid_api_base=_opt("TRONGRID_API_BASE", "https://api.trongrid.io"),
            trongrid_api_key=_opt("TRONGRID_API_KEY", ""),
            # TRC20 USDT (Tether) contract on TRON mainnet.
            usdt_contract=_opt(
                "USDT_CONTRACT", "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"
            ),
            poll_interval_seconds=int(_opt("POLL_INTERVAL_SECONDS", "20")),
            monitor_asset=_opt("MONITOR_ASSET", "USDT").strip().upper(),
            rate_staleness_hours=int(_opt("RATE_STALENESS_HOURS", "24")),
            merge_window_minutes=int(_opt("MERGE_WINDOW_MINUTES", "120")),
            near_completion_inr=Decimal(_opt("NEAR_COMPLETION_INR", "300000")),
            min_deposit_amount=Decimal(_opt("MIN_DEPOSIT_AMOUNT", "1")),
        )
