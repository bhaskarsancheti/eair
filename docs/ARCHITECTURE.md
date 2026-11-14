# Architecture rules

These rules exist because breaking them has cost real money or real downtime. Any change must keep them.

1. **Broker isolation.** Zerodha and Dhan never read, fall back to, or cross-reference each other's
   feed, cache or API — not even as a resilience patch during an outage. Each broker's LTP, positions and
   orders come only from that broker's own connection. Prices are looked up only through
   `app_state.ltp_for_trade(token)`, which carries the broker inside the token.
2. **"Open position" means `db_models.OPEN_TRADE_STATUSES`**, never `status == "MONITORING"`.
3. **Every path that adds exposure calls `risk_checks.check_new_exposure()`.**
4. **An exit is not done until it fills.** Only `db_trades.reopen_trade_after_failed_exit()` may move a
   trade out of an exit status.
5. **Never call KiteTicker methods directly from asyncio code** — route them through the reactor
   (`TickerSupervisor._in_reactor`).
6. **Dhan: minting a token kills the previous one everywhere.** Before re-logging in, rule out quota
   (`GET /api/dhan/quota`), data-plan entitlement and client-id mismatch (`GET /api/auth/dhan/diagnostics`).
   UNKNOWN means do nothing. Any automatic healer must have a cap.
7. **Frontend:** every button that sends a POST/PUT/DELETE uses `useBusyAction()` and is disabled while
   busy; every tab whose main fetch can fail shows that failure instead of silently showing stale data.
8. **Shortcuts and the command palette never place, modify, cancel or exit an order.**
