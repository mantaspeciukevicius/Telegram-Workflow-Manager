---
name: telegram-workflow-manager
description: Maintain or troubleshoot the self-hosted Telegram Workflow Manager, including Docker worker status, account sessions, backup routes and the scheduled invite inbox. Use for this app's setup, diagnostics, deployment and documentation.
---

# Telegram Workflow Manager

Read the [operator guide](../../../docs/HOWTO.md) for dashboard labels, setup and recovery. Confirm which checkout and Compose project are active before applying code changes. A deployment can bind a different `app` directory from the Git checkout. Locate it with `docker compose ls` or the service's Compose working-directory label.

## Invite inbox

- `tgcf-invites` checks the unpaused accounts among `user1`, `user2` and `user3` every six hours. Requests are at least three seconds apart per account. A rate-limited account retries separately after its saved Telegram wait, including after a worker restart. Docker owns the schedule. The first scan baselines joined sources. Later scans resume from each account's saved checkpoints. Treat a history backfill as separate work when the user requests it.
- Check **Backup Control → Invite inbox** or `.tgcf_invite_inbox_status.json` in the active app bind mount. Report the per-account state, last worker report, next scheduled check and copy count. Use `docker compose logs --tail 50 tgcf-invites` for errors. Container uptime alone only confirms the service started.
- The worker is `app/vendor/tgcf/invite_inbox.py`. Link parsing lives in `app/vendor/tgcf/invite_links.py`. Keep deduplication shared across accounts and keep destination history checkpoints per account, since basic chat message IDs can differ. Preserve paid-subscription and invoice filtering. If Telegram blocks forwarding, the invite inbox copies the text or caption and includes eligible hidden or button links.
- Keep `.tgcf_invite_inbox.json`, `.tgcf_invite_inbox/`, account configuration and session strings in the private deployment. When publishing code, verify that private chat IDs, invite tokens, connection assignments and session data are absent from the staged changes.

## Backups and verification

- Start with membership, account assignment, pause state, route health and saved progress when a backup appears stale. Preserve offsets and distinguish a successful transfer from a caught-up check or a source-link fallback.
- For code changes, run the relevant tests without Telegram network access. For an authorized deployment, restart only the changed service when possible and verify a fresh status report from the running worker. Use ordinary user traffic for live confirmation.
