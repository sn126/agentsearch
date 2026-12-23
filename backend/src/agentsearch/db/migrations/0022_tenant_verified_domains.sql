-- Email domains the operator has verified as belonging to this workspace. Members whose email is at
-- one of these domains hold the principal `domain:<d>`, which connectors emit for "anyone at <d>" sharing (Google
-- Drive). Empty by default: domain-shared documents are then readable only through explicit user/group grants.
ALTER TABLE tenant ADD COLUMN verified_domains text[] NOT NULL DEFAULT '{}';
