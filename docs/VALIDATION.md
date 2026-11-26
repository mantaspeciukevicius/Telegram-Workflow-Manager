# Validation scope

## Current automated checks

As of 27 November 2026, **83 offline tests pass** in the application's Python 3.10 container environment. Test cases use synthetic accounts, fake Telegram clients and temporary state. They do not require production session strings or send Telegram messages.

Coverage includes:

- Source versus receiver coverage, account assignment, alias handling, bulk dump routing, conflict detection, loop prevention and preserved offsets/destinations.
- Weighted history scheduling, cooldown rotation, interrupted-turn accounting, run-once execution and dynamic route changes.
- Message copying, oversized captions, Unicode text limits, FloodWait retries, native invoices/Stories and source-link recovery for unavailable Stories.
- Session authorization, revoked sessions, connectivity failures, credential changes, truthful status labels and worker refusal to launch unauthorized jobs.
- QR expiration, two-step passwords, cancellation, identity checks, concurrent credential edits, persistence and the password-completion status race.
- Dashboard password throttling and login controls.
- Persistent suspension of sources no longer joined, route-change invalidation, explicit restricted-message fallback, preserved source references, unchanged blocked offsets and dashboard visibility while another route runs.

Tests do not establish that every possible Telegram message type is supported, that delivery is exactly once, or that every configured route is currently accessible.

## Repeat the offline suite

Build the Compose image, then run the suite with networking disabled and production state excluded from the mounts:

```sh
docker compose build tgcf-web
TGCF_TEST_IMAGE=$(docker compose images -q tgcf-web)
docker run --rm --network none --read-only --tmpfs /tmp:size=64m \
  -e PYTHONPATH=/workspace/app/vendor -e PASSWORD=synthetic-demo-password \
  -v "$PWD/app/vendor:/workspace/app/vendor:ro" \
  -v "$PWD/app/worker_service.py:/workspace/app/worker_service.py:ro" \
  -v "$PWD/tests:/workspace/tests:ro" -w /tmp "$TGCF_TEST_IMAGE" \
  python -m unittest discover -s /workspace/tests -v
```

Use the application image, not bare system Python: TGCF's installed package metadata and historical dependencies are required.

## Synthetic history-runner integration

The actual runner can also be exercised with synthetic subprocesses, temporary configuration and no Telegram access:

```sh
TGCF_TEST_IMAGE=$(docker compose images -q tgcf-web)
docker run --rm --network none --read-only --tmpfs /tmp:size=64m \
  -e PYTHONPATH=/vendor \
  -v "$PWD/app/vendor:/vendor:ro" \
  -v "$PWD/app/tgcf_single_runner.py:/actual-runner.py:ro" \
  -v "$PWD/tests/check_runner_integration.py:/check.py:ro" \
  "$TGCF_TEST_IMAGE" python /check.py
```

## Deployment checks and limitations

Recent deployment checks confirmed that the dashboard responds, joined-source failures become persistent blocks, a Premium restriction becomes a blocked route, user1 continues processing other routes, and user2 completes its history pass. These are point-in-time checks, not guarantees of future route health. A disconnected account remains disconnected until its owner reconnects it.

Earlier production checks verified transfers after caption, invoice, empty-entry and Story fixes. QR authentication requires the user's approval and any two-step password; automated tests simulate those steps rather than operating a real account.

Historical UI and screenshot checks used isolated synthetic accounts and joined-chat fixtures. The gallery has not been recaptured for the newest route-health and QR controls. It contains no production credentials or private chat identities.

A maintainer should test a small, authorized route before broad deployment. Review source/destination access and private state independently; source-code tests cannot verify those permissions. Preserve encrypted private-state backups and never run original and restored workers against the same routes simultaneously.
