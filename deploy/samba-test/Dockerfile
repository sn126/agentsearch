# TEST-ONLY Samba file server for the SMB/NTFS connector integration tests (deploy/compose.ci.yaml, profile
# "samba"). Samba is GPL-3.0: this image is built only on CI/dev machines and is never part of a release bundle.
# component: package samba
FROM alpine:3.21
RUN apk add --no-cache samba samba-client attr
COPY smb.conf /etc/samba/smb.conf
COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh
EXPOSE 445
HEALTHCHECK --interval=2s --retries=30 CMD smbclient -L localhost -U 'astest%astest-pass' -m SMB3 >/dev/null 2>&1 || exit 1
ENTRYPOINT ["/entrypoint.sh"]
