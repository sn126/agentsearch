"""File-share access for the SMB connector: SmbFs (smbprotocol's smbclient, SMB 2/3) and FixtureFs (an in-memory
tree whose ACLs are materialised the way NTFS does it, for leak fixtures and tests).

Paths are share-relative with forward slashes: "<share>/<dir>/<file>". One directory listing returns name, size,
LastWriteTime and ChangeTime of every entry (FileIdBothDirectoryInformation), which is all change detection needs;
the security descriptor (READ_CONTROL, owner + group + DACL) and the content are read only for changed files.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from agentsearch_connectors import extract
from agentsearch_connectors.smb import sd as sdmod

READ_CONTROL = 0x00020000
OWNER_SECURITY_INFORMATION = 0x1
GROUP_SECURITY_INFORMATION = 0x2
DACL_SECURITY_INFORMATION = 0x4
SKIP_NAMES = {"thumbs.db", "desktop.ini", ".ds_store", "$recycle.bin", "system volume information", "~snapshot"}


@dataclass
class Entry:
    name: str
    is_dir: bool
    size: int = 0
    mtime: str = ""  # LastWriteTime, ISO 8601
    ctime: str = ""  # ChangeTime (changes on content, rename and ACL changes), ISO 8601


class NotFound(Exception):
    pass


def _iso(v: Any) -> str:
    if isinstance(v, datetime):
        return (v if v.tzinfo else v.replace(tzinfo=UTC)).astimezone(UTC).isoformat()
    return str(v or "")


def skip_name(name: str) -> bool:
    low = name.lower()
    return low in SKIP_NAMES or low.startswith("~$") or name in (".", "..")


class SmbFs:
    def __init__(self, config: dict):
        import smbclient

        self.smb = smbclient
        self.server = str(config["server"]).strip().strip("\\/")
        self.port = int(config.get("port") or 445)
        user = str(config.get("username") or "")
        dom = str(config.get("domain") or "").strip()
        if dom and "\\" not in user and "@" not in user:
            user = f"{dom}\\{user}"
        self.kw = {"port": self.port}
        try:
            smbclient.register_session(self.server, username=user or None, password=config.get("password") or None,
                                       port=self.port, encrypt=str(config.get("encrypt") or "").lower()
                                       in ("1", "true", "yes", "on") or None, connection_timeout=30)
        except Exception as e:
            raise ConnectionError(f"SMB session to {self.server}:{self.port} failed: {type(e).__name__}: {e}") \
                from None

    def unc(self, rel: str) -> str:
        return "\\\\" + self.server + "\\" + rel.strip("/").replace("/", "\\")

    def listdir(self, rel: str) -> list[Entry]:
        from smbprotocol.exceptions import SMBOSError

        out = []
        try:
            for e in self.smb.scandir(self.unc(rel), **self.kw):
                if skip_name(e.name) or e.is_symlink():  # reparse points (junctions, links) are not followed
                    continue
                info = e.smb_info
                out.append(Entry(e.name, e.is_dir(), int(info.end_of_file or 0), _iso(info.last_write_time),
                                 _iso(info.change_time)))
        except SMBOSError as err:
            if err.errno == 2:  # ENOENT
                raise NotFound(rel) from None
            raise
        return sorted(out, key=lambda x: x.name)

    def read_sd(self, rel: str) -> bytes:
        from smbclient._io import SMBFileTransaction, SMBRawIO
        from smbprotocol.open import SMB2QueryInfoRequest, SMB2QueryInfoResponse

        raw = SMBRawIO(self.unc(rel), mode="r", share_access="rwd", desired_access=READ_CONTROL, **self.kw)
        with SMBFileTransaction(raw) as t:
            req = SMB2QueryInfoRequest()
            req["info_type"] = 3  # SMB2_0_INFO_SECURITY
            req["file_info_class"] = 0
            req["file_id"] = raw.fd.file_id
            req["output_buffer_length"] = 65536
            req["additional_information"] = (OWNER_SECURITY_INFORMATION | GROUP_SECURITY_INFORMATION
                                             | DACL_SECURITY_INFORMATION)

            def recv(request):
                resp = raw.fd.connection.receive(request)
                q = SMB2QueryInfoResponse()
                q.unpack(resp["data"].get_value())
                return q["buffer"].get_value()

            t += (req, recv)
        return bytes(t.results[0])

    def set_sd(self, rel: str, data: bytes) -> None:
        """Write owner + group + DACL (tests and fixture setup only)."""
        from smbclient._io import SMBFileTransaction, SMBRawIO
        from smbprotocol.open import SMB2SetInfoRequest

        raw = SMBRawIO(self.unc(rel), mode="r", share_access="rwd",
                       desired_access=READ_CONTROL | 0x00040000 | 0x00080000, **self.kw)  # + WRITE_DAC, WRITE_OWNER
        with SMBFileTransaction(raw) as t:
            req = SMB2SetInfoRequest()
            req["info_type"] = 3
            req["file_info_class"] = 0
            req["file_id"] = raw.fd.file_id
            req["additional_information"] = (OWNER_SECURITY_INFORMATION | GROUP_SECURITY_INFORMATION
                                             | DACL_SECURITY_INFORMATION)
            req["buffer"] = data
            t += (req, lambda request: raw.fd.connection.receive(request))

    def read(self, rel: str, limit: int = extract.MAX_BYTES) -> bytes:
        buf = bytearray()
        with self.smb.open_file(self.unc(rel), mode="rb", share_access="rw", **self.kw) as f:
            while chunk := f.read(1024 * 1024):
                buf += chunk
                if len(buf) > limit:
                    raise extract.Skip("too_large", f"over {limit // (1024 * 1024)} MB")
        return bytes(buf)

    def exists(self, rel: str) -> bool:
        try:
            self.smb.stat(self.unc(rel), **self.kw)
            return True
        except OSError:
            return False

    def close(self) -> None:
        try:
            self.smb.reset_connection_cache()
        except Exception:
            pass


# ------------------------------------------------------------------------------------------------ fixtures
MASKS = {"read": sdmod.READ_EXECUTE, "full": sdmod.FULL_CONTROL, "modify": sdmod.MODIFY, "write": sdmod.WRITE_ONLY,
         "traverse": 0x001000A0}  # traverse + read attributes + synchronize: no FILE_READ_DATA
FLAGS = {"oi": sdmod.OBJECT_INHERIT, "ci": sdmod.CONTAINER_INHERIT, "np": sdmod.NO_PROPAGATE_INHERIT,
         "io": sdmod.INHERIT_ONLY}


def ace_from_spec(spec: list, is_dir: bool) -> sdmod.Ace:
    """["allow"|"deny", sid, mask name or int, [flags]] -> Ace. Directory ACEs inherit to files and folders by
    default (["oi", "ci"]), file ACEs do not."""
    effect, sid = spec[0], spec[1]
    mask = spec[2] if len(spec) > 2 else "read"
    mask = MASKS[mask] if isinstance(mask, str) else int(mask)
    flags = spec[3] if len(spec) > 3 else (["oi", "ci"] if is_dir else [])
    f = 0
    for x in flags:
        f |= FLAGS[x]
    return sdmod.Ace(sdmod.ACCESS_ALLOWED if effect == "allow" else sdmod.ACCESS_DENIED, f, mask, sid)


def inherit(parent: list[sdmod.Ace], child_is_dir: bool) -> list[sdmod.Ace]:
    """ACEs a new child gets from its parent's DACL (MS-DTYP 2.5.3.4.2, simplified)."""
    out = []
    for a in parent:
        oi, ci = bool(a.flags & sdmod.OBJECT_INHERIT), bool(a.flags & sdmod.CONTAINER_INHERIT)
        np_ = bool(a.flags & sdmod.NO_PROPAGATE_INHERIT)
        if child_is_dir:
            if ci:
                flags = 0 if np_ else a.flags & (sdmod.OBJECT_INHERIT | sdmod.CONTAINER_INHERIT)
                out.append(sdmod.Ace(a.type, flags | sdmod.INHERITED, a.mask, a.sid))
            elif oi and not np_:  # passes through to files below, does not apply to the folder itself
                out.append(sdmod.Ace(a.type, sdmod.OBJECT_INHERIT | sdmod.INHERIT_ONLY | sdmod.INHERITED, a.mask,
                                     a.sid))
        elif oi:
            out.append(sdmod.Ace(a.type, sdmod.INHERITED, a.mask, a.sid))
    return out


def canonical(explicit: list[sdmod.Ace], inherited: list[sdmod.Ace]) -> list[sdmod.Ace]:
    return [a for a in explicit if a.deny] + [a for a in explicit if not a.deny] + inherited


class FixtureFs:
    """{"server": name, "shares": {share: node}}; node = {"acl": [ace spec], "protected": bool,
    "children": {name: node}} for folders and {"text" | "b64", "acl", "protected", "mtime", "ctime",
    "owner", "dacl": "null"} for files. Each object's DACL is its explicit ACEs in canonical order followed by
    what it inherits from its parent unless protected, like NTFS stores it."""

    def __init__(self, data: dict):
        self.server = data.get("server", "fixture")
        self.nodes: dict[str, tuple[dict, list[sdmod.Ace] | None]] = {}
        for share, node in (data.get("shares") or {}).items():
            self._walk(share, node, [], True)

    def _walk(self, rel: str, node: dict, parent: list[sdmod.Ace], is_dir: bool) -> None:
        explicit = [ace_from_spec(s, is_dir) for s in node.get("acl") or []]
        dacl: list[sdmod.Ace] | None = canonical(explicit, [] if node.get("protected") else inherit(parent, is_dir))
        if node.get("dacl") == "null":
            dacl = None
        self.nodes[rel] = (node, dacl)
        for name, child in (node.get("children") or {}).items():
            self._walk(f"{rel}/{name}", child, dacl or [], "children" in child)

    def unc(self, rel: str) -> str:
        return "\\\\" + self.server + "\\" + rel.replace("/", "\\")

    def listdir(self, rel: str) -> list[Entry]:
        hit = self.nodes.get(rel.strip("/"))
        if hit is None or "children" not in hit[0]:
            raise NotFound(rel)
        out = []
        for name, child in sorted(hit[0]["children"].items()):
            if skip_name(name):
                continue
            is_dir = "children" in child
            size = 0 if is_dir else len(self._bytes(child))
            mt = child.get("mtime", "2026-01-01T00:00:00+00:00")
            out.append(Entry(name, is_dir, size, mt, child.get("ctime", mt)))
        return out

    def read_sd(self, rel: str) -> bytes:
        node, dacl = self.nodes[rel.strip("/")]
        desc = sdmod.SecurityDescriptor(owner=node.get("owner", "S-1-5-32-544"), group="S-1-5-21-0-0-0-513",
                                        control=sdmod.SE_DACL_PROTECTED if node.get("protected") else 0, dacl=dacl)
        return sdmod.build(desc)

    @staticmethod
    def _bytes(node: dict) -> bytes:
        if "b64" in node:
            import base64
            return base64.b64decode(node["b64"])
        return str(node.get("text", "")).encode()

    def read(self, rel: str, limit: int = extract.MAX_BYTES) -> bytes:
        data = self._bytes(self.nodes[rel.strip("/")][0])
        if len(data) > limit:
            raise extract.Skip("too_large", f"over {limit // (1024 * 1024)} MB")
        return data

    def exists(self, rel: str) -> bool:
        return rel.strip("/") in self.nodes

    def close(self) -> None:
        pass
