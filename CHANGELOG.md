# Changelog

All notable changes to the `deltachat_publish` project will be documented in this file.

## [1.6.0] - 2026-12-25

Fixes from a second review of 1.5.1.

### Changed
- **Attachment types**: only photos (JPEG, PNG, GIF, WebP, AVIF), audio and video (MP4, M4A, MOV, WebM, MP3, AAC, OGG, Opus) and PDF can be published. The content has to match the extension. The committed file name is made from the content.
- **Photo metadata**: EXIF, GPS, XMP and comments are removed from JPEG, PNG and WebP before the commit, without re-encoding (the orientation is kept). Other types are committed as they are. An image that is damaged or made of more than 10,000 segments or chunks is refused.
- **`set_admin.py --reset`** revokes the admin: `ADMIN_DC_FINGERPRINT` is no longer used afterwards, until a new fingerprint is set. Restart the container after it: the running bot may accept the old key for up to about 2 minutes.
- **Replies to non-admins** share one allowance of 20, refilled over an hour. The admin is not held back by it.
- **`update.sh`** records what it has deployed in `.deployed`. A failed build or start is tried again on the next run, and the healthcheck gets a success ping only while the container is running (and, right after a deploy, has not been restarted by Docker). A container stopped by hand is reported as a failure, not started. The first run after upgrading builds and starts once more.
- **`.env` / `.env.local`** are no longer executed by `update.sh`: only `MONITOR_URL` and `UPDATE_REF` are read, as plain `KEY=value` lines. The script sets both files to owner-only access.
- **Delta Chat Core 2.73.0** (`deltachat-rpc-server`, was 2.71.0).
- **Dependencies are locked with hashes**: `requirements.in` lists the direct ones, `requirements.txt` is compiled from it.

### Fixed
- Messages the bot does not act on are removed from its storage in all cases, including public commands, system messages and messages from bot accounts.
- Admin check, drafts and reply limits are kept per account, and the storage limits are set on every account.
- A message is no longer removed when the core cannot tell the chat type.
- Release workflow: event values are passed through the environment, the action and the image are pinned, and only the release job can write.

## [1.5.1] - 2026-12-19

### Changed
- **Delta Chat Core 2.71.0**: `deltachat-rpc-server` is pinned to 2.71.0 (was 2.66.0). Checked against the core changelog: the fields core removed since 2.66 (`show_padlock`, `is_encrypted`, `is_key_contact`, `Mailinglist`) are not read anywhere in the bot or its tests. All 126 unit tests pass with the real 2.71.0 wheel, and the rpc server starts and answers (version, account creation, config, contact lookup). No relay end-to-end test in this repository, so none was run.

## [1.5.0] - 2026-12-01

Fixes from the security and load audit of 1.4.1 (2 high, 5 medium, 8 low findings).

### Security
- **A mistyped command is never published** (H1): a message that starts with `/` is a command. An unknown one gets "Unknown command" and nothing is committed (before, a typo like `/addtransprt user pass` became a public blog post with the password in it).
- **Key fingerprint only** (H2): the sender's address is never used for authorization. Without a valid admin fingerprint every message is refused (a warning is logged at start). `set_admin.py --fingerprint` and `set_admin_fingerprint` refuse a value that is not a fingerprint instead of silently switching key checking off. `/help` no longer shows the owner address.
- **Drafts and 1:1 only** (M1): the bot works in private 1:1 chats only; groups and info/system messages are ignored (no reply, the message is deleted). A message from the admin becomes a draft; `/publish` commits it, `/cancel` drops it, a draft expires after 10 minutes. `PUBLISH_CONFIRM=false` restores publishing at once (still 1:1 only).
- **Denial rate limit** (M2): one "Access Denied" reply per contact per day, only in private chats, no `/initadmin` hint; the reply and log line happen once, not per message.
- **Image without secrets** (M3): new `.dockerignore` (`.env*`, `data/`, `.git`, tests, `*.db`). Settings reach the container through `env_file` at run time; the app reads no `.env` file itself.
- **Core storage bounded** (M4): stranger and group messages are deleted at once; `on_init` sets `delete_device_after` (`DELETE_DEVICE_AFTER`, default 86400 s) and `download_limit` (attachment limit x 4/3 for base64, + 1 MB).
- **YAML front matter** (M5): title and description are written as JSON strings (valid YAML), so backslashes, quotes and line separators cannot break the site build. Slugs are cut at 80 characters.
- `/status`, `/stats` are admin-only and the Forgejo connection test is cached for 60 s (L1). Attachments above `MAX_ATTACHMENT_MB` (default 20) are refused before they are read; publishing and `/status` run on a worker thread, one job at a time, so the event thread is never blocked (L2). The Forgejo URL must be https; redirects are not followed (the token is never resent elsewhere); a connection to a loopback/private/link-local address is refused before TLS and the token, checked on the real peer address instead of a separate DNS lookup (L3). `/initadmin` works only while no admin key is configured and only with `ADMIN_CLAIM_CODE` from `.env` (`/initadmin <code>`); the message with the code is deleted (L5). The `/addtransport` message with the relay password is deleted after handling; Forgejo error bodies stay in the log, the chat gets a short message (L8).

### Changed
- **Container hardening** (L4): runs as uid 10001 (user `bot`), `cap_drop: ALL`, `no-new-privileges`, `mem_limit: 768m`, `pids_limit: 1024`, log rotation (10 MB x 3). The account directory is now mounted at `/home/bot/.config/publishbot` (same host directory `data/publishbot`). **Upgrade:** `update.sh` stops the container once, changes the owner of the existing `data/` to uid 10001 (`chown -R`, `chmod -R o-rwx`; nothing is moved or deleted) and starts it; a manual deploy needs `sudo chown -R 10001:10001 data` first.
- **Pinned dependencies and base image** (L7): exact versions in `requirements.txt` (unused `aiohttp` removed), `python:3.11-slim` by digest, `curl` no longer installed in the image.
- `/stats` says "Posts published (last 30 days)" (the log is pruned after 30 days).

### Load
Per incoming message, 1,000 messages through `on_new_message` with a fake RPC (private chat, admin configured, `tests/test_audit_fixes.py::TestLoadPerMessage` asserts these bounds):

| message | RPC calls 1.4.1 -> 1.5.0 | DB connections 1.4.1 -> 1.5.0 | replies sent 1.4.1 -> 1.5.0 |
|---|---|---|---|
| stranger, any text | 3 -> 2 (`get_contact`, `delete_messages`) | 2 -> 0.001 | 1 -> 0.001 |
| `/help` from anyone | 3 -> 1 | 1 -> 0 | 1 -> 0.001 (one per 5 s per contact) |
| admin `/stats` | 4 -> 3 | 1 -> 1 | 1 -> 1 |

The first message per contact reads the key fingerprint (1 RPC), reused for 60 s; the first message per chat asks the chat type (1 RPC), reused for ever; the admin fingerprint from the database is cached for 60 s (a change by `set_admin.py` in another process is seen within 2 minutes). A publish no longer does a DNS lookup of its own. All in-memory state is bounded (1,000 entries, 20 drafts). No loop makes a call per item.

## [1.4.1] - 2026-11-23

### Fixed
- **Own Fingerprint Lookup Cached**: `dc_fingerprint.get_self_fingerprint()` called `get_chat_securejoin_qr_code` on every incoming message (the bot reads the sender's fingerprint before any command parse), and every such call mints a new invite token in the Delta Chat core that is never pruned. The bot's own fingerprint is now asked once per account and process (cached per rpc object, failures are not cached, `forget_self_fingerprint()` drops it, no lock is held across the RPC). `dc_fingerprint.py` is the same file as in the uptime bot 3.0.2. Measured with a fake RPC through `on_new_message`, 1,000 incoming messages: 1,000 `get_chat_securejoin_qr_code` calls before, 1 after. New tests in `tests/test_fingerprint_cache.py` (fail on 1.4.0).

## [1.4.0] - 2026-10-28

### Changed
- **Delta Chat Core 2.66.0**: `deltachat-rpc-server` is pinned to 2.66.0 (was 2.65.0). Core 2.66 removes the `configured_addr` config: `get_config("configured_addr")` now fails with "unknown key", and `addr` has been empty since core 2.61. The bot's own address now comes from its self contact (`dc_fingerprint.get_self_addr()`), which the core fills from the primary relay; this also works on older cores.

## [1.3.1] - 2026-10-28

### Changed
- **Fingerprint Lookup Ready for Core 2.66**: The contact's key block was picked by its address in the header, which core 2.66 no longer prints. It is now the one block that is not the bot's own key, recognised by the fingerprint in the bot's invite link (`dc_fingerprint.py`, shared between the bots).
- **Core Pinned to 2.65.0**: `deltachat-rpc-server` was `>=2.62.0`, so any image rebuild pulled core 2.66.0, which removes the `configured_addr` option the bot still reads. Core upgrades are now made on purpose, after reading the core changelog.

## [1.3.0] - 2026-10-24

### Added
- **Automatic Account Creation**: `bot.py serve` without a configured account now creates one by itself, so a new bot needs no `init` step. Without `RELAY` or `ADDR`/`MAIL_PW` in the environment the Delta Chat core (2.62+, `init_transports`) probes its built-in chatmail relay list, configures the fastest relay and later adds further relays in the background; `RELAY` and `ADDR`/`MAIL_PW` are still used when set (`RELAY` no longer defaults to `chatmail.uk`). A failure is logged and `serve` exits, so the container restart retries. Account setup now runs only for `serve`: before, any command (also `bot.py init <addr> <password>`) first configured a `chatmail.uk` account. `bot.py init <addr> <password>` and `bot.py init DCACCOUNT:server.tld` keep working and take precedence. Unit tests in `tests/test_auto_account.py` (mocked RPC).

### Changed
- **The server runs releases, not the tip of `main`.** `update.sh` deploys the newest `vX.Y.Z` tag, so a merge into `main` reaches the server only once it is released; several PRs can go out together. `UPDATE_REF` in `.env.local` pins a release (`UPDATE_REF=v1.2.2` - a rollback; empty again = newest) or follows a branch as before (`UPDATE_REF=main`). A release tag moved on GitHub or Forgejo makes the update fail instead of deploying the changed code. Errors that stopped the script with a message (both remotes unreachable, an unknown `UPDATE_REF`) now also ping the healthcheck's `/fail`, not only failed commands. The script now runs as one function, so the `git reset` that rewrites `update.sh` cannot confuse the running copy.
- **Releases are published by a tag** (new `.github/workflows/release.yml`): pushing `vX.Y.Z` checks that `bot.py` has that version, creates the GitHub release with the version's section of this file as its notes (an existing release is left alone), then sends the ntfy notification and the `bot-updated` dispatch to `hass-addons-deltachat` (now with `"version"` in the payload). Both used to go out on every push to `main` (`publish-changelog.yml`, removed), so Home Assistant users got unreleased code.
- **README**: the "Configure Email and Admin" step is optional; added the update and release notes.
- Releasing: merge, then `git tag -a vX.Y.Z -m "..." <commit> && git push origin vX.Y.Z`.
- **Upgrading:** tag `v1.3.0` right after merging this. Until then the new `update.sh` would deploy `v1.2.2`, which still has the old script that follows `main` - and the server would switch back and forth on every run.

## [1.2.2] - 2026-10-21

### Fixed
- **Admin Lost Access After Adding a Relay**: The bot read the sender's fingerprint from a `fingerprint` field that the JSON-RPC `Contact` object does not have, so the fingerprint was always empty and the admin was recognised by email address only. Since core 2.61 the client sends from its newest relay, so after the admin added a relay their address changed and publishing was denied. The fingerprint is now read from `get_contact_encryption_info()`, and when an admin fingerprint is configured only the key is checked, whatever address the message comes from. The address is checked only when no fingerprint is configured.

## [1.2.1] - 2026-10-16
- **MIT License**: the project is now licensed under MIT (`LICENSE`).

## [1.2.0] - 2026-10-14
- **`/transports` Shows the Relay Actually Used for Sending**: Since core 2.61 the core sends through the relay that last worked and switches only when it cannot connect, so the main address (`configured_addr`) says nothing about where mail goes out. `/transports` now lists relays in the order the core tries them, with the current sending relay first, shows the core's send queue (waiting messages and retries) and outgoing status, and per relay the incoming status, when the last message arrived, mailbox storage usage (⚠️ from 80%) and when it was added. The sending order and queue are read from the core's account database (read-only); the report is built by the shared `transports_view.py`.
- **Removed Misleading Per-Relay Sent/Received Counters**: They credited every message to `configured_addr` (or, in some places, the wrong address), so the numbers and "last sent" dates were wrong once the core sent through another relay. Counting them also cost extra RPC calls per message. The `transport_stats` table is left in place but no longer updated.
- **`/stats` No Longer Lists Transport Counters**: it points to `/transports` instead. The received counter was keyed by the sender's address, not a relay.

## [1.1.0] - 2026-09-28

### Removed
- **Resilient Sending Mode**: Removed the resilient-send `send_msg` patch. It switched `configured_addr` and called `resend_messages`, but since Delta Chat core 2.61 the SMTP relay is no longer chosen by `configured_addr`: the core tries the newest relay first and falls back to the next one if a relay is unreachable. The patch could no longer switch relays and only produced duplicate resends.

### Changed
- **`/setprimary` and `/resilient` Deprecated**: Both commands are disabled and only reply with an explanation of how the core picks relays now. They are removed from `/help`.
- **`/transports` Sending Order**: Relays are listed newest first, in the order the core tries them for sending, instead of marking `configured_addr` as "Used for sending".
- **Core Requirement**: `requirements.txt` now requires `deltachat-rpc-server>=2.62.0`.

## [1.0.5] - 2026-09-24

### Fixed
- **`update.sh` Deployed the Wrong Branch**: Branch detection took the first remote branch in alphabetical order, so a leftover PR branch such as `origin/claude/...` sorted before `origin/master` and was deployed instead (and new `master` commits were reported as "Already up to date"). It now follows the checked-out branch, falling back to `main`/`master`.

## [1.0.4] - 2026-09-16

### Security
- **SSRF Protection in Forgejo Client**: Added URL validation (`is_safe_url`) in `ForgejoClient.commit_files` and `ForgejoClient.check_connection` with DNS resolution to block loopback, private, link-local, multicast, and cloud metadata IP ranges (`169.254.169.254`, `127.0.0.0/8`, etc.), plus `.local`, `.internal`, and `.lan` domains.
- **Bounded Response Reads**: Enforced read byte limits on Forgejo API responses (10 MB for commits, 64 KB for errors and connectivity checks) to prevent memory exhaustion.
- **Dependency Pinning**: Pinned dependencies to secure version bounds in `requirements.txt` (`deltabot-cli>=8.1.2,<9.0.0`, `aiohttp>=3.10.11,<4.0.0`, `qrcode>=7.4.2,<8.0.0`).

## [1.0.3] - 2026-09-09

### Added
- **Private Chat Enforcement**: Enforce private 1:1 chat for `/addtransport` and `/initadmin` to prevent credential exposure in group chats.
- **Resilient Transport Sending**: Integrated `_setup_resilient_mode` with concurrency lock and automatic fallback transport resending.
- **Automated Retention & Pruning**: Periodic background cleanup task in `on_start` for database records and transport statistics.
- **Transport Command Unit Tests**: Added `tests/test_transport_commands.py` covering private chat constraints, resilient mode toggle, and error sanitization.

### Fixed
- **Transport Command Error Sanitization**: Sanitized error output in `/transports`, `/addtransport`, `/rmtransport`, `/setprimary`, and `/resilient`.

### Changed
- **SQLite Performance Optimization**: Enabled WAL mode (`journal_mode=WAL`, `synchronous=NORMAL`, `busy_timeout=5000`) and in-memory buffered transport statistics.

## [1.0.2] - 2026-09-07

### Added
- **Options.json Fallback for Display Name & Status Text**:
  - `on_init` now checks `/data/options.json` fallback when `DISPLAY_NAME` or `STATUS_TEXT` are not set in environment variables.

## [1.0.1] - 2026-07-30

### Added
- **Profile Metadata Customization (`.env`):** Added support for `DISPLAY_NAME`, `STATUS_TEXT`, and `AVATAR_PATH` environment variables to easily set bot profile details.
- **Terminal ASCII QR Code Display:** Output securejoin QR code and invite URI in container logs on startup for easy contact scanning.
- **Auto Account Setup (`on_init`):** Automated bot account initialization and transport configuration (`RELAY` or `ADDR`/`MAIL_PW`).

### Fixed
- **Synchronous Event Handler:** Converted `on_new_message` to a synchronous callback to eliminate `RuntimeWarning: coroutine 'on_new_message' was never awaited`.
- **Dependency Pinning:** Pinned `deltachat2[full]<1.0.0` and `deltabot-cli>=8.1.2` in `requirements.txt`.
- **Command CLI Entry Point:** Fixed `BotCli` entry point to `dc_cli.start()` and event decorator to `@dc_cli.on(...)`.
- **Script Executable Permission:** Made `update.sh` executable (`chmod +x update.sh`).
- **Docker Compose Cleanup:** Removed obsolete `version:` attribute and unused port 8080 mapping.

## [1.0.0] - 2026-07-29

### Added
- Initial release of `deltachat_publish` Delta Chat bot.
- Single-commit multi-file publishing via Forgejo REST API `ChangeFilesOptions`.
- Automatic Russian title transliteration to URL slugs (`post_builder.py`).
- Flexible Astro blog layout support: `single_file` (`gluek.info`) and `folder` (`Astro Nano`).
- Automatic Frontmatter generation (`title`, `description`, `date`).
- Support for attached photos with automatic Markdown image link insertion.
- Admin ownership claim (`/initadmin`), authorization verification, and set_admin.py CLI tool.
- Standard commands: `/help`, `/donate`, `/status`, `/list`, `/stats`, `/transports`.
- SQLite database storage with thread locking (`database.py`).
- Docker containerization (`Dockerfile`, `docker-compose.yml`, `Caddyfile`).
- Healthchecks pings and backup remote fallback in `update.sh`.
- Comprehensive unit test suite (`tests/test_publish.py`) and GitHub Actions CI workflow.
