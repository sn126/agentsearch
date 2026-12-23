"""Windows security descriptors (MS-DTYP 2.4.6, self-relative form): parse and build.

Only what the SMB connector needs: owner, group, control flags and the DACL's ACEs (type, flags, access mask, SID).
SACLs are never requested. The builder exists for tests and for setting fixture ACLs on the test Samba server.
"""
from __future__ import annotations

import struct
from dataclasses import dataclass, field

# Control flags
SE_DACL_PRESENT = 0x0004
SE_DACL_PROTECTED = 0x1000  # "inheritance disabled" on this object
SE_SELF_RELATIVE = 0x8000

# ACE types (MS-DTYP 2.4.4.1)
ACCESS_ALLOWED = 0x00
ACCESS_DENIED = 0x01
ACCESS_ALLOWED_OBJECT = 0x05
ACCESS_DENIED_OBJECT = 0x06
ACCESS_ALLOWED_CALLBACK = 0x09
ACCESS_DENIED_CALLBACK = 0x0A
ACCESS_ALLOWED_CALLBACK_OBJECT = 0x0B
ACCESS_DENIED_CALLBACK_OBJECT = 0x0C
ALLOW_TYPES = {ACCESS_ALLOWED, ACCESS_ALLOWED_OBJECT, ACCESS_ALLOWED_CALLBACK, ACCESS_ALLOWED_CALLBACK_OBJECT}
DENY_TYPES = {ACCESS_DENIED, ACCESS_DENIED_OBJECT, ACCESS_DENIED_CALLBACK, ACCESS_DENIED_CALLBACK_OBJECT}
OBJECT_TYPES = {ACCESS_ALLOWED_OBJECT, ACCESS_DENIED_OBJECT, ACCESS_ALLOWED_CALLBACK_OBJECT,
                ACCESS_DENIED_CALLBACK_OBJECT}
CALLBACK_TYPES = {ACCESS_ALLOWED_CALLBACK, ACCESS_DENIED_CALLBACK, ACCESS_ALLOWED_CALLBACK_OBJECT,
                  ACCESS_DENIED_CALLBACK_OBJECT}

# ACE flags
OBJECT_INHERIT = 0x01
CONTAINER_INHERIT = 0x02
NO_PROPAGATE_INHERIT = 0x04
INHERIT_ONLY = 0x08
INHERITED = 0x10

# Access mask bits that matter for reading a file's content
FILE_READ_DATA = 0x00000001
GENERIC_ALL = 0x10000000
GENERIC_READ = 0x80000000
READ_BITS = FILE_READ_DATA | GENERIC_ALL | GENERIC_READ
FULL_CONTROL = 0x001F01FF
READ_EXECUTE = 0x001200A9
MODIFY = 0x001301BF
WRITE_ONLY = 0x00100116  # write data/append/attributes/EA + SYNCHRONIZE, no read


class SDError(ValueError):
    pass


@dataclass(frozen=True)
class Ace:
    type: int
    flags: int
    mask: int
    sid: str

    @property
    def allow(self) -> bool:
        return self.type in ALLOW_TYPES

    @property
    def deny(self) -> bool:
        return self.type in DENY_TYPES

    @property
    def inherited(self) -> bool:
        return bool(self.flags & INHERITED)

    @property
    def applies_to_object(self) -> bool:
        return not self.flags & INHERIT_ONLY

    @property
    def reads(self) -> bool:
        return bool(self.mask & READ_BITS)


@dataclass
class SecurityDescriptor:
    control: int = SE_DACL_PRESENT | SE_SELF_RELATIVE
    owner: str | None = None
    group: str | None = None
    dacl: list[Ace] | None = field(default_factory=list)  # None = null DACL (no protection at all)

    @property
    def protected(self) -> bool:
        return bool(self.control & SE_DACL_PROTECTED)


def parse_sid(data: bytes, off: int = 0) -> tuple[str, int]:
    """-> (S-1-... string, length in bytes)."""
    if len(data) < off + 8:
        raise SDError("SID truncated")
    rev, n = data[off], data[off + 1]
    if rev != 1 or n > 15:
        raise SDError(f"bad SID header rev={rev} count={n}")
    auth = int.from_bytes(data[off + 2:off + 8], "big")
    end = off + 8 + 4 * n
    if len(data) < end:
        raise SDError("SID truncated")
    subs = struct.unpack_from(f"<{n}I", data, off + 8)
    return "S-1-" + "-".join([str(auth), *map(str, subs)]), 8 + 4 * n


def pack_sid(sid: str) -> bytes:
    parts = sid.split("-")
    if len(parts) < 3 or parts[0] != "S" or parts[1] != "1":
        raise SDError(f"bad SID {sid!r}")
    auth, subs = int(parts[2]), [int(x) for x in parts[3:]]
    return bytes([1, len(subs)]) + auth.to_bytes(6, "big") + struct.pack(f"<{len(subs)}I", *subs)


def _parse_acl(data: bytes, off: int) -> list[Ace]:
    if len(data) < off + 8:
        raise SDError("ACL truncated")
    _rev, _sbz, size, count, _ = struct.unpack_from("<BBHHH", data, off)
    aces, p, end = [], off + 8, off + size
    if end > len(data):
        raise SDError("ACL size past the end of the descriptor")
    for _ in range(count):
        if p + 4 > end:
            raise SDError("ACE truncated")
        typ, flags, asize = struct.unpack_from("<BBH", data, p)
        if asize < 8 or p + asize > end:
            raise SDError("bad ACE size")
        mask = struct.unpack_from("<I", data, p + 4)[0]
        q = p + 8
        if typ in OBJECT_TYPES:
            oflags = struct.unpack_from("<I", data, q)[0]
            q += 4 + (16 if oflags & 1 else 0) + (16 if oflags & 2 else 0)
        if typ in ALLOW_TYPES | DENY_TYPES:
            sid, _ = parse_sid(data[:p + asize], q)
            aces.append(Ace(typ, flags, mask, sid))
        else:  # audit/alarm/mandatory-label ACEs never decide access to content: skipped
            pass
        p += asize
    return aces


def parse(data: bytes) -> SecurityDescriptor:
    """Self-relative security descriptor -> SecurityDescriptor. Raises SDError on malformed input."""
    if len(data) < 20:
        raise SDError("security descriptor truncated")
    rev, _sbz, control, o_owner, o_group, _o_sacl, o_dacl = struct.unpack_from("<BBHIIII", data, 0)
    if rev != 1:
        raise SDError(f"unsupported security descriptor revision {rev}")
    sd = SecurityDescriptor(control=control)
    sd.owner = parse_sid(data, o_owner)[0] if o_owner else None
    sd.group = parse_sid(data, o_group)[0] if o_group else None
    if not control & SE_DACL_PRESENT or not o_dacl:
        sd.dacl = None  # null DACL: everyone has full access
    else:
        sd.dacl = _parse_acl(data, o_dacl)
    return sd


def _pack_ace(a: Ace) -> bytes:
    sid = pack_sid(a.sid)
    return struct.pack("<BBHI", a.type, a.flags, 8 + len(sid), a.mask) + sid


def build(sd: SecurityDescriptor) -> bytes:
    """SecurityDescriptor -> self-relative bytes (owner, group, DACL; no SACL)."""
    body = bytearray()
    off = 20
    o_owner = o_group = o_dacl = 0
    if sd.owner:
        o_owner = off + len(body)
        body += pack_sid(sd.owner)
    if sd.group:
        o_group = off + len(body)
        body += pack_sid(sd.group)
    control = sd.control | SE_SELF_RELATIVE
    if sd.dacl is not None:
        control |= SE_DACL_PRESENT
        aces = b"".join(_pack_ace(a) for a in sd.dacl)
        o_dacl = off + len(body)
        body += struct.pack("<BBHHH", 2, 0, 8 + len(aces), len(sd.dacl), 0) + aces
    else:
        control &= ~SE_DACL_PRESENT
    return struct.pack("<BBHIIII", 1, 0, control, o_owner, o_group, 0, o_dacl) + bytes(body)


def allow(sid: str, mask: int = READ_EXECUTE, flags: int = 0) -> Ace:
    return Ace(ACCESS_ALLOWED, flags, mask, sid)


def deny(sid: str, mask: int = READ_EXECUTE, flags: int = 0) -> Ace:
    return Ace(ACCESS_DENIED, flags, mask, sid)
