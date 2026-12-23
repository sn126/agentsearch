# Design doc: Search service

Last updated: 2025-10-08

The Search service stores its index in 12 shards with one replica each. The p99 latency target is 180 ms for a query of up to eight terms. Writes arrive through the ingestion queue and are visible within 5 seconds. The service is written in Rust and deployed on the shared compute cluster.

Open question: whether to move to tiered storage once the corpus passes 2 billion documents.
