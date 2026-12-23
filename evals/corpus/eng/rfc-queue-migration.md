# RFC: Migrating the job queue to a log-based broker

Last updated: 2025-08-14

Decision date: 14 August 2025. Owner: Priya Nandakumar. We will migrate the job queue from the legacy message broker to a log-based broker, region by region, finishing by the end of Q1 2026. Rationale: replayability and consumer lag visibility. Rejected alternative: keep the legacy broker and add a dead-letter service.
