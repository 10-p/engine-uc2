#!/usr/bin/env python3
"""uc1-mipcheck.py: the textures of an Unreal Championship game folder's maps whose mips hold another package's
texture data. Standard library only.

  tools/dev/uc1-mipcheck.py <game folder or asset tree> [<Map>...]

A map's textures are rebuilt from its linear-load stream (cook-lin-packages.py), where the mips the Xbox read after
the level loaded are arrays of a few equal lengths: one placed on the wrong texture is the bytes of a texture the Xbox
read then, often one of a texture package (a static mesh's light map holding another texture's DXT5 mips draws as
coloured stripes). For every Texture and Cubemap of Maps/*.ut2 (or the maps named), each mip of 256 bytes or more
whose bytes are not one repeated pattern is searched for, whole, in the folder's other packages (Textures/,
StaticMeshes/, Animations/, System/) and the other maps. One line per texture found:
  <map> <texture path> <width>x<height> mip <n> (<bytes> bytes) is in <package>[, ...]
Exit status 1 when a texture is found, 0 when none.
"""

import glob
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))

import ue2fmt  # noqa: E402
import ue2lin  # noqa: E402
import uc2xpkg  # noqa: E402


def main():
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    root = sys.argv[1]
    maps = sorted(glob.glob(os.path.join(root, 'Maps', '*.ut2')))
    if len(sys.argv) > 2:
        want = {m.lower() for m in sys.argv[2:]}
        maps = [m for m in maps if os.path.splitext(os.path.basename(m))[0].lower() in want]
    others = {}
    for folder in ('Textures', 'StaticMeshes', 'Animations', 'System'):
        for p in sorted(glob.glob(os.path.join(root, folder, '*.u*'))):
            with open(p, 'rb') as f:
                others[os.path.basename(p)] = f.read()
    for p in sorted(glob.glob(os.path.join(root, 'Maps', '*.ut2'))):
        with open(p, 'rb') as f:
            others[os.path.basename(p)] = f.read()
    found = 0
    for m in maps:
        name = os.path.basename(m)
        pkg = uc2xpkg.Package.load(m)
        for i, e in enumerate(pkg.exports):
            if pkg.export_class(i) not in ue2lin.TEXTURES:
                continue
            head = ue2fmt.tags_end(pkg, e.data, e.flags)
            try:
                mips = ue2lin.texture_mips(e.data, head)
            except ue2fmt.FormatError:
                continue
            for k, (pixels, sizes) in enumerate(mips):
                if len(pixels) < 256 or len(set(pixels[:4096])) < 24:
                    continue
                hits = [n for n, b in others.items() if n != name and b.find(pixels) >= 0]
                if hits:
                    w, h = int.from_bytes(sizes[0:4], 'little'), int.from_bytes(sizes[4:8], 'little')
                    print('%s %s %dx%d mip %d (%d bytes) is in %s' % (name, pkg.export_path(i), w, h, k, len(pixels),
                                                                     ', '.join(hits)))
                    found += 1
                    break
    sys.exit(1 if found else 0)


if __name__ == '__main__':
    main()
