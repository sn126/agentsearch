# Architecture: nightly data pipeline

Last updated: 2025-09-02

The nightly batch pipeline starts at 02:30 UTC and processes about 1.8 TB of event data. It has four stages: extract, dedupe, enrich and load. A full run normally completes in under 3 hours. Failed stages are retried twice before paging.
