# Setup and troubleshooting

## Configure an account

Create Telegram API credentials at [my.telegram.org](https://my.telegram.org/) and save them on **Telegram Login**. Additional accounts can reuse the primary API credentials. The assigned account must belong to the source and have permission to post to the destination.

### QR login on a headless server

Open the dashboard on a PC; the server does not need a monitor. Use **Telegram Login** for the primary account and **Multi User** for additional accounts.

1. Expand **Log in with QR** and select **Generate new login QR**.
2. On Android, select the intended Telegram account, then **Settings → Devices → Link Desktop Device**. Scan and approve the QR displayed on your PC.
3. The dashboard updates automatically. If a two-step password is required, enter it in **Step 2 of 3** and submit it. This is your Telegram password, not a phone unlock PIN or login code.
4. At **Step 3 of 3**, verify the account identity and select **Finish login and save session**.

QR approval alone does not save the session. QR codes expire after about one minute; the password-entry wait times out after two minutes. Cancel or generate a new QR to restart. A known additional-account ID mismatch or concurrent credential edit prevents saving.

Additional accounts also support phone-code login: save their phone number, select **Send login code**, then **Complete login**, including the two-step password if requested. The primary page also accepts a session string generated locally on a trusted machine. Do not put codes, passwords, session strings or QR tokens into GitHub issues or screenshots.

### Saved sessions and reconnection

**Verify saved session** checks Telegram authorization without requesting another login code. A saved string is not proof that it is authorized. A recent successful check is displayed for five minutes. Revoked sessions show **Login required**; connectivity errors have a separate status.

Removing the backup tool from Telegram's Devices list invalidates its session. Reconnect using QR or phone-code login; keep the authorized backup-tool session if you want backups to continue. Workers notice changed saved credentials and retry automatically without resetting offsets. User3 or any other disconnected account can remain disconnected while other accounts work normally.

## Add a route

Open Connections, choose an account, select a source and add destinations. Use the chat browser to confirm IDs and distinguish migrated groups. Save, then run a one-time catch-up on a small, authorized test route before starting scheduled or LIVE operation.

## See which chats are backed up

Open **Connections → Chat & channel list**, choose a Telegram account, then click **Load joined chats / channels**. Search by name, ID, username or destination and use **Backup filter** to focus on unconfigured or problematic routes.

| Status | Meaning |
| --- | --- |
| Not configured | No source connection; being a receiver alone does not count |
| Backing up now / Live forwarding | Recent worker report lists this connection as active |
| Scheduled | An enabled assigned route is waiting for its worker turn |
| Account paused / Route paused / Disabled | Collection is intentionally stopped for that scope |
| Unassigned account / No destination / Not logged in | Configuration or login needs attention |
| Configured · worker unavailable / Worker error | Route exists, but worker activity is missing or failed |
| History limit reached | The configured finite history boundary was reached |

A configured or scheduled route is not proof that all its history has finished copying. Use Backup Control for offsets, activity, Telegram errors and logs. Joined-chat membership is refreshed only when you load it; route and worker status are read again on page interaction.

## Configure a shared dump

1. Load joined chats for the account that can read your sources and post to your archive.
2. Open **Shared dump chat**. Pick a joined destination or enter a chat ID/public username. Save once; it is a shared default across accounts.
3. In **Quick backup to dump**, select one or several source chats and click **Back up selected chats to dump**. No source ID copying or separate account-assignment step is needed.
4. Check Backup Control. New sources get enabled routes starting at message zero; existing workers pick them up on their next cycle. A paused account stays paused until you resume it. LIVE mode handles new messages rather than historical catch-up.

To also send an existing topic backup to the dump, enable **Also include my existing backups · keep their current destinations** and select the route. Only enabled routes assigned to the selected account are offered. Its existing destination, identity and offset remain intact; the dump receives messages processed from that saved offset on the next cycle. Existing history is not automatically replayed. For a deliberate history replay or destination replacement, use the existing connection/offset controls and consider duplicates.

Changing or clearing the shared default affects future shortcut operations, not existing routes. Every assigned account needs permission to post to the destination. Invite/message links are not accepted as destination IDs; join the chat normally and use its ID or public username.

The shared setting persists privately in `app/.tgcf_dump_chat.json`. Keep it with configuration, assignments and offsets in encrypted backups. It contains private chat metadata and is excluded from Git.

## Understand offsets

A saved offset records history progress. Pending offset requests are applied by the worker. Restarting from zero can copy messages again. An interrupted API call can succeed remotely before the local offset is saved; this service cannot guarantee exactly-once Telegram delivery.

## Missing or stale status

Check `docker compose ps` and `docker compose logs --tail 100 tgcf-user1`. Ensure each connection is assigned, enabled and not paused. A stale runtime report means the worker may have stopped; investigate before issuing another job. The account lock prevents a second scheduler for the same account.

## Blocked routes and Telegram errors

History routes whose source is no longer in the assigned account's joined chats are suspended automatically. Their configuration and saved offsets remain intact. To restore one, rejoin with the assigned account and select **Backup Control → Blocked routes · recovery and skip preferences → Retry route from saved progress**. This does not override an account or route pause. Editing a route's source, destination, enablement, or account stops the previous job. Changing a source starts that route with a fresh offset. A Telegram request already in flight can still finish as the route changes.

Protected content, Premium requirements, paid media and recognized invalid-media failures block the route at the affected message rather than retrying it every round. No protected content is unlocked or purchased.

To deliberately continue without unavailable content:

1. Expand **Blocked routes · recovery and skip preferences** in Backup Control.
2. Review the reason and blocked source message ID.
3. Enable **Allow unavailable messages to be replaced by source links (content will not be backed up)**.
4. Select **Save skip preference**, then **Retry route from saved progress**.

This is a per-route preference for recognized restrictions. It posts a source reference instead of the unavailable content, then advances progress. It is off by default. Network failures and unexpected errors are not silently skipped. Source links can also become inaccessible later and are not copies of the media.

FloodWait is a Telegram-imposed delay; wait for the cooldown. Oversized captions are preserved as text replies to copied files. Invoices and shared Stories use native forwarding; an unforwardable Story can be represented by its source link. Empty entries with no text or media advance without sending an empty message.

### Understand Backup Control health

| Display | Meaning / action |
| --- | --- |
| Waiting for turn | Route is enabled and queued; account/route pauses are shown separately |
| Caught up · last checked | The last history pass reached the available end; newer messages may arrive afterward |
| Blocked · source unavailable | Assigned account is no longer joined; rejoin before retrying |
| Blocked · restriction reason | Review the affected message and choose whether to retry or explicitly allow source-link fallback |
| Failed · retry scheduled | An unexpected failure was recorded; review details and logs |
| Login required | Reconnect the assigned account |
| Session verification unavailable | Authorization could not be checked; investigate connectivity |

**Last successful transfer** and **Last source-link fallback** are separate. A reference to unavailable content does not count as a successful content transfer. These timestamps begin when the new health reporting records events; older transfers may have no timestamp. A running container alone is not proof that every route is healthy.

## Invite inbox

1. Choose a destination group or channel where the three participating accounts can post. Find its signed numeric ID under **Connections → Chat & channel list**.
2. In **Backup Control → Invite inbox**, enter the ID and an optional forum topic ID. Select **Enable invite inbox** and save.
3. Check each account’s status and the **Next scheduled check**. The first pass indexes existing destination messages and records the latest post in each source. Subsequent passes collect new invites from joined groups and channels about every six hours.

Use **Pause for 48 hours** in the same panel to pause invite scans for every account. The pause survives Docker restarts and ends at the time shown in the dashboard. Use **Resume now** to end it early. The worker keeps its scan checkpoints and respects any Telegram cooldown still in effect when it resumes.

When Telegram upgrades the destination from a basic group to a supergroup, the worker checks the old group's migration record and follows it once a scanning account can see the new group. The dashboard then shows the new destination ID. Saved source checkpoints, invite deduplication, and copy counts carry over. The worker indexes the new group's history separately. If the dashboard reports a migration problem, check that the scanning accounts are members and can post, then review the worker logs.

The standard Compose setup includes the service. When upgrading an existing deployment, start or check it from the Compose directory.

```sh
docker compose up -d --build tgcf-invites
docker compose ps tgcf-invites
docker compose logs --tail 50 tgcf-invites
```

If an account reports a login or posting problem, verify its saved session and destination permissions. The inbox respects account pauses and spaces requests at least ten seconds apart per account across chats and pages. Account checks start two minutes apart when the schedule is initialized. Rate-limited accounts retry after Telegram's wait, which is saved across worker restarts. The inbox skips duplicates, invoices, and chat invites whose pricing Telegram cannot verify as free. When Telegram blocks forwarding, the invite inbox copies the text or caption and exposes eligible invite links from buttons and hidden text. Keep `app/.tgcf_invite_inbox/` with the private runtime backup to preserve destination-specific deduplication and source checkpoints.

## Persistence

Keep the entire private runtime configuration, accounts, offsets and sessions under `app` in an encrypted backup. The Docker image alone does not contain this state. Restore with workers stopped and start only after verifying destination assignments. Never run the original and restored forwarding stack simultaneously against the same routes.

Quick backup to dump now defaults to **Hide chats used as sources or destinations**. This excludes chats referenced anywhere in configured routes, including disabled routes and routes assigned to other accounts. Uncheck it to show available destinations; also enable the existing-backups option when adding the dump to an existing source route. Existing destinations and offsets are preserved.

### History scheduling priorities

Backup Control → **History backup priorities · normal / dump** configures the normal time share (default 70%, minimum 50%), normal session limit (70 minutes), dump session limit (30 minutes), and which routes belong to the lower-priority queue. Settings apply at the next turn. Newly created quick-dump routes default to dump priority; existing topic routes remain normal when another destination is appended.

Each account schedules its own two queues. Actual elapsed time determines fairness, independently of route counts. Within each queue, routes take turns. While both queues have runnable history work, the long-run share follows the configured percentage; individual turns can temporarily differ. Spare capacity is available to the other queue when a queue is empty or finished. Completed routes have a five-minute cooldown; timed-out routes resume from their saved offsets. Paused, disabled and reassigned routes are filtered before each turn. Run-once visits every selected route once; live forwarding is unchanged.

Queue usage, interrupted-turn checkpoints and cursors persist in private sidecars. Scheduler settings preserve saved route offsets.
