#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright The HeimdallOS Authors.
"""Unit tests for heimdall/mirror.py, run offline: `python3 -m unittest discover -s heimdall`."""

from __future__ import annotations

import contextlib
import io
import json
import os
import pathlib
import subprocess
import tarfile
import tempfile
import unittest
from unittest import mock

import mirror


def digest(character: str) -> str:
    """Deterministic 64 hex character digest for fixtures."""
    return "sha256:" + character * 64


AMD_UCODE = f"ghcr.io/siderolabs/amd-ucode:v1.15.0-beta.1@{digest('a')}"
ISCSI_TOOLS = f"ghcr.io/siderolabs/iscsi-tools:v0.2.0@{digest('b')}"
NFS_UTILS = f"ghcr.io/siderolabs/nfs-utils:v0.1.1@{digest('c')}"
UPSTREAM_TAG = "v1.15.0-beta.1"
CATALOGUE_REF = f"ghcr.io/siderolabs/extensions:{UPSTREAM_TAG}"

# exactly what `yq` writes from the upstream Makefile: plain keys that contain
# colons and a literal block scalar for a multi-line description
UPSTREAM_DESCRIPTIONS = f'''{AMD_UCODE}:
  author: Sidero Labs
  description: |
    AMD CPU microcode updates.
    Split across two lines.
{ISCSI_TOOLS}:
  author: Sidero Labs
  description: "iSCSI tools: initiator and target"
'''
AMD_UCODE_DESCRIPTION = "AMD CPU microcode updates.\nSplit across two lines.\n"


def make_catalogue(description_yaml: str, *references: str) -> dict[str, bytes]:
    """Build the tar entries a catalogue image carries."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for name, payload in (
            (mirror.IMAGE_DIGESTS, "".join(f"{ref}\n" for ref in references).encode()),
            (mirror.DESCRIPTIONS, description_yaml.encode()),
        ):
            info = tarfile.TarInfo(name)
            info.size = len(payload)
            archive.addfile(info, io.BytesIO(payload))
    with tarfile.open(fileobj=io.BytesIO(buffer.getvalue()), mode="r:") as archive:
        return {
            mirror.IMAGE_DIGESTS: archive.extractfile(mirror.IMAGE_DIGESTS).read(),
            mirror.DESCRIPTIONS: archive.extractfile(mirror.DESCRIPTIONS).read(),
        }


class FakeTools:
    """In-memory replacement for crane/cosign that records every call."""

    def __init__(self, catalogue=None, existing=None, signatures=None, kmod=None, copy_digest=None):
        self.catalogue = catalogue or {}
        self.registry = dict(existing or {})
        self.signatures = set(signatures or ())
        self.kmod = set(kmod or ())
        self.copy_digest = copy_digest
        self.calls: list[tuple[str, ...]] = []

    def export(self, reference):
        self.calls.append(("export", reference))
        if reference not in self.catalogue:
            raise mirror.MirrorError(f"{reference} has no catalogue")
        return self.catalogue[reference]

    def digest(self, reference):
        self.calls.append(("digest", reference))
        return self.registry.get(reference)

    def copy(self, source, destination):
        self.calls.append(("copy", source, destination))
        self.registry[destination] = self.copy_digest or source.rsplit("@", 1)[1]

    def sign(self, reference):
        self.calls.append(("sign", reference))
        self.signatures.add(reference)

    def signed(self, reference):
        self.calls.append(("signed", reference))
        return reference in self.signatures

    def has_kernel_modules(self, reference):
        self.calls.append(("has_kernel_modules", reference))
        return reference in self.kmod


class FakeFetcher:
    def __init__(self, makefile_text, tags):
        self.makefile_text = makefile_text
        self.tag_list = tags

    def makefile(self, repository, branch):
        return self.makefile_text

    def tags(self, repository):
        return list(self.tag_list)


MAKEFILE = """\
KRES_IMAGE ?= ghcr.io/siderolabs/kres:latest
PKGS ?= v1.15.0
PKGS_PREFIX ?= ghcr.io/siderolabs
"""

CATALOG = f"""\
# SPDX-License-Identifier: Apache-2.0
# Copyright The HeimdallOS Authors.
#
# Never change an entry that covers a released version.
extensions:
  - name: iscsi-tools
    description: iSCSI initiator daemon and tools, for storage such as Longhorn and OpenEBS.
    images:
      - since: v1.15.0-0
        image: {ISCSI_TOOLS}
  - name: util-linux-tools
    description: Tools from util-linux, such as fstrim.
    images:
      - since: v1.15.0-0
        image: ghcr.io/siderolabs/util-linux-tools:v1.6.8@{digest('d')}
  - name: nfs-utils
    description: NFS client tools.
    images:
      - since: v1.15.0-0
        image: ghcr.io/murtll/nfs-utils:v0.1.1@{digest('c')}
overlays:
  - name: rpi_generic
    description: Raspberry Pi 4 and earlier boards.
    arch: arm64
    images:
      - since: v1.15.0-0
        image: ghcr.io/siderolabs/sbc-raspberrypi:v0.3.0@{digest('e')}
"""


class TempDirTest(unittest.TestCase):
    """Base class giving every test a scratch directory."""

    def setUp(self):
        self._tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tempdir.cleanup)
        self.tmp = pathlib.Path(self._tempdir.name)

    def write_state(self, images, upstream_tag=UPSTREAM_TAG):
        state = {
            "schema_version": mirror.STATE_SCHEMA_VERSION,
            "upstream_tag": upstream_tag,
            "catalogue": mirror.catalogue_ref(mirror.load_config(), upstream_tag),
            "pkgs": "v1.15.0",
            "generated_at": "2026-01-01T00:00:00Z",
            "images": images,
        }
        path = self.tmp / f"{upstream_tag}.json"
        path.write_text(json.dumps(state), encoding="utf-8")
        return path


class ConfigTest(TempDirTest):
    def test_repository_config_is_valid(self):
        config = mirror.load_config()
        self.assertEqual(config["upstream_repo"], "siderolabs/extensions")
        self.assertEqual(config["upstream_branch"], "release-1.15")
        self.assertEqual(config["expected_pkgs"], "v1.15.0")
        self.assertEqual(config["target_owner"], "murtll")
        self.assertEqual(
            config["backfill_tags"],
            {
                "v1.15.0-heimdall.1": "v1.15.0-beta.1",
                "v1.15.0-heimdall.2": "v1.15.0-beta.1",
                "v1.15.0-edge.20261215": "v1.15.0-beta.1",
            },
        )
        self.assertEqual(mirror.catalogue_ref(config, UPSTREAM_TAG), CATALOGUE_REF)

    def test_missing_key_fails_closed(self):
        path = self.tmp / "config.json"
        path.write_text(json.dumps({"upstream_repo": "siderolabs/extensions"}), encoding="utf-8")
        with self.assertRaises(mirror.MirrorError) as caught:
            mirror.load_config(path)
        self.assertIn("missing", str(caught.exception))

    def test_custom_default_is_empty(self):
        custom = mirror.load_custom()
        self.assertEqual(custom, {"extensions": []})


class TagTest(unittest.TestCase):
    def test_filter_tags_keeps_the_tracked_branch(self):
        config = mirror.load_config()
        tags = [
            "v1.15.0-alpha.0",
            "v1.15.0-beta.1",
            "v1.15.0-beta.10",
            "v1.15.0-rc.0",
            "v1.15.0-alpha.0-12-gdeadbeef",
            "v1.15.1",
            "v1.14.9",
            "v1.16.0-alpha.0",
            "not-a-tag",
        ]
        self.assertEqual(
            mirror.filter_tags(tags, config),
            [
                "v1.15.0-alpha.0",
                "v1.15.0-beta.1",
                "v1.15.0-beta.10",
                "v1.15.0-rc.0",
                "v1.15.1",
            ],
        )

    def test_prerelease_ordering(self):
        ordered = sorted(
            ["v1.15.0", "v1.15.0-rc.1", "v1.15.0-beta.2", "v1.15.0-beta.10", "v1.15.1"],
            key=mirror.tag_sort_key,
        )
        self.assertEqual(
            ordered,
            ["v1.15.0-beta.2", "v1.15.0-beta.10", "v1.15.0-rc.1", "v1.15.0", "v1.15.1"],
        )

    def test_validate_catalogue_tag_rejects_dev_tags(self):
        with self.assertRaises(mirror.MirrorError):
            mirror.validate_catalogue_tag("v1.15.0-beta.1-4-gabc1234")


class PkgsTest(unittest.TestCase):
    def test_parse_pkgs(self):
        self.assertEqual(mirror.parse_pkgs(MAKEFILE), "v1.15.0")

    def test_verify_pkgs_accepts_the_pinned_version(self):
        self.assertEqual(mirror.verify_pkgs(MAKEFILE, "v1.15.0"), "v1.15.0")

    def test_verify_pkgs_fails_closed_on_a_bump(self):
        bumped = MAKEFILE.replace("PKGS ?= v1.15.0", "PKGS ?= v1.16.0-alpha.0")
        with self.assertRaises(mirror.MirrorError) as caught:
            mirror.verify_pkgs(bumped, "v1.15.0")
        self.assertIn("v1.16.0-alpha.0", str(caught.exception))

    def test_missing_pkgs_line_fails_closed(self):
        with self.assertRaises(mirror.MirrorError):
            mirror.parse_pkgs("all:\n\techo hi\n")


class ReferenceTest(unittest.TestCase):
    def test_retarget_keeps_tag_and_digest(self):
        config = mirror.load_config()
        self.assertEqual(
            mirror.retarget(ISCSI_TOOLS, config),
            f"ghcr.io/murtll/iscsi-tools:v0.2.0@{digest('b')}",
        )

    def test_retarget_rejects_a_foreign_owner(self):
        config = mirror.load_config()
        with self.assertRaises(mirror.MirrorError):
            mirror.retarget(f"ghcr.io/someone/iscsi-tools:v0.2.0@{digest('b')}", config)

    def test_parse_image_digests_rejects_malformed_lines(self):
        with self.assertRaises(mirror.MirrorError):
            mirror.parse_image_digests("ghcr.io/siderolabs/amd-ucode:v1.15.0\n")

    def test_parse_image_digests_rejects_empty(self):
        with self.assertRaises(mirror.MirrorError):
            mirror.parse_image_digests("\n\n")


class DescriptionsTest(unittest.TestCase):
    def test_parse_upstream_yaml(self):
        entries = mirror.parse_descriptions(UPSTREAM_DESCRIPTIONS)
        self.assertEqual(entries[AMD_UCODE]["author"], "Sidero Labs")
        self.assertEqual(entries[ISCSI_TOOLS]["description"], "iSCSI tools: initiator and target")

    def test_round_trip_keeps_keys_verbatim(self):
        entries = mirror.parse_descriptions(UPSTREAM_DESCRIPTIONS)
        text = mirror.format_descriptions(list(entries.items()))
        self.assertEqual(list(mirror.parse_descriptions(text)), [AMD_UCODE, ISCSI_TOOLS])
        reparsed = mirror.parse_descriptions(text)
        self.assertEqual(reparsed[ISCSI_TOOLS]["description"], "iSCSI tools: initiator and target")

    def test_parse_unquoted_yq_keys_and_literal_blocks(self):
        entries = mirror.parse_descriptions(UPSTREAM_DESCRIPTIONS)
        self.assertEqual(list(entries), [AMD_UCODE, ISCSI_TOOLS])
        self.assertEqual(entries[AMD_UCODE]["author"], "Sidero Labs")
        self.assertEqual(entries[AMD_UCODE]["description"], AMD_UCODE_DESCRIPTION)
        self.assertEqual(entries[ISCSI_TOOLS]["description"], "iSCSI tools: initiator and target")

    def test_literal_block_keeps_the_trailing_newline(self):
        # what `yq` emits for a single-line `description: |` template field
        text = f"{AMD_UCODE}:\n  author: Gluo NV\n  description: |\n    single line\n"
        self.assertEqual(mirror.parse_descriptions(text)[AMD_UCODE]["description"], "single line\n")

    def test_parse_block_scalar_chomping_and_folding(self):
        text = (
            f"{AMD_UCODE}:\n"
            "  author: Sidero Labs\n"
            "  description: |-\n"
            "    stripped trailing newline\n"
            f"{ISCSI_TOOLS}:\n"
            "  author: Sidero Labs\n"
            "  description: >-\n"
            "    folded into\n"
            "    one line\n"
        )
        entries = mirror.parse_descriptions(text)
        self.assertEqual(entries[AMD_UCODE]["description"], "stripped trailing newline")
        self.assertEqual(entries[ISCSI_TOOLS]["description"], "folded into one line")

    def test_yq_format_round_trips_through_the_emitter(self):
        entries = mirror.parse_descriptions(UPSTREAM_DESCRIPTIONS)
        rendered = mirror.format_descriptions(list(entries.items()))
        self.assertEqual(mirror.parse_descriptions(rendered), entries)
        mirror.verify_catalogue([AMD_UCODE, ISCSI_TOOLS], rendered)

    def test_parse_rejects_unknown_content(self):
        with self.assertRaises(mirror.MirrorError):
            mirror.parse_descriptions(f"{AMD_UCODE}:\n  owner: Sidero Labs\n")
        with self.assertRaises(mirror.MirrorError):
            mirror.parse_descriptions(f"{AMD_UCODE}:\n  author: {{a: b}}\n")

    def test_verify_catalogue_detects_key_drift(self):
        text = mirror.format_descriptions([(AMD_UCODE, {"author": "a", "description": "d"})])
        mirror.verify_catalogue([AMD_UCODE], text)
        with self.assertRaises(mirror.MirrorError):
            mirror.verify_catalogue([AMD_UCODE, ISCSI_TOOLS], text)


class SyncTest(TempDirTest):
    def catalogue(self, references=(AMD_UCODE, ISCSI_TOOLS), descriptions=UPSTREAM_DESCRIPTIONS):
        return {CATALOGUE_REF: make_catalogue(descriptions, *references)}

    def test_sync_mirrors_whole_indexes_and_keeps_keys_in_lockstep(self):
        tools = FakeTools(catalogue=self.catalogue(), kmod={f"ghcr.io/murtll/iscsi-tools:v0.2.0@{digest('b')}"})
        out = self.tmp / "out"
        summary = mirror.sync(
            mirror.load_config(),
            UPSTREAM_TAG,
            tools,
            state_dir=self.tmp / "state",
            out_dir=out,
        )

        copies = [call for call in tools.calls if call[0] == "copy"]
        self.assertEqual(
            copies,
            [
                ("copy", AMD_UCODE, "ghcr.io/murtll/amd-ucode:v1.15.0-beta.1"),
                ("copy", ISCSI_TOOLS, "ghcr.io/murtll/iscsi-tools:v0.2.0"),
            ],
        )
        for call in copies:
            self.assertNotIn("--platform", call)

        references = (out / mirror.IMAGE_DIGESTS).read_text(encoding="utf-8").splitlines()
        self.assertEqual(
            references,
            [
                f"ghcr.io/murtll/amd-ucode:v1.15.0-beta.1@{digest('a')}",
                f"ghcr.io/murtll/iscsi-tools:v0.2.0@{digest('b')}",
            ],
        )
        descriptions = mirror.parse_descriptions((out / mirror.DESCRIPTIONS).read_text(encoding="utf-8"))
        self.assertEqual(list(descriptions), references)
        self.assertEqual(descriptions[references[0]]["description"], AMD_UCODE_DESCRIPTION)
        self.assertEqual(descriptions[references[1]]["description"], "iSCSI tools: initiator and target")

        state = json.loads((self.tmp / "state" / f"{UPSTREAM_TAG}.json").read_text(encoding="utf-8"))
        loaded = mirror.load_state(self.tmp / "state" / f"{UPSTREAM_TAG}.json")
        self.assertEqual(state["upstream_tag"], UPSTREAM_TAG)
        self.assertEqual(state["pkgs"], "v1.15.0")
        self.assertEqual([entry["kmod"] for entry in loaded["images"]], [False, True])
        self.assertEqual(summary["copied"], 2)

    def test_sync_signs_unsigned_mirrors_only(self):
        tools = FakeTools(catalogue=self.catalogue())
        mirror.sync(mirror.load_config(), UPSTREAM_TAG, tools, state_dir=self.tmp / "state", out_dir=self.tmp / "out")
        signed = [call[1] for call in tools.calls if call[0] == "sign"]
        self.assertEqual(
            signed,
            [
                f"ghcr.io/murtll/amd-ucode:v1.15.0-beta.1@{digest('a')}",
                f"ghcr.io/murtll/iscsi-tools:v0.2.0@{digest('b')}",
            ],
        )

    def test_sync_is_idempotent(self):
        state_dir = self.tmp / "state"
        first_tools = FakeTools(catalogue=self.catalogue())
        mirror.sync(mirror.load_config(), UPSTREAM_TAG, first_tools, state_dir=state_dir, out_dir=self.tmp / "out")
        first_state = (state_dir / f"{UPSTREAM_TAG}.json").read_text(encoding="utf-8")

        second_tools = FakeTools(
            catalogue=self.catalogue(),
            existing=dict(first_tools.registry),
            signatures=set(first_tools.signatures),
        )
        summary = mirror.sync(
            mirror.load_config(), UPSTREAM_TAG, second_tools, state_dir=state_dir, out_dir=self.tmp / "out2"
        )
        self.assertEqual(summary["copied"], 0)
        self.assertFalse([call for call in second_tools.calls if call[0] in ("copy", "sign")])
        self.assertFalse(summary["changed"])
        self.assertEqual((state_dir / f"{UPSTREAM_TAG}.json").read_text(encoding="utf-8"), first_state)
        self.assertFalse([call for call in second_tools.calls if call[0] == "has_kernel_modules"])

    def test_sync_dry_run_mutates_nothing(self):
        tools = FakeTools(catalogue=self.catalogue())
        state_dir = self.tmp / "state"
        summary = mirror.sync(
            mirror.load_config(),
            UPSTREAM_TAG,
            tools,
            state_dir=state_dir,
            out_dir=self.tmp / "out",
            dry_run=True,
            log=lambda *_args, **_kwargs: None,
        )
        self.assertEqual(summary["copied"], 2)
        self.assertFalse([call for call in tools.calls if call[0] in ("copy", "sign")])
        self.assertFalse(state_dir.exists())
        self.assertFalse((self.tmp / "out").exists())

    def test_sync_fails_when_the_mirror_digest_differs(self):
        tools = FakeTools(catalogue=self.catalogue(), copy_digest=digest("f"))
        with self.assertRaises(mirror.MirrorError) as caught:
            mirror.sync(
                mirror.load_config(), UPSTREAM_TAG, tools, state_dir=self.tmp / "state", out_dir=self.tmp / "out"
            )
        self.assertIn("digest mismatch", str(caught.exception))


class RenderTest(TempDirTest):
    def state_images(self):
        return [
            {
                "name": "amd-ucode",
                "source": AMD_UCODE,
                "target": f"ghcr.io/murtll/amd-ucode:v1.15.0-beta.1@{digest('a')}",
                "digest": digest("a"),
                "author": "Sidero Labs",
                "description": "AMD CPU microcode updates",
                "kmod": False,
            },
            {
                "name": "iscsi-tools",
                "source": ISCSI_TOOLS,
                "target": f"ghcr.io/murtll/iscsi-tools:v0.2.0@{digest('b')}",
                "digest": digest("b"),
                "author": "Sidero Labs",
                "description": "iSCSI tools",
                "kmod": False,
            },
        ]

    def test_render_merges_custom_overrides_and_additions(self):
        state_path = self.write_state(self.state_images())
        custom_path = self.tmp / "custom.json"
        custom_path.write_text(
            json.dumps(
                {
                    "extensions": [
                        {
                            "name": "iscsi-tools",
                            "image": "ghcr.io/murtll/iscsi-tools",
                            "tag": "v0.3.0",
                            "digest": digest("9"),
                            "author": "HeimdallOS",
                            "description": "Rebuilt iSCSI tools",
                        },
                        {
                            "name": "heimdall-agent",
                            "image": "ghcr.io/murtll/heimdall-agent",
                            "tag": "v0.1.0",
                            "digest": digest("8"),
                            "author": "HeimdallOS",
                            "description": "HeimdallOS node agent",
                        },
                    ]
                }
            ),
            encoding="utf-8",
        )
        out = self.tmp / "stage"
        exit_code = mirror.main(
            [
                "render",
                "--state-dir",
                str(self.tmp),
                "--custom",
                str(custom_path),
                "--out",
                str(out),
                "--upstream-tag",
                UPSTREAM_TAG,
            ],
            tools=FakeTools(),
            fetcher=FakeFetcher(MAKEFILE, [UPSTREAM_TAG]),
        )
        self.assertEqual(exit_code, 0)
        references = (out / mirror.IMAGE_DIGESTS).read_text(encoding="utf-8").splitlines()
        self.assertEqual(
            references,
            [
                f"ghcr.io/murtll/amd-ucode:v1.15.0-beta.1@{digest('a')}",
                f"ghcr.io/murtll/iscsi-tools:v0.3.0@{digest('9')}",
                f"ghcr.io/murtll/heimdall-agent:v0.1.0@{digest('8')}",
            ],
        )
        descriptions = mirror.parse_descriptions((out / mirror.DESCRIPTIONS).read_text(encoding="utf-8"))
        self.assertEqual(list(descriptions), references)
        self.assertEqual(descriptions[references[1]]["author"], "HeimdallOS")
        self.assertTrue(state_path.exists())

    def test_render_accepts_present_required_refs(self):
        self.write_state(self.state_images())
        required = self.tmp / "required.txt"
        required.write_text(
            f"ghcr.io/murtll/iscsi-tools:v0.2.0@{digest('b')}\n", encoding="utf-8"
        )
        exit_code = mirror.main(
            [
                "render",
                "--state-dir",
                str(self.tmp),
                "--out",
                str(self.tmp / "stage"),
                "--upstream-tag",
                UPSTREAM_TAG,
                "--required-refs-file",
                str(required),
            ],
            tools=FakeTools(),
            fetcher=FakeFetcher(MAKEFILE, [UPSTREAM_TAG]),
        )
        self.assertEqual(exit_code, 0)

    def test_render_accepts_required_refs_rewritten_to_the_mirror(self):
        self.write_state(self.state_images())
        required = self.tmp / "required.txt"
        # an imager built against the recipe module names the upstream reference
        required.write_text(f"ghcr.io/siderolabs/iscsi-tools:v0.2.0@{digest('b')}\n", encoding="utf-8")
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            exit_code = mirror.main(
                [
                    "render",
                    "--state-dir",
                    str(self.tmp),
                    "--out",
                    str(self.tmp / "stage"),
                    "--upstream-tag",
                    UPSTREAM_TAG,
                    "--required-refs-file",
                    str(required),
                ],
                tools=FakeTools(),
                fetcher=FakeFetcher(MAKEFILE, [UPSTREAM_TAG]),
            )
        self.assertEqual(exit_code, 0)
        self.assertIn("notice: required ghcr.io/siderolabs/iscsi-tools:v0.2.0", stderr.getvalue())
        self.assertIn(f"ghcr.io/murtll/iscsi-tools:v0.2.0@{digest('b')}", stderr.getvalue())

    def test_render_accepts_a_required_digest_under_another_tag(self):
        self.write_state(self.state_images())
        required = self.tmp / "required.txt"
        required.write_text(f"ghcr.io/siderolabs/iscsi-tools:v9.9.9@{digest('b')}\n", encoding="utf-8")
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            exit_code = mirror.main(
                [
                    "render",
                    "--state-dir",
                    str(self.tmp),
                    "--out",
                    str(self.tmp / "stage"),
                    "--upstream-tag",
                    UPSTREAM_TAG,
                    "--required-refs-file",
                    str(required),
                ],
                tools=FakeTools(),
                fetcher=FakeFetcher(MAKEFILE, [UPSTREAM_TAG]),
            )
        self.assertEqual(exit_code, 0)
        self.assertIn("notice: required ghcr.io/siderolabs/iscsi-tools:v9.9.9", stderr.getvalue())

    def test_render_rejects_required_refs_with_another_digest(self):
        self.write_state(self.state_images())
        required = self.tmp / "required.txt"
        required.write_text(f"ghcr.io/siderolabs/iscsi-tools:v0.2.0@{digest('0')}\n", encoding="utf-8")
        exit_code = mirror.main(
            [
                "render",
                "--state-dir",
                str(self.tmp),
                "--out",
                str(self.tmp / "stage"),
                "--upstream-tag",
                UPSTREAM_TAG,
                "--required-refs-file",
                str(required),
            ],
            tools=FakeTools(),
            fetcher=FakeFetcher(MAKEFILE, [UPSTREAM_TAG]),
        )
        self.assertEqual(exit_code, 2)
        self.assertFalse((self.tmp / "stage" / mirror.IMAGE_DIGESTS).exists())

    def test_render_rejects_missing_required_refs(self):
        self.write_state(self.state_images())
        required = self.tmp / "required.txt"
        required.write_text(
            f"ghcr.io/murtll/lost-extension:v0.1.0@{digest('7')}\n", encoding="utf-8"
        )
        exit_code = mirror.main(
            [
                "render",
                "--state-dir",
                str(self.tmp),
                "--out",
                str(self.tmp / "stage"),
                "--upstream-tag",
                UPSTREAM_TAG,
                "--required-refs-file",
                str(required),
            ],
            tools=FakeTools(),
            fetcher=FakeFetcher(MAKEFILE, [UPSTREAM_TAG]),
        )
        self.assertEqual(exit_code, 2)
        self.assertFalse((self.tmp / "stage" / mirror.IMAGE_DIGESTS).exists())

    def test_render_rejects_state_of_another_tag(self):
        state = json.loads(self.write_state(self.state_images()).read_text(encoding="utf-8"))
        with self.assertRaises(mirror.MirrorError):
            mirror.render("v1.15.0-rc.0", state, {"extensions": []})


class SyncCatalogTest(TempDirTest):
    def state_path(self):
        images = [
            {
                "name": "iscsi-tools",
                "source": ISCSI_TOOLS,
                "target": f"ghcr.io/murtll/iscsi-tools:v0.3.0@{digest('b')}",
                "digest": digest("b"),
                "author": "Sidero Labs",
                "description": "iSCSI tools",
                "kmod": False,
            },
            {
                "name": "util-linux-tools",
                "source": f"ghcr.io/siderolabs/util-linux-tools:v1.7.0@{digest('7')}",
                "target": f"ghcr.io/murtll/util-linux-tools:v1.7.0@{digest('7')}",
                "digest": digest("7"),
                "author": "Sidero Labs",
                "description": "Tools from util-linux",
                "kmod": False,
            },
            {
                "name": "nfs-utils",
                "source": NFS_UTILS,
                "target": f"ghcr.io/murtll/nfs-utils:v0.1.1@{digest('c')}",
                "digest": digest("c"),
                "author": "Sidero Labs",
                "description": "NFS client tools",
                "kmod": False,
            },
            {
                "name": "tailscale",
                "source": f"ghcr.io/siderolabs/tailscale:1.106.4@{digest('5')}",
                "target": f"ghcr.io/murtll/tailscale:1.106.4@{digest('5')}",
                "digest": digest("5"),
                "author": "Sidero Labs",
                "description": "Tailscale client",
                "kmod": False,
            },
        ]
        return self.write_state(images)

    def catalog_path(self):
        path = self.tmp / "catalog.yaml"
        path.write_text(CATALOG, encoding="utf-8")
        return path

    def test_sync_catalog_appends_without_touching_released_entries(self):
        catalog_path = self.catalog_path()
        result = mirror.sync_catalog(catalog_path, self.state_path(), "v1.15.0-heimdall.3")
        self.assertEqual(result["changed"], ["iscsi-tools", "util-linux-tools"])
        updated = catalog_path.read_text(encoding="utf-8")

        self.assertIn(
            "      - since: v1.15.0-0\n"
            f"        image: {ISCSI_TOOLS}\n"
            "        until: v1.15.0-heimdall.3\n"
            "      - since: v1.15.0-heimdall.3\n"
            f"        image: ghcr.io/murtll/iscsi-tools:v0.3.0@{digest('b')}\n",
            updated,
        )
        self.assertIn(
            f"        image: ghcr.io/murtll/util-linux-tools:v1.7.0@{digest('7')}\n", updated
        )
        self.assertNotIn("tailscale", updated)
        # an entry already on the mirrored digest and the overlays section stay byte-identical
        self.assertIn(
            "  - name: nfs-utils\n"
            "    description: NFS client tools.\n"
            "    images:\n"
            "      - since: v1.15.0-0\n"
            f"        image: ghcr.io/murtll/nfs-utils:v0.1.1@{digest('c')}\n"
            "overlays:\n",
            updated,
        )
        self.assertIn(CATALOG[CATALOG.index("overlays:") :], updated)
        self.assertTrue(updated.startswith("# SPDX-License-Identifier: Apache-2.0\n"))

        # the rewritten document still parses with the same reader
        lines = updated.splitlines()
        start, end = mirror._section_bounds(lines, "extensions")
        entries = mirror._catalog_entries(lines, start, end)
        iscsi = next(entry for entry in entries if entry["name"] == "iscsi-tools")
        self.assertEqual([item["keys"].get("since") for item in iscsi["items"]], ["v1.15.0-0", "v1.15.0-heimdall.3"])
        self.assertEqual(iscsi["items"][0]["keys"]["until"], "v1.15.0-heimdall.3")

    def test_sync_catalog_is_idempotent(self):
        catalog_path = self.catalog_path()
        state = str(self.state_path())
        mirror.main(["sync-catalog", "--catalog", str(catalog_path), "--state", state, "--since", "v1.15.0-heimdall.3"])
        once = catalog_path.read_text(encoding="utf-8")
        mirror.main(["sync-catalog", "--catalog", str(catalog_path), "--state", state, "--since", "v1.15.0-heimdall.4"])
        twice = catalog_path.read_text(encoding="utf-8")
        self.assertEqual(once, twice)

    def test_sync_catalog_dry_run_leaves_the_file(self):
        catalog_path = self.catalog_path()
        exit_code = mirror.main(
            [
                "sync-catalog",
                "--catalog",
                str(catalog_path),
                "--state",
                str(self.state_path()),
                "--since",
                "v1.15.0-heimdall.3",
                "--dry-run",
            ]
        )
        self.assertEqual(exit_code, 0)
        self.assertEqual(catalog_path.read_text(encoding="utf-8"), CATALOG)

    def test_sync_catalog_refuses_a_closed_active_entry(self):
        closed = CATALOG.replace(
            f"        image: {ISCSI_TOOLS}\n",
            f"        image: {ISCSI_TOOLS}\n        until: v1.15.0-heimdall.2\n",
        )
        with self.assertRaises(mirror.MirrorError) as caught:
            mirror.update_catalog_text(
                closed,
                {"iscsi-tools": f"ghcr.io/murtll/iscsi-tools:v0.3.0@{digest('b')}"},
                "v1.15.0-heimdall.3",
            )
        self.assertIn("closed", str(caught.exception))

    def test_sync_catalog_refuses_comments_inside_the_data_block(self):
        commented = CATALOG.replace("  - name: nfs-utils", "  # keep in sync with upstream\n  - name: nfs-utils")
        with self.assertRaises(mirror.MirrorError):
            mirror.update_catalog_text(commented, {}, "v1.15.0-heimdall.3")

    def test_sync_catalog_rejects_unparsable_versions(self):
        catalog_path = self.catalog_path()
        exit_code = mirror.main(
            [
                "sync-catalog",
                "--catalog",
                str(catalog_path),
                "--state",
                str(self.state_path()),
                "--since",
                "v1.15.0 heimdall.3",
            ]
        )
        self.assertEqual(exit_code, 2)


class DiscoverTest(TempDirTest):
    TAGS = [
        "v1.15.0-alpha.0",
        "v1.15.0-beta.0",
        "v1.15.0-beta.1",
        "v1.15.0-beta.1-7-gc0ffee00",
        "v1.14.9",
    ]

    def test_discover_reports_missing_and_latest_tracked(self):
        self.write_state([], upstream_tag="v1.15.0-beta.0")
        result = mirror.discover(mirror.load_config(), FakeFetcher(MAKEFILE, self.TAGS), state_dir=self.tmp)
        self.assertEqual(result["pkgs"], "v1.15.0")
        self.assertEqual(result["tags"], ["v1.15.0-alpha.0", "v1.15.0-beta.0", "v1.15.0-beta.1"])
        self.assertEqual(result["latest"], "v1.15.0-beta.1")
        self.assertEqual(result["tracked"], ["v1.15.0-beta.0"])
        self.assertEqual(result["latest_tracked"], "v1.15.0-beta.0")
        self.assertEqual(result["missing"], ["v1.15.0-alpha.0", "v1.15.0-beta.1"])
        self.assertEqual(result["backfill"], ["v1.15.0-beta.1"])

    def test_discover_fails_closed_on_a_pkgs_bump(self):
        fetcher = FakeFetcher(MAKEFILE.replace("v1.15.0", "v1.16.0-alpha.0"), self.TAGS)
        with self.assertRaises(mirror.MirrorError):
            mirror.discover(mirror.load_config(), fetcher, state_dir=self.tmp)

    def test_discover_latest_requires_state(self):
        exit_code = mirror.main(
            ["discover", "--state-dir", str(self.tmp), "--latest"],
            tools=FakeTools(),
            fetcher=FakeFetcher(MAKEFILE, self.TAGS),
        )
        self.assertEqual(exit_code, 2)

    def test_discover_json(self):
        self.write_state([], upstream_tag="v1.15.0-beta.1")
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            exit_code = mirror.main(
                ["discover", "--state-dir", str(self.tmp), "--json"],
                tools=FakeTools(),
                fetcher=FakeFetcher(MAKEFILE, self.TAGS),
            )
        self.assertEqual(exit_code, 0)
        payload = json.loads(stdout.getvalue())
        self.assertEqual(payload["latest"], "v1.15.0-beta.1")
        self.assertEqual(payload["latest_tracked"], "v1.15.0-beta.1")
        self.assertEqual(payload["backfill"], ["v1.15.0-beta.1"])

    def test_discover_prints_latest_tracked(self):
        self.write_state([], upstream_tag="v1.15.0-beta.0")
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            exit_code = mirror.main(
                ["discover", "--state-dir", str(self.tmp), "--latest"],
                tools=FakeTools(),
                fetcher=FakeFetcher(MAKEFILE, self.TAGS),
            )
        self.assertEqual(exit_code, 0)
        self.assertEqual(stdout.getvalue().strip(), "v1.15.0-beta.0")


class CosignVerifyTest(unittest.TestCase):
    REFERENCE = f"ghcr.io/murtll/iscsi-tools:v0.2.0@{digest('b')}"

    def probe(self, returncode, environment=None):
        calls = []

        def fake_run(argv):
            calls.append(list(argv))
            return subprocess.CompletedProcess(argv, returncode, b"", b"")

        with mock.patch.object(mirror, "_run", fake_run), mock.patch.dict(os.environ, dict(environment or {})):
            if not environment:
                os.environ.pop("COSIGN_VERIFY_IDENTITY_RE", None)
            signed = mirror.Tools().signed(self.REFERENCE)
        self.assertEqual(len(calls), 1)
        return signed, calls[0]

    def test_probes_with_cosign_verify_and_workflow_identity(self):
        signed, argv = self.probe(0)
        self.assertTrue(signed)
        self.assertEqual(argv[:3], ["cosign", "verify", self.REFERENCE])
        self.assertIn("--certificate-oidc-issuer", argv)
        self.assertIn("https://token.actions.githubusercontent.com", argv)
        self.assertIn("--certificate-identity-regexp", argv)
        self.assertTrue(any("heimdall-mirror" in argument for argument in argv))

    def test_unsigned_reference_returns_false(self):
        signed, _ = self.probe(1)
        self.assertFalse(signed)

    def test_identity_regexp_override(self):
        override = "^https://example.invalid/.*$"
        signed, argv = self.probe(0, {"COSIGN_VERIFY_IDENTITY_RE": override})
        self.assertTrue(signed)
        self.assertIn(override, argv)


class DockerfileTest(unittest.TestCase):
    def test_catalogue_entries_land_at_the_tar_root(self):
        text = (mirror.HERE / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn("FROM scratch", text)
        self.assertIn("COPY ${STAGE_DIR}/image-digests /image-digests", text)
        self.assertIn("COPY ${STAGE_DIR}/descriptions.yaml /descriptions.yaml", text)


if __name__ == "__main__":
    unittest.main()
