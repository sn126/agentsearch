# Design doc: Auth service v2

Last updated: 2025-07-29

Status: current. Auth v2 supersedes the v1 design. Access tokens are valid for 15 minutes and refresh tokens for 14 days. Tokens are signed with asymmetric keys rotated monthly. Revocation is propagated to all gateways within 10 seconds via the event bus.
