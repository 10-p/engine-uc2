#!/usr/bin/env bash
# Build the canonical Unreal Championship asset tree from a game folder tools/cook.py made of the disc and its
# downloadable content (tools/README.md, "Unreal Championship").
#
#   tools/dev/mkassets-uc1.sh <cooked game folder> <asset tree>
#
# The tree is the cook's PC game folder: the packages in their own format (package version 119, licensee 30: the
# script packages byte for byte from the disc's module archive, the maps and their static mesh packages rebuilt
# from the linear-load streams), System/ (script packages, localisation, Build.ini, the disc's inis as
# DefaultXbox.ini and DefUserXbox.ini), KarmaData/, Help/ (boot pictures), the cooked sound and music, the cooked
# movies, and MANIFEST.sha256. Packages and System/ are real copies, never symlinks (the engine's package lookup
# does not follow them); the cooked sound, music and movies are hard links to the cook's outputs (re-cooking
# replaces them in both places). Existing files are left alone, so the script can be re-run; it never deletes.
#
# Not copied, on purpose: the cook's records (COOK.txt, .cook-files, .cook-logs/, MANIFEST.sha256 of the game folder),
# which describe the cook, not the game; Maps/xbox-packages.txt, Sounds/cook-report.txt and Movies/cook-report.txt
# are kept as the tree's records.
set -euo pipefail

src=${1:?usage: mkassets-uc1.sh <cooked game folder> <asset tree>}
dst=${2:?usage: mkassets-uc1.sh <cooked game folder> <asset tree>}
src=$(cd "$src" && pwd)
[ -f "$src/COOK.txt" ] || { echo "mkassets-uc1.sh: $src is not a game folder tools/cook.py made (no COOK.txt)" >&2; exit 2; }
mkdir -p "$dst"
dst=$(cd "$dst" && pwd)

copy() { # copy <relative dir> <glob>...   (non-recursive)
  local dir=$1; shift
  [ -d "$src/$dir" ] || return 0
  mkdir -p "$dst/$dir"
  local g f
  for g in "$@"; do
    for f in "$src/$dir"/$g; do
      [ -f "$f" ] || continue
      cp --update=none --preserve=timestamps "$f" "$dst/$dir/"
    done
  done
}
link() { # link <relative dir>   (recursive hard links)
  [ -d "$src/$1" ] || { echo "note: no $1 in $src (cooked without it)"; return 0; }
  mkdir -p "$dst/$(dirname "$1")"
  cp -al --update=none "$src/$1" "$dst/$(dirname "$1")/"
}

copy Maps '*.ut2' 'xbox-packages.txt'
copy Textures '*.utx'
copy StaticMeshes '*.usx'
copy Animations '*.ukx'
copy Sounds '*.uax'
copy System '*'
copy KarmaData '*.ka'
copy Help '*'
link Music
link Movies
# the cooked sound banks beside the .uax copies
if [ -d "$src/Sounds" ]; then
  for f in "$src"/Sounds/*.uc2wb "$src"/Sounds/*.ogp "$src"/Sounds/*.uc2cues "$src"/Sounds/cook-report.txt; do
    [ -f "$f" ] || continue
    [ -e "$dst/Sounds/$(basename "$f")" ] || ln "$f" "$dst/Sounds/"
  done
fi
chmod -R u+w "$dst"
( cd "$dst" && find . -type f ! -name MANIFEST.sha256 -print0 | LC_ALL=C sort -z | xargs -0 sha256sum > MANIFEST.sha256 )
echo "assets tree: $dst"
echo "files: $(wc -l < "$dst/MANIFEST.sha256")   size: $(du -sh "$dst" | cut -f1)"
