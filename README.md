# Telegram Workflow Manager

A self-hosted Telegram forwarding and history-backup tool with Docker workers and a Streamlit control panel.

**Based on [TGCF by Aahnik Daw and its contributors](https://github.com/aahnik/tgcf), with substantial modifications for multi-account operation, backup scheduling, progress recovery, and day-to-day administration.** TGCF provides the original forwarding engine, live/history modes, web interface, and plugin system. This project builds on that work; upstream attribution and the MIT license are retained in [NOTICE](NOTICE.md) and [LICENSE](LICENSE).

![Backup worker dashboard using synthetic accounts](docs/screenshots/dashboard.png)

## Added features and major modifications

- A dedicated Docker-owned scheduler for each account, plus a service for additional accounts.
- Catch-up backups, one-time history copying and live forwarding controls.
- Connection-to-account assignments, per-account pauses and per-connection controls.
- A joined-chat list that distinguishes source backups from receivers, with destinations, account assignment and worker/paused status.
- One shared dump destination for miscellaneous chats, with bulk setup and an option to add it to existing topic routes without resetting progress.
- An invite inbox that scans joined chats every six hours, deduplicates invite links across accounts, and filters Telegram-marked paid subscriptions and invoice posts.
- Weighted normal/dump queues with configurable time shares and session limits, persistent rotation, and cooldown handling that keeps later routes reachable.
- Saved offsets, progress reports, activity history and Telegram FloodWait visibility, with retries of the same message after rate limits.
- Recovery from oversized media captions: preserve the file and send the complete caption in text replies.
- Native invoice forwarding and automatic progress past empty history entries, so these message types do not block a backup.
- File locks, atomic JSON writes and merge-aware configuration updates to reduce concurrent-write conflicts.
- A password-protected Streamlit interface with session expiry and login throttling shared across browser sessions in each web-server process.

This is a forwarding service, not a chatbot. It depends on authorized Telegram accounts and on access to each source and destination. Telegram permissions, protected content and rate limits still apply. Copy only material you have permission to copy.

## Quick start

```sh
git clone https://github.com/mantaspeciukevicius/Telegram-Workflow-Manager.git
cd Telegram-Workflow-Manager
python3 scripts/configure.py
# Optional: set LAN_IP in a root .env to expose the UI on your trusted LAN.
docker compose up -d --build
```

The initial UI binds to loopback at `http://127.0.0.1:8501`. The generated dashboard password is in `app/.env`. The application refuses the upstream default password `tgcf`.

1. Sign in to the dashboard.
2. Open Telegram Login and supply your own API ID/hash from [my.telegram.org](https://my.telegram.org/), then complete the account login or supply an authorized session.
3. In Multi User, add additional accounts if needed. Session strings are equivalent to credentials: keep them private.
4. In Connections, select a source, destinations and assigned account. Confirm that the account can read the source and write to each destination.
5. Open Backup Control to choose scheduled catch-up, a single catch-up, or LIVE forwarding. Check status and logs before widening the scope.

Do not reset offsets to zero unless you intend to repeat history; that can duplicate messages. Exact once-only delivery across Telegram/network failures is not guaranteed. A successful container start alone does not prove forwarding is configured.

## How it works

```mermaid
flowchart LR
  UI[Streamlit control panel] --> State[Locked JSON configuration / requests]
  State --> Scheduler[Docker account services]
  Scheduler --> Runner[TGCF / Telethon runner]
  State --> Invites[Docker invite inbox]
  Invites --> Telegram
  Invites --> Progress
  Runner --> Telegram[Authorized Telegram sources and destinations]
  Runner --> Progress[Offsets / activity / logs]
  Progress --> UI
```

The UI queues work instead of launching forwarding processes. Workers retain progress and report status through files in the persistent `app` bind mount. Configuration and session files are deliberately excluded from this repository. Screenshots use synthetic accounts and connections with no Telegram session, and no forwarding worker is run for screenshots.

## Chat coverage and shared dump

In **Connections**, select an account and load its joined chats. The list shows whether a source backup route is configured, where messages go, and whether it is currently running, scheduled, paused, disabled or unavailable. Receiving copies is distinct from being backed up as a source.

Set **Shared dump chat** once by picking a joined chat or entering its ID/username. Select miscellaneous source chats in **Quick backup to dump**, then submit the selection. New routes are enabled, assigned to that account and begin history at message zero. They enter the existing worker’s next cycle. Account/route pauses and current worker modes remain unchanged.

Optionally include existing backups: the dump is added as another destination while the topic destination and saved offset are retained. Only messages handled after the next worker cycle go to the new destination; old history is not automatically copied there. Changing or clearing the default dump does not retarget or delete existing routes.

![Chat backup coverage with synthetic data](docs/screenshots/chat-coverage.png)

Duplicate submissions are idempotent, conflicting edits are rejected, and self/transitive forwarding loops are detected using known chat aliases. Each assigned account still needs access to the source and permission to post to the dump. See [setup and troubleshooting](docs/HOWTO.md) for the full workflow.

More interface views: [screenshot gallery](docs/SCREENSHOTS.md).

## Invite inbox

Open **Backup Control → Invite inbox**, select **Enable invite inbox**, and enter a destination chat ID. Give each participating account permission to post there. The `tgcf-invites` Docker service checks all three account slots every six hours and saves each distinct private chat or shared-folder invite once. It checks existing destination messages for duplicates and tracks progress between runs. On first discovery, a source starts at its latest message so the inbox collects new posts.

Select **Pause for 48 hours** to give all three accounts a break from invite scanning. The dashboard shows the resume time. The inbox resumes from saved progress automatically, or you can select **Resume now** to end the pause early.

If Telegram upgrades the inbox from a basic group to a supergroup, the worker verifies the replacement with Telegram, switches the destination ID, and retains saved scan progress and deduplication.

The worker skips invoice posts and chat invites whose pricing Telegram cannot verify as free. It spaces requests at least ten seconds apart for each account and saves Telegram wait deadlines across restarts. Account checks start two minutes apart when the schedule is initialized. A paused account stays out of the scan. If Telegram blocks forwarding an invite post, the inbox copies its text or caption and includes any eligible invite links from hidden text or buttons. Posts with a mix of eligible and skipped invites contribute only their eligible new links. The Docker service runs the schedule independently of the dashboard and Codex. [Setup and troubleshooting](docs/HOWTO.md#invite-inbox)

## Operations and recovery

```sh
docker compose ps
docker compose logs --tail 100 tgcf-user1
docker compose up -d --build
```

Services use `restart: unless-stopped`. For a consistent backup, pause jobs, let them save offsets, then stop the stack before archiving the private `app` state; restart afterward. Keep credentials, session strings, offsets and connection assignments together in an encrypted backup. A source checkout alone cannot restore your Telegram login or forwarding progress.

See [setup and troubleshooting](docs/HOWTO.md), [validation](docs/VALIDATION.md), and the [LinkedIn project summary](docs/PORTFOLIO.md).

Quick backup to dump now defaults to **Hide chats used as sources or destinations**. This excludes chats referenced anywhere in configured routes, including disabled routes and routes assigned to other accounts. Uncheck it to show available destinations; also enable the existing-backups option when adding the dump to an existing source route. Existing destinations and offsets are preserved.

### History scheduling priorities

Backup Control → **History backup priorities · normal / dump** configures the normal time share (default 70%, minimum 50%), normal session limit (70 minutes), dump session limit (30 minutes), and which routes belong to the lower-priority queue. Settings apply at the next turn. Newly created quick-dump routes default to dump priority; existing topic routes remain normal when another destination is appended.

Each account schedules its own two queues. Actual elapsed time determines fairness, independently of route counts. Within each queue, routes take turns. While both queues have runnable history work, the long-run share follows the configured percentage; individual turns can temporarily differ. Spare capacity is available to the other queue when a queue is empty or finished. Completed routes have a five-minute cooldown; timed-out routes resume from their saved offsets. Paused, disabled and reassigned routes are filtered before each turn. Run-once visits every selected route once; live forwarding is unchanged.

Queue usage, interrupted-turn checkpoints and cursors persist in private sidecars. Scheduler settings preserve saved route offsets.

### History forwarding recovery

History queue rotation retains its position when completed routes temporarily leave the eligible queue. Later backups therefore still receive their turns.

If Telegram rejects a media caption as too long, the file is copied with an empty caption and the full caption text is sent as plain-text replies, split at Telegram's text limit. Already accepted file and text sends are retained during FloodWait retries. Invoice messages use native forwarding because Telegram invoices cannot be uploaded as files; this does not make or authorize a payment. Empty history entries with no text or media advance the saved offset without sending an empty message.

These fixes were verified against running backup routes, including successful transfers after an oversized caption, an invoice, and an empty history entry. Destination IDs, credentials, route assignments, and progress remain private deployment state and are not included in this repository.

## Object-oriented structure

The application combines classes for stateful behavior with functions for small operations. TGCF already supplies configuration models (`Config`, `Forward`), the `TgcfMessage` message wrapper, and the `TgcfPlugin` base class used by its plugins. The local `FairScheduler` class owns history queue rotation and time-share accounting.

`MessageCopier` encapsulates copying one source message, with its Telegram client supplied explicitly. Its `CaptionDelivery` data objects track each destination's copied media and accepted caption chunks, allowing an in-process FloodWait retry to continue without repeating those accepted sends. The existing `send_message` entry point retains one copier per source-message wrapper, so history and live callers keep their existing interface. This retry state is in memory; it does not guarantee exactly-once delivery across worker restarts.

Offline tests cover normal copies, modified files, native forwarding, invoice handling, Unicode caption splitting, multiple destinations, and resuming partial sends after FloodWait. The refactor does not change route configuration, saved offsets, or scheduling policy.

### Session authorization status

Account pages distinguish a saved session from a session recently verified with Telegram. Use **Verify saved session** on Telegram Login or Multi User to run a read-only authorization check. Successful verification is shown for five minutes and is invalidated when credentials change.

Before starting a history or live job, workers verify saved user sessions without prompting for phone numbers or login codes. Revoked sessions show **Login required** in Backup Control and do not launch forwarding jobs. Connection failures show a separate verification error. Checks retry after five minutes; replacing saved credentials allows an immediate retry. These checks do not reset offsets or remove sessions, and a successful check is not a security audit of the account.

### Container and login security

The web UI allows five login attempts per minute across browser sessions in a single web-server process. Reconnecting does not reset the limit; a process restart does. The shared limit can temporarily delay legitimate logins during an attack. Existing authenticated sessions retain access.

All Compose services block privilege escalation with `no-new-privileges` and drop the `NET_RAW` capability. Apply these settings to existing containers by recreating them with `docker compose up -d --no-build --force-recreate`. Restrict access to the application directory and protect configuration backups: Telegram session strings grant account access. These controls do not revoke previously stolen sessions; review active devices in Telegram separately.

Run the offline login regression tests with `python3 -m unittest discover -s tests -p test_login_throttle.py`.

### QR login without a larkbox monitor

Open **Telegram Login** (primary account) or **Multi User** (additional accounts) on a PC and expand **Log in with QR**:

1. **Step 1 of 3:** Generate a QR, then scan and approve it on your phone using **Telegram → Settings → Devices → Link Desktop Device**. Select the intended Telegram account on your phone first.
2. **Step 2 of 3:** Enter the Telegram two-step verification password if requested. The page updates automatically while waiting for approval or password verification, and stops refreshing while you type.
3. **Step 3 of 3:** Review the authorized identity and click **Finish login and save session**. Scanning alone does not save the backup-tool session.

The server needs no monitor and no session-string copying. QR codes expire after about one minute; password entry times out after two minutes. Generating a replacement or cancelling stops the previous job. Credentials and temporary authorization state remain in the authenticated browser's server-side memory, not a public endpoint. Saved sessions use private state files; existing route assignments and offsets are retained. Known additional-account IDs must match, and concurrent credential changes are rejected before saving. Reloading/restarting the dashboard can interrupt an unfinished login; generate a new QR if needed.

### Blocked routes and recovery

History backups check whether their assigned account still has the source in its joined chats. If not, the route is suspended without deleting its configuration or changing its offset. After rejoining, use **Backup Control → Blocked routes → Retry route from saved progress**. Source/destination or assigned-account changes invalidate the suspension automatically.

Known restrictions (protected content, Premium requirements, paid media and invalid media) block the route at the affected message instead of retrying it every round. Backup Control shows the reason and source message ID. To continue without that content, explicitly enable **Allow unavailable messages to be replaced by source links**, save the preference, then retry the route. The tool records a reference; it does not unlock, purchase or bypass restricted content. Network and unexpected errors are not skipped. A source-link fallback is reported separately from a successful content transfer.

The **Backup Control** route overview distinguishes blocked routes, failed attempts, caught-up checks and queued turns, and shows the last successful transfer and last source-link fallback. Historical progress remains unchanged. QR login now polls while waiting for approval/password verification, stops polling while you type a password, and avoids a password-completion status race.

### Validation and documentation

The current offline suite contains **83 tests**, covering routing, scheduling, message recovery, authorization checks, QR login, dashboard login throttling, route suspension and explicit skip policies. See [validation scope and commands](docs/VALIDATION.md) and [setup and troubleshooting](docs/HOWTO.md). Screenshots are historical synthetic examples and may not show the newest controls.
