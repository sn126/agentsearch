# Design doc: Auth service v1 (deprecated)

Last updated: 2024-05-16

Status: deprecated, replaced by Auth v2. In Auth v1, access tokens are valid for 60 minutes and refresh tokens for 30 days. Tokens are signed with a shared HMAC secret rotated quarterly. This design is retained for reference only.
