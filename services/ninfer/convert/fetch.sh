#!/bin/sh
# Inside the converter image: put every input of one recipe into /work (the conversion's Docker volume)
# and refuse to go on unless each matches its pinned sha256. Run by run.sh before the conversion.
# Usage: fetch.sh <artifact name>, reading /inputs/<name>.sources. Each line is
#   <sha256> <path under /work> <source>
# where <source> is one of:
#   https://...                       a download pinned by revision (resumed when a partial file exists)
#   inputs:<file>                     a file tracked beside the recipe in inputs/
#   patch:<base>,<donor>,<prefix>     <base> with every tensor named <prefix>* taken from <donor> (both
#                                     paths under /work, listed earlier), by patch_tensors.py
# A line whose file is already in place with its pinned sha256 is skipped, so a re-run only does what is
# missing. A file that does not match is deleted, never used. The base and donor of a patched file are
# needed only to make it: once the patched file is in place and verified, they are not fetched again,
# and they may be deleted from the volume to save its space.
set -eu

name="${1:?usage: fetch.sh <artifact name>}"
sources="/inputs/${name}.sources"
[ -f "$sources" ] || { echo "no inputs named $name under /inputs" >&2; exit 2; }

verified() {  # verified <sha256> <path under /work>
    [ -f "/work/$2" ] && echo "$1  /work/$2" | sha256sum -c --quiet - 2>/dev/null
}

# The bases and donors of patched files that are already in place.
no_longer_needed=""
for line in $(grep -v '^#' "$sources" | grep -v '^[[:space:]]*$' | awk '$3 ~ /^patch:/ { print $1 "|" $2 "|" $3 }'); do
    sha="${line%%|*}"; rest="${line#*|}"; path="${rest%%|*}"; spec="${rest#*|patch:}"
    if verified "$sha" "$path"; then
        no_longer_needed="$no_longer_needed $(echo "$spec" | cut -d, -f1) $(echo "$spec" | cut -d, -f2)"
    fi
done

grep -v '^#' "$sources" | grep -v '^[[:space:]]*$' | while read -r sha path source; do
    target="/work/$path"
    case " $no_longer_needed " in
        *" $path "*)
            echo "not needed $path (an input of a patched file already in place)"
            continue
            ;;
    esac
    if verified "$sha" "$path"; then
        echo "verified $path"
        continue
    fi
    mkdir -p "$(dirname "$target")"
    case "$source" in
        inputs:*)
            echo "copying $path"
            cp "/inputs/${source#inputs:}" "$target.part"
            ;;
        patch:*)
            spec="${source#patch:}"
            base="/work/$(echo "$spec" | cut -d, -f1)"
            donor="/work/$(echo "$spec" | cut -d, -f2)"
            prefix="$(echo "$spec" | cut -d, -f3)"
            echo "patching $path"
            python3 /usr/local/bin/patch_tensors.py "$base" "$donor" "$prefix" "$target.part"
            ;;
        https://*)
            echo "downloading $path"
            curl -fL --retry 10 --retry-delay 10 --retry-all-errors -C - -o "$target.part" "$source"
            ;;
        *)
            echo "unknown source for $path: $source" >&2
            exit 2
            ;;
    esac
    if ! echo "$sha  $target.part" | sha256sum -c --quiet -; then
        echo "checksum mismatch for $path (got $(sha256sum "$target.part" | cut -d' ' -f1)): the file was deleted" >&2
        rm -f "$target.part"
        exit 1
    fi
    mv "$target.part" "$target"
    echo "verified $path"
done
