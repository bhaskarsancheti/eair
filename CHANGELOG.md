# Changelog

## 1.0.0

First public release: a self-hosted trading terminal for NSE and BSE cash equities, with Zerodha and Dhan.

**Privacy and security**
- The page loads nothing from other sites. The chart library is now included, and an unused one was removed.
- The browser is told to contact only your own EAIR server.
- EAIR creates a login password on first start if you don't set one.
- The README lists every address EAIR contacts and exactly what is encrypted.

**Fixes**
- Price polling pauses when the daily Zerodha login has expired, instead of retrying constantly.

**Good to know**
- Equity only. Futures and options are not supported.
- Automated order features are off by default.
