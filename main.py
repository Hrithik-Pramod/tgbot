"""
Entry point.

Runs three bots and the deposit monitor in one process, sharing one database
pool. Three tokens (decision D3) so Telegram shows each party only its own
command menu and a leaked supplier token cannot reach the Bridge.
"""

from __future__ import annotations

import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.fsm.storage.memory import MemoryStorage

from bot import (bridge_bot, bridge_trade, client_bot, membership, sending,
                 supplier_bot)
from bot import introducer_bot as introducer_bot_mod
from bot import observer_bot as observer_bot_mod
from bot.auth import ChatRoleMiddleware
from bot.escape import CommandEscapeMiddleware
from bot.labels import run_label_sync
from bot.menu import publish_menus
from bot.notifier import Notifier
from config import Config
from db.repo import Repo
from monitor.tron import DepositMonitor, TronClient

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
)
log = logging.getLogger("main")


def build_dispatcher(routers, repo, notifier, role: str, config) -> Dispatcher:
    dp = Dispatcher(storage=MemoryStorage())

    # Authorisation is by chat, not by individual user (client decision,
    # 7 Sep 2026). See bot/auth.py.
    middleware = ChatRoleMiddleware(
        repo, role,
        bridge_user_id=config.bridge_user_id,
        strict_bridge_user=config.strict_bridge_user,
    )
    # Outer, and therefore before any filter is evaluated: a command typed
    # during a multi-step flow clears the flow so the command reaches its own
    # handler instead of being read as an answer to the question on screen.
    # See bot/escape.py.
    dp.message.outer_middleware(CommandEscapeMiddleware())

    dp.message.middleware(middleware)
    dp.callback_query.middleware(middleware)
    # Edits arrive on their own observer. Without this the handler runs with no
    # `party` injected and raises — and worse, an unregistered chat would not
    # be filtered out, which is the one thing the middleware exists to do.
    dp.edited_message.middleware(middleware)

    # Handlers receive these by name rather than reaching for globals.
    dp["repo"] = repo
    dp["notifier"] = notifier

    for router in routers:
        dp.include_router(router)
    return dp


async def main() -> None:
    config = Config.from_env()
    repo = await Repo.connect(config.database_url)

    default = DefaultBotProperties(parse_mode=None)
    bridge = Bot(config.bridge_bot_token, default=default)
    supplier = Bot(config.supplier_bot_token, default=default)
    client = Bot(config.client_bot_token, default=default)

    # Before anything can send. Telegram refuses bursts and asks you to come
    # back in N seconds; until 3 November 2026 nothing did, the refusal came
    # back as an unhandled exception, and the bot recorded every payment
    # correctly while being unable to say so. See bot/sending.py.
    sending.install(bridge, supplier, client)

    notifier = Notifier(
        bridge_bot=bridge, supplier_bot=supplier, client_bot=client,
        repo=repo, config=config,
    )

    tron = TronClient(
        tronscan_base=config.tronscan_api_base,
        trongrid_base=config.trongrid_api_base,
        trongrid_key=config.trongrid_api_key,
        usdt_contract=config.usdt_contract,
        asset=config.monitor_asset,
    )
    monitor = DepositMonitor(
        repo=repo, client=tron, notifier=notifier, config=config
    )

    # Membership alerts go on the supplier and client bots only - those are the
    # groups whose membership grants command access.
    #
    # build_router() per dispatcher, never a shared instance: aiogram allows a
    # router exactly one parent, so reusing one raises "Router is already
    # attached" on the second include.
    dispatchers = [
        (build_dispatcher([bridge_bot.router, bridge_trade.router],
                          repo, notifier, "bridge", config), bridge),
        (build_dispatcher([membership.build_router(), supplier_bot.router],
                          repo, notifier, "supplier", config), supplier),
        (build_dispatcher([membership.build_router(), client_bot.router],
                          repo, notifier, "client", config), client),
    ]

    # Each party's name is read from its own group, by the bot that sits in
    # it — the supplier bot cannot see a client group and should not be able
    # to. See bot/labels.py.
    bots_by_role = {"bridge": bridge, "supplier": supplier, "client": client}

    # The fourth bot exists only if its token does.
    #
    # The introducer group is a later addition and its token is created by
    # hand in BotFather. Requiring it would mean the whole desk refuses to
    # start until somebody has done that — a feature nobody is using yet
    # able to take settlement offline. Absent, this block does not run and
    # the other three behave exactly as they always have.
    introducer_bot = None
    if config.introducer_bot_token:
        introducer_bot = Bot(config.introducer_bot_token, default=default)
        sending.install(introducer_bot)
        notifier.introducer_bot = introducer_bot
        dispatchers.append(
            (build_dispatcher([membership.build_router(),
                               introducer_bot_mod.router],
                              repo, notifier, "introducer", config),
             introducer_bot)
        )
        bots_by_role["introducer"] = introducer_bot
        log.info("introducer bot is configured and will poll")
    else:
        log.info("no INTRODUCER_BOT_TOKEN set; the introducer bot is off")

    # The fifth, on the same terms as the fourth: present only if its token
    # is. The run-off groups came later still, and a desk that has none of
    # them must not be unable to start because a token was never made.
    observer_bot = None
    if config.observer_bot_token:
        observer_bot = Bot(config.observer_bot_token, default=default)
        sending.install(observer_bot)
        notifier.observer_bot = observer_bot
        dispatchers.append(
            (build_dispatcher([membership.build_router(),
                               observer_bot_mod.router],
                              repo, notifier, "observer", config),
             observer_bot)
        )
        bots_by_role["observer"] = observer_bot
        log.info("observer bot is configured and will poll")
    else:
        log.info("no OBSERVER_BOT_TOKEN set; the observer bot is off")

    # Before polling starts, so the menu is right the moment anyone types a
    # slash. /issue was live for eight days and invisible the whole time
    # because this call did not exist (Bridge, 19 September 2026: "dont see -
    # /issue?").
    await publish_menus(bots_by_role)

    log.info("starting %d bots and the deposit monitor", len(dispatchers))
    try:
        await asyncio.gather(
            *[dp.start_polling(b, handle_signals=False) for dp, b in dispatchers],
            monitor.run_forever(),
            run_label_sync(repo, bots_by_role),
        )
    finally:
        await tron.close()
        await repo.close()
        for _, b in dispatchers:
            await b.session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log.info("shutting down")
