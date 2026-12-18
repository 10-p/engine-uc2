#!/usr/bin/env python3
"""xlin.py: open a linear-load stream (.lin) as the bytes the engine read, standard library only.

A .lin is what an Xbox game recorded while loading a level: every byte it read, in reading order, with no seeks, so
the level loads with one forward read of the disc. Two layers can wrap the recording:

- transport: either the raw recording, or Epic's compressed file (Core/Inc/FFileManagerXbox.h): blocks of
  u32 uncompressed size (at most 0x4000), u32 compressed size, then that many bytes of zlib data. A file whose first
  block parses as such is decompressed; anything else is taken as it is.
- envelope: when the recorder sat on a module archive (Core/Inc/FFileManagerLinear.h), the recording starts with
  i32 FakeSize (the archive's size) and an FString (the URL being loaded), then the reads of the archive: its
  20-byte trailer and its directory (tools/xumd.py), then the members' bytes. It ends with one LINEAR_CLOSE byte
  (0xB3). A recording without the envelope starts with a package's tag.

  tools/xlin.py info <file.lin>               the layers found, the URL, the archive directory's size
  tools/xlin.py dump <file.lin> <out>         the recorded bytes (transport removed), for inspection
"""

import struct
import sys
import zlib

import xumd

PACKAGE_TAG = b'\xc1\x83\x2a\x9e'
LINEAR_CLOSE = 0xB3
BLOCK = 0x4000


def _zlib_blocks(data):
    """The decompressed bytes of an Epic compressed file, or None when data is not one."""
    out = []
    o = 0
    while o < len(data):
        if o + 8 > len(data):
            return None
        usize, csize = struct.unpack_from('<II', data, o)
        if not 0 < usize <= BLOCK or csize <= 0 or o + 8 + csize > len(data) or data[o + 8] != 0x78:
            return None
        try:
            block = zlib.decompress(data[o + 8:o + 8 + csize])
        except zlib.error:
            return None
        if len(block) != usize:
            return None
        out.append(block)
        o += 8 + csize
    return b''.join(out)


class Stream:
    """A linear-load stream.

    data: the recorded bytes (transport removed). compressed: whether the transport was Epic's compressed file.
    url, fake_size, archive: the envelope's fields when present (archive: (trailer tuple, directory items)), else None.
    start: offset in data of the first package read; end: offset after the last recorded byte (before LINEAR_CLOSE).
    """

    def __init__(self, path):
        self.path = path
        raw = open(path, 'rb').read()
        inflated = _zlib_blocks(raw)
        self.compressed = inflated is not None
        self.data = inflated if self.compressed else raw
        self.url = self.fake_size = self.archive = None
        self.start = 0
        self.end = len(self.data)
        d = self.data
        if d[:4] != PACKAGE_TAG and len(d) > 32:
            fake, = struct.unpack_from('<i', d, 0)
            url, o = xumd.fstring(d, 4)
            trailer = xumd.parse_trailer(d[o:o + xumd.TRAILER])
            items, o = xumd.parse_directory(d, o + xumd.TRAILER)
            if trailer[1] != fake:
                raise xumd.UmdError('%s: the envelope says %d bytes, its archive trailer %d' % (path, fake, trailer[1]))
            self.fake_size, self.url, self.archive = fake, url, (trailer, items)
            self.start = o
            if d[-1] == LINEAR_CLOSE:
                self.end = len(d) - 1

    def items(self):
        return self.archive[1] if self.archive else []


def main(argv):
    if len(argv) == 2 and argv[0] == 'info':
        s = Stream(argv[1])
        print('file: %s' % s.path)
        print('transport: %s' % ('compressed blocks' if s.compressed else 'raw'))
        print('recorded bytes: %d' % len(s.data))
        if s.archive:
            (table, size, ver, crc), items = s.archive
            print('envelope: url=%s archive size=%d version=%d crc=%08x items=%d' % (s.url, size, ver, crc, len(items)))
        print('first package read at: %d, recording ends at: %d' % (s.start, s.end))
        return 0
    if len(argv) == 3 and argv[0] == 'dump':
        open(argv[2], 'wb').write(Stream(argv[1]).data)
        return 0
    print(__doc__.strip())
    return 2


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
