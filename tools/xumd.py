#!/usr/bin/env python3
"""xumd.py: list and extract the members of an Unreal module archive (.umd, Epic's FFileManagerArc), standard library
only.

The archive (Core/Inc/FFileManagerArc.h): the members' bytes, then the directory, then a 20-byte trailer at the very
end: u32 magic 0x9FE3C5A3, i32 directory offset, i32 file size, i32 version (1), u32 CRC. The directory is a
compact-index count of items, each an FString name (compact-index length counting the NUL, then the characters), u32
offset, u32 size and u32 flags. Names are paths relative to the game folder with backslashes
(System\\Core.u, Textures\\X.utx). Read through a linear-load recording, the same header and directory appear at
the start of every stream (tools/xlin.py). A gzip of an archive is read the same way.

  tools/xumd.py list <archive.umd>                         every member with its offset and size
  tools/xumd.py extract <archive.umd> <dir> [<name>...]    every member (or the named ones) under <dir>, in its folder
"""

import gzip
import io
import os
import struct
import sys

MAGIC = 0x9FE3C5A3
TRAILER = 20


class UmdError(Exception):
    pass


def compact_index(b, o):
    """An Unreal compact index at b[o]: (value, next offset)."""
    x = b[o]
    o += 1
    v = x & 0x3F
    if x & 0x40:
        shift = 6
        while True:
            y = b[o]
            o += 1
            v |= (y & 0x7F) << shift
            shift += 7
            if not y & 0x80:
                break
    return (-v if x & 0x80 else v), o


def fstring(b, o):
    """An Unreal FString at b[o] (compact-index length counting the NUL; negative = UTF-16): (text, next offset)."""
    n, o = compact_index(b, o)
    if n < 0:
        raw = b[o:o - 2 * n]
        return raw.decode('utf-16-le').rstrip('\0'), o - 2 * n
    return b[o:o + n].decode('latin-1').rstrip('\0'), o + n


def parse_trailer(b):
    """(directory offset, file size, version, CRC) from the 20 trailer bytes."""
    magic, table, size, ver, crc = struct.unpack('<IiiiI', b)
    if magic != MAGIC:
        raise UmdError('no module archive trailer (magic %08x)' % magic)
    return table, size, ver, crc


def parse_directory(b, o=0):
    """The directory at b[o]: ([(name, offset, size, flags)...], next offset)."""
    count, o = compact_index(b, o)
    items = []
    for _ in range(count):
        name, o = fstring(b, o)
        off, size, flags = struct.unpack_from('<III', b, o)
        o += 12
        items.append((name, off, size, flags))
    return items, o


class Archive:
    """An open module archive: items is [(name, offset, size, flags)], read(item) gives a member's bytes."""

    def __init__(self, path):
        self.path = path
        self.f = open(path, 'rb')
        if self.f.read(2) == b'\x1f\x8b':
            # a gzip of an archive (the 2002 preview build's XboxGame.gz): read from memory
            self.f.close()
            with gzip.open(path, 'rb') as g:
                self.f = io.BytesIO(g.read())
        self.f.seek(0, 2)
        self.size = self.f.tell()
        if self.size < TRAILER:
            raise UmdError('%s: too small for a module archive' % path)
        self.f.seek(self.size - TRAILER)
        self.table, declared, self.version, self.crc = parse_trailer(self.f.read(TRAILER))
        if declared != self.size:
            raise UmdError('%s: the trailer says %d bytes, the file has %d' % (path, declared, self.size))
        self.f.seek(self.table)
        self.items, _ = parse_directory(self.f.read(self.size - TRAILER - self.table))

    def close(self):
        self.f.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def read(self, item):
        self.f.seek(item[1])
        return self.f.read(item[2])


def local_path(name):
    """A member name as a relative path of this system (System\\Core.u -> System/Core.u)."""
    return os.path.join(*name.replace('\\', '/').split('/'))


def main(argv):
    if len(argv) >= 2 and argv[0] == 'list':
        with Archive(argv[1]) as a:
            for name, off, size, flags in a.items:
                print('%10d %10d %s%s' % (off, size, name, ' flags=%x' % flags if flags else ''))
        return 0
    if len(argv) >= 3 and argv[0] == 'extract':
        want = {n.replace('/', '\\').lower() for n in argv[3:]}
        with Archive(argv[1]) as a:
            for item in a.items:
                if want and item[0].lower() not in want:
                    continue
                dst = os.path.join(argv[2], local_path(item[0]))
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                with open(dst, 'wb') as out:
                    out.write(a.read(item))
                print(dst)
        return 0
    print(__doc__.strip())
    return 2


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
