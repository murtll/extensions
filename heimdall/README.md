<!-- SPDX-License-Identifier: Apache-2.0 -->
<!-- Copyright The HeimdallOS Authors. -->

# HeimdallOS extension catalogue mirroring

`talosctl image talos-bundle <version>` fetches a catalogue image and reads two
tar entries from it, both at the tar root:

| entry               | content                                                              |
| ------------------- | -------------------------------------------------------------------- |
| `image-digests`     | one `<repo>:<tag>@sha256:<hex>` per line, in catalogue order          |
| `descriptions.yaml` | map keyed by the whole `image-digests` line -> `{author, description}` |

The keys of `descriptions.yaml` must match the `image-digests` lines byte for
byte; `talosctl` looks a description up by the exact reference string and
silently drops it on a miss.

This directory mirrors the extension images of `siderolabs/extensions` into
`ghcr.io/murtll/...` and publishes HeimdallOS catalogue images that list the
mirrors.

## Files

| path                      | purpose                                                                      |
| ------------------------- | ---------------------------------------------------------------------------- |
| `config.json`             | upstream repository and branch, pinned `PKGS`, registries, tag filters, backfill map |
| `custom.json`             | extensions HeimdallOS builds itself, added on top of the mirror               |
| `state/<upstream_tag>.json` | one record per mirrored upstream catalogue tag, written by `sync`           |
| `state/schema.json`       | JSON schema of a state document                                              |
| `Dockerfile`              | `FROM scratch` catalogue image; copies the staged files to the tar root       |
| `mirror.py`               | the CLI below                                                                |
| `install-tools.sh`        | fetches the pinned `crane` and `cosign` binaries and verifies their checksums |
| `test_mirror.py`          | offline unit tests                                                           |

### `config.json`

```json
{
  "upstream_repo": "siderolabs/extensions",
  "upstream_branch": "release-1.15",
  "expected_pkgs": "v1.15.0",
  "catalogue_image": "extensions",
  "source_registry": "ghcr.io",
  "source_owner": "siderolabs",
  "target_registry": "ghcr.io",
  "target_owner": "murtll",
  "exclude_tags_regex": "-[0-9]+-g[0-9a-f]+$",
  "backfill_tags": {"v1.15.0-heimdall.1": "v1.15.0-beta.1"}
}
```

`expected_pkgs` is the `PKGS ?=` line of the upstream branch `Makefile`. Sync
refuses to run against a catalogue built on a different kernel module base:
kernel modules must be signed with the HeimdallOS key, so a silent upstream
`PKGS` bump invalidates the mirror.

`exclude_tags_regex` drops long `git describe` dev tags (`v1.15.0-beta.1-7-gabc1234`),
which are build tags and not releases.

`backfill_tags` maps a HeimdallOS publication version to the upstream tag that
was mirrored for it.

### `custom.json`

```json
{
  "extensions": [
    {
      "name": "heimdall-agent",
      "image": "ghcr.io/murtll/heimdall-agent",
      "tag": "v0.1.0",
      "digest": "sha256:<64 hex characters>",
      "author": "HeimdallOS",
      "description": "HeimdallOS node agent"
    }
  ]
}
```

`custom.json` is empty by default. Every entry needs `name`, `image`, `tag` and
`digest`; `author` and `description` are optional. A custom entry replaces the
mirrored entry of the same name in the rendered catalogue, which is how a
HeimdallOS-built replacement takes over from a Sidero image.

## CLI

```console
python3 heimdall/mirror.py discover [--json|--latest]
python3 heimdall/mirror.py sync --upstream-tag v1.15.0-beta.1 [--dry-run] [--out-dir DIR]
python3 heimdall/mirror.py render --upstream-tag v1.15.0-beta.1 [--required-refs-file FILE] [--out DIR]
python3 heimdall/mirror.py sync-catalog --catalog catalog.yaml --state heimdall/state/v1.15.0-beta.1.json --since v1.15.0-heimdall.3
```

`discover` verifies `PKGS ?=` against `config.json` and prints the release tags of
the tracked branch with the ones already mirrored (`tracked`) and the ones still
to mirror (`missing`). `--latest` prints the newest mirrored upstream tag.

`sync` exports `image-digests` and `descriptions.yaml` from
`ghcr.io/siderolabs/extensions:<tag>`, then for every line:

1. `crane copy <src>@<digest> ghcr.io/<target_owner>/<repo>:<tag>` — whole
   multi-architecture index, never a single platform. The copy is skipped when
   the mirror already resolves to the source digest, and the mirror digest is
   asserted to equal the source digest afterwards.
2. `crane export` of the mirror, recording `kmod: true` when the image ships
   `usr/lib/modules` or `lib/modules`. Nothing is filtered by that flag.
3. `cosign sign --yes <target>@<digest>` when `cosign verify` does not already
   accept the mirror. cosign v2/v3 store signatures as registry referrers, so the
   probe is a verify against the GitHub Actions OIDC issuer and the mirror
   workflow identity; override them with `COSIGN_VERIFY_ISSUER` and
   `COSIGN_VERIFY_IDENTITY_RE` when signing identity changes.

`sync` rewrites `image-digests` and `descriptions.yaml` together into
`--out-dir` (default `_out/<upstream_tag>`) and writes
`state/<upstream_tag>.json`. The state file is only rewritten when its content
changes, so a daily run is a no-op.

`render` merges the state of `--upstream-tag` with `custom.json`, asserts every
line of `--required-refs-file` is present, and writes the staging directory
consumed by the `Dockerfile` (default `_out/catalogue`). A required reference
matches on its `sha256:` digest, not on the literal string: a recipe built
against `ghcr.io/siderolabs/...` is satisfied by the mirrored
`ghcr.io/murtll/...` reference of the same digest, and `render` prints a notice
naming the published reference. Only a missing digest fails.

`sync-catalog` moves the extension names an existing `image-builder`
`recipe/catalog/catalog.yaml` already lists onto the mirrored digests:
append-only — the active `images` item gets `until: <since>` and a new
`- since: <since> / image: <ref>` item is appended. Entries that cover released
versions are never rewritten, names the catalog does not list are ignored, and a
catalog whose data block contains comments is refused rather than reformatted.

All commands fail closed with exit code 2 and a message on stderr.

## Workflows

| workflow                         | purpose                                                                       |
| -------------------------------- | ----------------------------------------------------------------------------- |
| `.github/workflows/heimdall-mirror.yaml` | daily mirror, opens a PR on state changes, reports new packages needing public visibility |
| `.github/workflows/heimdall-publish-catalogue.yaml` | mirrors the upstream tag, renders a catalogue for a publication version, builds and signs the image |

Testing:

```console
python3 -m unittest discover -v -s heimdall
```
