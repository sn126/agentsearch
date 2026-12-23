-- SharePoint Online / OneDrive (Microsoft Graph) and SMB / NTFS file share connectors.
-- New connector kinds. Their permission mapping writes nothing new to the schema: documents keep allow + deny rows
-- in document_acl (acl_set), and the groups a connector expands itself (SharePoint site groups group:sp:...,
-- Active Directory groups group:ad:<SID>) are principal / principal_alias / principal_membership rows whose source
-- is 'connector:<connector id>' (removed with the connector).
ALTER TABLE connector DROP CONSTRAINT connector_kind_check;
ALTER TABLE connector ADD CONSTRAINT connector_kind_check CHECK (kind IN ('files', 'gdrive', 'sharepoint', 'smb'));
