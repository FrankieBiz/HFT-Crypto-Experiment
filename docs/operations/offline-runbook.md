# Offline NVDA runbook

Run `make check build demo` from the project checkout. The demo directory printed
in the summary contains the source manifest, quote fixtures, and two matching
replay reports. Review `replay.json` for signal frequency, fills, recovery, and
daily net P&L. A null daily P&L means exposure was unresolved at the close.

Use the [setup guide](../../SETUP.md) to import historical quotes and run the
registered study. Keep generated quotes, reports and registries outside Git.
