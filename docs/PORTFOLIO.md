# Telegram Workflow Manager — project summary

## LinkedIn description

Extended and deployed TGCF into a self-hosted, multi-account Telegram forwarding and history-backup service on an Ubuntu home server. Added Docker-owned schedulers, weighted backup queues, persistent progress, bulk shared-dump routing and a Streamlit operations dashboard. Locked, atomic JSON updates coordinate the UI and workers.

Recent reliability work adds headless QR login with two-step verification, authorization checks, suspension of routes whose accounts have left the source, explicit source-link fallback for restricted messages, and route-level health reporting. The dashboard distinguishes queued, caught-up, blocked and failed routes, with separate timestamps for copied content and source references. The current offline suite contains 83 passing tests.

## Attribution and scope

Built on [TGCF by Aahnik Daw and contributors](https://github.com/aahnik/tgcf), with substantial extensions. TGCF supplies the original forwarding engine, web UI, live/history modes and plugin system; this project does not claim those as original work. The MIT license and upstream attribution are retained.

The portfolio emphasizes deployment, reliability, maintainability and operational visibility. Screenshots use historical synthetic data rather than private account state. Tests cover defined behaviors; they do not guarantee exactly-once delivery, unrestricted copying or complete support for every Telegram media type.

Repository: [Telegram Workflow Manager](https://github.com/mantaspeciukevicius/Telegram-Workflow-Manager)
