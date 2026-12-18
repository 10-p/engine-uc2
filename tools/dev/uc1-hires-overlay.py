#!/usr/bin/env python3
"""uc1-hires-overlay.py: restore the top mips Unreal Championship's disc stripped from its textures, from Unreal
Tournament 2003's PC packages, where the mips both have are the same bytes. Standard library only.

  tools/dev/uc1-hires-overlay.py --uc1 <game folder or asset tree> --ut2003 <UT2003 folder> --out <sidecar>

For every Textures/*.utx of the UC1 folder with a package of the same name in UT2003's Textures/: each Texture or
Cubemap whose leading mips are empty on the disc (a mip with no data) and whose other mips are, mip for mip, the same
size and bytes as UT2003's texture of the same path gets UT2003's data for the empty ones. A package with at least
one such texture is written to <sidecar>/Textures/ in Unreal Championship's own format (package version 119,
licensee 30), with every lazy array's SeekPos rewritten (those of every export, textures of any class included);
nothing else of the package changes. The sidecar holds only those packages, a report (hires-report.txt) and
MANIFEST.sha256; the canonical tree stays as the disc made it.
"""

import argparse
import hashlib
import os
import struct
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))

import ue2fmt     # noqa: E402
import ue2lin     # noqa: E402
import uc2xpkg    # noqa: E402
from ue2fmt import FormatError, Reader, pack_index  # noqa: E402

TEXTURES = ('Texture', 'Cubemap')


def mips(pkg, e):
    """(tags end, [(data or None when empty, USize, VSize, UBits, VBits)]) of a texture export read whole."""
    data = e.data
    head = ue2fmt.tags_end(pkg, data, e.flags)
    r = Reader(data, head)
    out = []
    for _ in range(r.index()):
        r.i32()
        n = r.index()
        pixels = r.take(n)
        u, v = r.i32(), r.i32()
        ub, vb = r.u8(), r.u8()
        out.append((pixels if n else None, u, v, ub, vb))
    if r.p != len(data):
        raise FormatError('texture data does not end after its mips')
    return head, out


def rebuild(data, head, mip_list):
    """A texture's data with these mips: its tags, then each mip with a SeekPos relative to the export (made
    absolute by uc2xpkg.Package.write). Returns (data, lazy field positions)."""
    out = bytearray(data[:head])
    out += pack_index(len(mip_list))
    lazy = []
    for pixels, u, v, ub, vb in mip_list:
        at = len(out)
        lazy.append(at)
        body = pack_index(len(pixels or b'')) + (pixels or b'')
        out += struct.pack('<i', at + 4 + len(body)) + body
        out += struct.pack('<iiBB', u, v, ub, vb)
    return bytes(out), lazy


def find(folder, name):
    for f in os.listdir(folder) if os.path.isdir(folder) else ():
        if f.lower() == name.lower():
            return os.path.join(folder, f)
    return None


def overlay(uc1_path, ut_path, report):
    """The UC1 package with the restorable mips filled in, or None when none is."""
    pkg = uc2xpkg.Package.load(uc1_path)
    ref = uc2xpkg.Package.load(ut_path)
    by_path = {(ref.export_path(i).lower(), ref.export_class(i)): e for i, e in enumerate(ref.exports)
               if ref.export_class(i) in TEXTURES and e.size}
    restored = 0
    for i, e in enumerate(pkg.exports):
        cls = pkg.export_class(i)
        if cls not in TEXTURES or not e.size:
            continue
        name = pkg.export_path(i)
        other = by_path.get((name.lower(), cls))
        if other is None:
            continue
        try:
            head, mine = mips(pkg, e)
            _, theirs = mips(ref, other)
        except FormatError as ex:
            report.append('%s %s: not read (%s)' % (os.path.basename(uc1_path), name, ex))
            continue
        empty = 0
        while empty < len(mine) and mine[empty][0] is None:
            empty += 1
        if not empty or empty == len(mine):
            continue
        if len(theirs) != len(mine) or any(a[1:] != b[1:] for a, b in zip(mine, theirs)):
            report.append('%s %s: mip sizes differ from UT2003\'s, kept' % (os.path.basename(uc1_path), name))
            continue
        if any(a[0] != b[0] for a, b in zip(mine[empty:], theirs[empty:])):
            report.append('%s %s: its mips are not UT2003\'s bytes, kept' % (os.path.basename(uc1_path), name))
            continue
        if any(b[0] is None for b in theirs[:empty]):
            continue
        e.data, e.lazy = rebuild(e.data, head, theirs[:empty] + mine[empty:])
        restored += 1
        report.append('%s %s: %d top mips restored (%dx%d)' % (os.path.basename(uc1_path), name, empty,
                                                               theirs[0][1], theirs[0][2]))
    if not restored:
        return None, 0
    # every other export keeps its bytes; the lazy arrays of the others (textures of every texture class, light
    # maps) get their SeekPos rewritten as well
    for i, e in enumerate(pkg.exports):
        if not e.size or e.lazy:
            continue
        if pkg.export_class(i) in TEXTURES:
            head, mine = mips(pkg, e)
            e.data, e.lazy = rebuild(e.data, head, mine)
        else:
            e.data, e.lazy = ue2lin.lazy_bytes(e.data, e.offset)
    return pkg, restored


def sha256(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for block in iter(lambda: f.read(1 << 20), b''):
            h.update(block)
    return h.hexdigest()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--uc1', required=True)
    ap.add_argument('--ut2003', required=True)
    ap.add_argument('--out', required=True)
    a = ap.parse_args()
    src = os.path.join(a.uc1, 'Textures')
    ut = os.path.join(a.ut2003, 'Textures')
    report = []
    total = written = 0
    for f in sorted(os.listdir(src)):
        if not f.lower().endswith('.utx'):
            continue
        other = find(ut, f)
        if other is None:
            continue
        pkg, restored = overlay(os.path.join(src, f), other, report)
        if pkg is None:
            continue
        dst = os.path.join(a.out, 'Textures', f)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        pkg.write(dst + '.part')
        os.replace(dst + '.part', dst)
        total += restored
        written += 1
        print('%s: %d textures restored' % (f, restored), flush=True)
    os.makedirs(a.out, exist_ok=True)
    with open(os.path.join(a.out, 'hires-report.txt'), 'w', newline='\n') as fh:
        fh.write('%d textures restored in %d packages\n' % (total, written))
        fh.write('\n'.join(report) + '\n')
    files = []
    for dirpath, _, names in os.walk(a.out):
        for n in names:
            if n != 'MANIFEST.sha256':
                files.append(os.path.relpath(os.path.join(dirpath, n), a.out).replace(os.sep, '/'))
    with open(os.path.join(a.out, 'MANIFEST.sha256'), 'w', newline='\n') as fh:
        for rel in sorted(files):
            fh.write('%s  ./%s\n' % (sha256(os.path.join(a.out, rel)), rel))
    print('%d textures restored in %d packages: %s' % (total, written, a.out))


if __name__ == '__main__':
    main()
