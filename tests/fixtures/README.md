Frozen copies, never edited (tests/test_golden_old_receipts.py pins them).

- `argus-required.json`: the Argus lead's real `~/.local/state/argus-desktop-ci/required.json` (SHA-256 0ed395ea...).
- `argus-receipt-green-9d16abbd.json`: the real green receipt of job 2851eeb9 (commit 9d16abbd, 5,343 tests).
- `argus-receipt-red-adc6d7ed.json`: the real red result of job fcf2bf8b (commit adc6d7ed).
- `argus.desktop-ci.toml`: Argus's real `.desktop-ci.toml`, byte for byte from `git -C ~/repositories/argus show
  origin/main:.desktop-ci.toml` at origin/main 9d16abbd61602dea96e7f7c2d899f3559984718a (pipelined phases, b21bfb5f;
  census `preflight-history`), SHA-256 019a2f90...9592. (`examples/` now holds generic examples.)
- `argus-census-none.desktop-ci.toml`: an earlier example config (census `none`), kept only to show it differs.
- `argus-required-cache-candidate.json`: the Argus cache profile built for task c337d288, byte for byte
  `deploy/dev-host/desktop-required.json` of that Argus change (SHA-256 5327f74a...): `argus-required.json` plus
  `force_full_paths`, `max_carried` 16 and the 24 h / 20-green bound. A candidate until the owner pins it.
- `mindhive.desktop-ci.toml`, `mindhive-required.json`: MindHive's shipped example config and 33-report profile.
