#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright The HeimdallOS Authors.
"""Mirror the Sidero extensions catalogue and render HeimdallOS catalogues.

Subcommands:
  discover      verify the pinned upstream pkgs version, list the release tags of
                the tracked upstream branch and report which ones have local state
  sync          mirror one upstream catalogue tag: copy every <repo>:<tag>@<digest>
                into the target registry, sign it, and record heimdall/state/<tag>.json
  render        merge mirrored state and heimdall/custom.json into the
                image-digests + descriptions.yaml pair published as a catalogue image
  sync-catalog  move the extension names that catalog.yaml already lists onto the
                freshly mirrored digests (append-only, never edits released entries)

Registry mutations are delegated to `crane` and `cosign`, GitHub reads to `gh`.
All file rewrites are pure functions, covered by `python3 -m unittest discover -s heimdall`.

File formats, all consumed by `talosctl image talos-bundle`:
  image-digests      one `<repo>:<tag>@sha256:<hex>` per line
  descriptions.yaml  map keyed by the whole image-digests line -> {author, description}
The key of every descriptions.yaml entry must equal an image-digests line byte for
byte: talosctl looks descriptions up by that string and silently drops the
description on a miss.

State (heimdall/state/<upstream_tag>.json) schema: heimdall/state/schema.json.
Custom extensions (heimdall/custom.json): {"extensions": [{name, image, tag,
digest, author, description}]}; entries replace a mirrored entry of the same name.
"""

from __future__ import annotations

import argparse
import collections
import io
import json
import os
import pathlib
import re
import subprocess
import sys
import tarfile
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping, Sequence

HERE = pathlib.Path(__file__).resolve().parent
REPO_ROOT = HERE.parent
CONFIG_PATH = HERE / "config.json"
CUSTOM_PATH = HERE / "custom.json"
STATE_DIR = HERE / "state"
OUT_DIR = REPO_ROOT / "_out"

IMAGE_DIGESTS = "image-digests"
DESCRIPTIONS = "descriptions.yaml"
STATE_SCHEMA_VERSION = 1

KMOD_PREFIXES = ("usr/lib/modules/", "lib/modules/")
MISSING_MARKERS = ("MANIFEST_UNKNOWN", "NAME_UNKNOWN", "not found", "404")

DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}")
CATALOGUE_TAG_RE = re.compile(r"^v(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?$")
DEV_TAG_RE = re.compile(r"-\d+-g[0-9a-f]+$")
BRANCH_RE = re.compile(r"^release-(\d+\.\d+)$")
PKGS_RE = re.compile(r"^PKGS\s*\?=\s*(\S+)\s*$", re.MULTILINE)
SAFE_SCALAR_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]*$")

CONFIG_KEYS = (
    "upstream_repo",
    "upstream_branch",
    "expected_pkgs",
    "catalogue_image",
    "source_registry",
    "source_owner",
    "target_registry",
    "target_owner",
    "exclude_tags_regex",
    "backfill_tags",
)


class MirrorError(RuntimeError):
    """A fail-closed mirror error the CLI reports without a traceback."""


# --------------------------------------------------------------------------- io


def read_json(path: pathlib.Path | str) -> Any:
    """Read a JSON document, reporting the path on failure."""
    path = pathlib.Path(path)
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise MirrorError(f"{path} does not exist") from None
    except json.JSONDecodeError as exc:
        raise MirrorError(f"{path} is not valid JSON: {exc}") from None


def write_text(path: pathlib.Path | str, text: str) -> None:
    """Write text, creating parents."""
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def write_json(path: pathlib.Path | str, document: Mapping[str, Any]) -> None:
    """Write indented JSON with a trailing newline."""
    write_text(path, json.dumps(document, indent=2) + "\n")


def _run(argv: Sequence[str]) -> subprocess.CompletedProcess[bytes]:
    """Run a command, returning the completed process without raising."""
    try:
        return subprocess.run(argv, capture_output=True, check=False)
    except FileNotFoundError:
        raise MirrorError(f"{argv[0]} is not installed") from None


def _run_checked(argv: Sequence[str]) -> subprocess.CompletedProcess[bytes]:
    """Run a command, raising MirrorError on a non-zero exit."""
    completed = _run(argv)
    if completed.returncode != 0:
        stderr = completed.stderr.decode(errors="replace").strip()
        raise MirrorError(f"{' '.join(argv)} failed: {stderr or completed.returncode}")
    return completed


# ----------------------------------------------------------------------- config


def load_config(path: pathlib.Path | str = CONFIG_PATH) -> dict[str, Any]:
    """Load and validate heimdall/config.json."""
    config = read_json(path)
    if not isinstance(config, dict):
        raise MirrorError(f"{path} must contain a JSON object")
    missing = [key for key in CONFIG_KEYS if key not in config]
    if missing:
        raise MirrorError(f"{path} is missing {', '.join(missing)}")
    for key in CONFIG_KEYS:
        if key == "backfill_tags":
            continue
        if not isinstance(config[key], str) or not config[key]:
            raise MirrorError(f"{path}: {key} must be a non-empty string")
    backfill = config["backfill_tags"]
    if not isinstance(backfill, dict):
        raise MirrorError(f"{path}: backfill_tags must be an object")
    for publish_tag, upstream_tag in backfill.items():
        if not isinstance(publish_tag, str) or not isinstance(upstream_tag, str):
            raise MirrorError(f"{path}: backfill_tags must map strings to strings")
        validate_catalogue_tag(upstream_tag)
    try:
        re.compile(config["exclude_tags_regex"])
    except re.error as exc:
        raise MirrorError(f"{path}: exclude_tags_regex is not a regex: {exc}") from None
    return config


def source_root(config: Mapping[str, Any]) -> str:
    """Registry and owner holding the upstream images."""
    return f"{config['source_registry']}/{config['source_owner']}"


def target_root(config: Mapping[str, Any]) -> str:
    """Registry and owner holding the mirrors."""
    return f"{config['target_registry']}/{config['target_owner']}"


def catalogue_ref(config: Mapping[str, Any], tag: str) -> str:
    """Upstream catalogue image reference for a tag."""
    return f"{source_root(config)}/{config['catalogue_image']}:{tag}"


def _state_file(state_dir: pathlib.Path | str, tag: str) -> pathlib.Path:
    return pathlib.Path(state_dir) / f"{tag}.json"


# -------------------------------------------------------------------------- tags


def validate_catalogue_tag(tag: str) -> str:
    """Validate an upstream catalogue tag (a `git describe --match v[0-9]*` result)."""
    if not CATALOGUE_TAG_RE.fullmatch(tag) or DEV_TAG_RE.search(tag):
        raise MirrorError(f"{tag!r} is not an upstream catalogue tag like v1.15.0-beta.1")
    return tag


def branch_prefix(branch: str) -> str:
    """Map a release branch to the tag prefix it releases: release-1.15 -> v1.15."""
    match = BRANCH_RE.fullmatch(branch)
    if not match:
        raise MirrorError(f"{branch!r} is not a release branch like release-1.15")
    return f"v{match.group(1)}"


def tag_sort_key(tag: str) -> tuple[Any, ...]:
    """Sort catalogue tags by semver precedence, prereleases before the release."""
    match = CATALOGUE_TAG_RE.fullmatch(tag)
    if not match:
        raise MirrorError(f"{tag!r} is not an upstream catalogue tag like v1.15.0-beta.1")
    pre = match.group(4)
    if pre is None:
        return (int(match.group(1)), int(match.group(2)), int(match.group(3)), 1, ())
    identifiers = []
    for part in pre.split("."):
        if part.isdigit():
            identifiers.append((0, int(part), ""))
        else:
            identifiers.append((1, 0, part))
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)), 0, tuple(identifiers))


def filter_tags(tags: Iterable[str], config: Mapping[str, Any]) -> list[str]:
    """Keep the release tags of the tracked branch, dropping git-describe dev tags."""
    prefix = branch_prefix(config["upstream_branch"])
    exclude = re.compile(config["exclude_tags_regex"])
    kept = set()
    for tag in tags:
        tag = tag.strip()
        if not tag or not CATALOGUE_TAG_RE.fullmatch(tag):
            continue
        if not tag.startswith(prefix + "."):
            continue
        if exclude.search(tag):
            continue
        kept.add(tag)
    return sorted(kept, key=tag_sort_key)


# -------------------------------------------------------------------------- pkgs


def parse_pkgs(makefile_text: str) -> str:
    """Extract the pinned `PKGS ?=` version from an upstream Makefile."""
    matches = PKGS_RE.findall(makefile_text)
    if not matches:
        raise MirrorError("upstream Makefile has no `PKGS ?=` line")
    if len(set(matches)) != 1:
        raise MirrorError(f"upstream Makefile pins several PKGS versions: {sorted(set(matches))}")
    return matches[0]


def verify_pkgs(makefile_text: str, expected: str) -> str:
    """Fail closed unless the upstream Makefile pins the expected pkgs version."""
    actual = parse_pkgs(makefile_text)
    if actual != expected:
        raise MirrorError(
            f"upstream Makefile pins PKGS ?= {actual}, config.json expects {expected}; "
            "refusing to mirror an unexpected kernel module base"
        )
    return actual


# ------------------------------------------------------------------ image refs


def _split_ref(line: str) -> tuple[str, str, str]:
    """Split `<repo>:<tag>@sha256:<hex>` into repository, tag and digest."""
    reference, separator, digest = line.partition("@")
    if not separator or not DIGEST_RE.fullmatch(digest):
        raise MirrorError(f"malformed image reference, expected <repo>:<tag>@sha256:<hex>: {line!r}")
    repository, separator, tag = reference.rpartition(":")
    if not separator or "/" not in repository or not tag or ":" in tag:
        raise MirrorError(f"malformed image reference, expected <repo>:<tag>@sha256:<hex>: {line!r}")
    if ":" in repository.rsplit("/", 1)[-1]:
        raise MirrorError(f"image reference carries two tags: {line!r}")
    return repository, tag, digest


def repo_name(repository: str) -> str:
    """Repository basename, which is the extension name."""
    return repository.rsplit("/", 1)[-1]


def retarget(line: str, config: Mapping[str, Any]) -> str:
    """Map an upstream `<repo>:<tag>@<digest>` line onto the mirror, digest preserved."""
    repository, tag, digest = _split_ref(line)
    root = source_root(config)
    if not repository.startswith(root + "/"):
        raise MirrorError(f"{line} is not under {root}/")
    nested = repository[len(root) + 1 :]
    if "/" in nested or not nested:
        raise MirrorError(f"{line} does not name a flat extension repository under {root}/")
    return f"{target_root(config)}/{nested}:{tag}@{digest}"


COSIGN_ISSUER = "https://token.actions.githubusercontent.com"
DEFAULT_COSIGN_IDENTITY_RE = (
    r"^https://github\.com/[^/]+/extensions/\.github/workflows/heimdall-mirror\.yaml@.*$"
)


def cosign_issuer() -> str:
    """OIDC issuer the mirror signatures must come from."""
    return os.environ.get("COSIGN_VERIFY_ISSUER") or COSIGN_ISSUER


def cosign_identity_regexp() -> str:
    """Workflow identity allowed to have signed the mirrored images."""
    return os.environ.get("COSIGN_VERIFY_IDENTITY_RE") or DEFAULT_COSIGN_IDENTITY_RE


# ------------------------------------------------------------------- catalogue


def unquote_scalar(value: str) -> str:
    """Unquote a single-line YAML scalar as emitted by yq."""
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        if value[0] == '"':
            try:
                return json.loads(value)
            except json.JSONDecodeError:
                raise MirrorError(f"cannot unquote YAML scalar {value!r}") from None
        return value[1:-1].replace("''", "'")
    if value[:1] in ("|", ">", "{", "["):
        raise MirrorError(f"unsupported YAML scalar {value!r}: only single-line scalars are supported")
    return value


def parse_image_digests(text: str) -> list[str]:
    """Parse the upstream image-digests entry: one reference per line."""
    lines = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        _split_ref(line)
        lines.append(line)
    if not lines:
        raise MirrorError("image-digests lists no images")
    return lines


DESCRIPTION_QUOTED_KEY_RE = re.compile(r'^"((?:[^"\\]|\\.)*)":\s*$')
DESCRIPTION_PLAIN_KEY_RE = re.compile(r"^(\S.*):\s*$")
DESCRIPTION_FIELD_RE = re.compile(r"^(\s+)(author|description):\s*(.*)$")
BLOCK_HEADER_RE = re.compile(r"^([|>])([+-]?)([1-9]?)([+-]?)$")


def _block_header(value: str) -> tuple[str, str, int | None] | None:
    """Split a YAML block scalar header (`|`, `|-`, `>2+`, ...) into style, chomping and indent."""
    stripped = value.strip()
    match = BLOCK_HEADER_RE.fullmatch(stripped)
    if not match:
        return None
    style, chomp, indent, trailing_chomp = match.groups()
    if chomp and trailing_chomp:
        return None
    chomp = chomp or trailing_chomp
    return style, chomp, int(indent) if indent else None


def _read_block(
    lines: Sequence[str], start: int, field_indent: int, header: tuple[str, str, int | None]
) -> tuple[str, int]:
    """Read a YAML block scalar body that follows a field on line `start`."""
    style, chomp, explicit_indent = header
    collected: list[str] = []
    index = start
    while index < len(lines):
        line = lines[index]
        if not line.strip():
            collected.append("")
            index += 1
            continue
        indent = len(line) - len(line.lstrip(" "))
        if indent <= field_indent:
            break
        collected.append(line)
        index += 1
    while collected and not collected[-1].strip():
        collected.pop()
    widths = [len(line) - len(line.lstrip(" ")) for line in collected if line.strip()]
    cut = field_indent + explicit_indent if explicit_indent else (min(widths) if widths else 0)
    body = [line[cut:] if len(line) >= cut else line.lstrip(" ") for line in collected]
    if style == "|":
        text = "\n".join(body)
    else:
        folded: list[str] = []
        for line in body:
            folded.append("\n" if not line.strip() else line + " ")
        text = "".join(folded).rstrip(" ")
    if not text.strip():
        return "", index
    if chomp == "-":
        return text.rstrip("\n"), index
    if chomp == "+":
        return text, index
    return text.rstrip("\n") + "\n", index


def parse_descriptions(text: str) -> dict[str, dict[str, str]]:
    """Parse descriptions.yaml as `yq` writes it into {reference: {author, description}}.

    Keys are plain scalars that themselves contain colons
    (`ghcr.io/siderolabs/amd-ucode:20260519@sha256:<hex>:`), and values may be
    block scalars (`|`, `|-`, `>`, ...) carrying multi-line descriptions.
    """
    lines = text.splitlines()
    entries: dict[str, dict[str, str]] = {}
    current: str | None = None
    index = 0
    while index < len(lines):
        raw = lines[index]
        number = index + 1
        if not raw.strip() or raw.startswith("#"):
            index += 1
            continue
        if raw[:1].isspace():
            field = DESCRIPTION_FIELD_RE.match(raw)
            if field is None or current is None:
                raise MirrorError(f"descriptions.yaml line {number}: unsupported content {raw!r}")
            indent = len(field.group(1))
            value = field.group(3)
            header = _block_header(value)
            if header is None:
                entries[current][field.group(2)] = unquote_scalar(value)
                index += 1
                continue
            block, index = _read_block(lines, index + 1, indent, header)
            entries[current][field.group(2)] = block
            continue
        quoted = DESCRIPTION_QUOTED_KEY_RE.match(raw)
        if quoted:
            key = json.loads('"' + quoted.group(1) + '"')
        else:
            plain = DESCRIPTION_PLAIN_KEY_RE.match(raw)
            if plain is None:
                raise MirrorError(f"descriptions.yaml line {number}: unsupported content {raw!r}")
            key = unquote_scalar(plain.group(1))
        _split_ref(key)
        current = key
        entries[key] = {"author": "", "description": ""}
        index += 1
    if not entries:
        raise MirrorError("descriptions.yaml lists no images")
    return entries


def format_descriptions(entries: Sequence[tuple[str, Mapping[str, str]]]) -> str:
    """Render descriptions.yaml keyed by the exact image-digests lines."""
    lines = []
    for reference, meta in entries:
        _split_ref(reference)
        lines.append(f"{json.dumps(reference)}:")
        lines.append(f"  author: {json.dumps(meta.get('author', ''))}")
        lines.append(f"  description: {json.dumps(meta.get('description', ''))}")
    return "\n".join(lines) + ("\n" if lines else "")


def verify_catalogue(refs: Sequence[str], descriptions_text: str) -> None:
    """Assert descriptions.yaml keys match the image-digests lines byte for byte."""
    counts = collections.Counter(refs)
    if len(counts) != len(refs):
        duplicates = sorted(ref for ref, count in counts.items() if count > 1)
        raise MirrorError(f"image-digests lists duplicate references: {duplicates}")
    keys = list(parse_descriptions(descriptions_text))
    if keys != list(refs):
        missing = [ref for ref in refs if ref not in keys]
        extra = [key for key in keys if key not in refs]
        raise MirrorError(
            "descriptions.yaml keys do not match image-digests: "
            f"missing={missing[:3]} unexpected={extra[:3]}"
        )


def catalogue_entries(images: Sequence[Mapping[str, Any]]) -> list[dict[str, str]]:
    """Catalogue entries (name, image, author, description) from mirrored state images."""
    return [
        {
            "name": image["name"],
            "image": image["target"],
            "author": image["author"],
            "description": image["description"],
        }
        for image in images
    ]


def write_catalogue(out_dir: pathlib.Path | str, entries: Sequence[Mapping[str, str]]) -> list[str]:
    """Write image-digests and descriptions.yaml into a staging directory."""
    refs = [entry["image"] for entry in entries]
    descriptions_text = format_descriptions([(entry["image"], entry) for entry in entries])
    verify_catalogue(refs, descriptions_text)
    out_dir = pathlib.Path(out_dir)
    write_text(out_dir / IMAGE_DIGESTS, "".join(f"{ref}\n" for ref in refs))
    write_text(out_dir / DESCRIPTIONS, descriptions_text)
    return refs


def parse_required_refs(text: str) -> list[str]:
    """Parse a newline-separated list of `<repo>:<tag>@sha256:<hex>` requirements."""
    required = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        _split_ref(line)
        required.append(line)
    return required


def check_required_refs(refs: Sequence[str], required: Sequence[str]) -> None:
    """Fail closed unless every required digest is published, allowing host and repo rewrites.

    A recipe built against `image-builder/recipe` names `ghcr.io/siderolabs/...`
    references, while this catalogue publishes the same digest under
    `ghcr.io/<target_owner>/...`; a custom extension may point anywhere. Content
    addressing is what actually has to hold, so a requirement matches on its
    digest and a differing reference only produces a notice.
    """
    published = {reference: _split_ref(reference) for reference in refs}
    by_digest: dict[str, str] = {}
    for reference, (_repository, _tag, digest) in published.items():
        by_digest.setdefault(digest, reference)
    missing = []
    for reference in required:
        if reference in published:
            continue
        repository, tag, digest = _split_ref(reference)
        match = next(
            (
                candidate
                for candidate, (_repo, candidate_tag, candidate_digest) in published.items()
                if candidate_digest == digest
                and repo_name(_repo) == repo_name(repository)
                and candidate_tag == tag
            ),
            by_digest.get(digest),
        )
        if match is None:
            missing.append(reference)
            continue
        print(f"notice: required {reference} is published as {match}", file=sys.stderr)
    if missing:
        raise MirrorError("catalogue is missing required references: " + ", ".join(missing))


# ------------------------------------------------------------------- registry


class Tools:
    """crane/cosign wrapper, the only place that mutates or reads a registry."""

    def __init__(self, crane: str = "crane", cosign: str = "cosign") -> None:
        self.crane = crane
        self.cosign = cosign

    def export(self, reference: str) -> dict[str, bytes]:
        """Export the tar entries a catalogue image carries."""
        payload = _run_checked([self.crane, "export", reference, "-"]).stdout
        entries = {}
        try:
            with tarfile.open(fileobj=io.BytesIO(payload), mode="r:") as archive:
                for name in (IMAGE_DIGESTS, DESCRIPTIONS):
                    try:
                        member = archive.getmember(name)
                    except KeyError:
                        raise MirrorError(f"{reference} has no {name} entry at the tar root") from None
                    handle = archive.extractfile(member)
                    entries[name] = handle.read() if handle else b""
        except tarfile.TarError as exc:
            raise MirrorError(f"{reference} is not a readable tar archive: {exc}") from None
        return entries

    def digest(self, reference: str) -> str | None:
        """Resolve a reference digest, or None when the manifest does not exist."""
        completed = _run([self.crane, "digest", reference])
        if completed.returncode == 0:
            return completed.stdout.decode().strip()
        stderr = completed.stderr.decode(errors="replace")
        if any(marker in stderr for marker in MISSING_MARKERS):
            return None
        raise MirrorError(f"crane digest {reference} failed: {stderr.strip()}")

    def copy(self, source: str, destination: str) -> None:
        """Copy a whole multi-architecture index without narrowing the platform."""
        _run_checked([self.crane, "copy", source, destination])

    def sign(self, reference: str) -> None:
        """Keyless-sign a pinned reference."""
        _run_checked([self.cosign, "sign", "--yes", reference])

    def signed(self, reference: str) -> bool:
        """Report whether the mirror workflow already signed this reference.

        cosign v2/v3 store signatures as registry referrers, not as the legacy
        `<repo>:sha256-<hex>.sig` tag, so the only reliable probe is a verify.
        """
        completed = _run(
            [
                self.cosign,
                "verify",
                reference,
                "--certificate-oidc-issuer",
                cosign_issuer(),
                "--certificate-identity-regexp",
                cosign_identity_regexp(),
            ]
        )
        return completed.returncode == 0

    def has_kernel_modules(self, reference: str) -> bool:
        """Stream the image and report whether it ships kernel modules."""
        argv = [self.crane, "export", reference, "-"]
        found = False
        with subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as process:
            assert process.stdout is not None
            try:
                with tarfile.open(fileobj=process.stdout, mode="r|") as archive:
                    for member in archive:
                        if _normalise_member(member.name).startswith(KMOD_PREFIXES):
                            found = True
                            break
            except (tarfile.TarError, EOFError):
                found = False
            finally:
                if found:
                    process.kill()
        if found:
            return True
        if process.returncode not in (0, None):
            raise MirrorError(f"crane export {reference} failed with exit code {process.returncode}")
        return False


def _normalise_member(name: str) -> str:
    while name.startswith("./"):
        name = name[2:]
    return name.lstrip("/")


class Fetcher:
    """Read-only GitHub API access through gh."""

    def __init__(self, gh: str = "gh") -> None:
        self.gh = gh

    def makefile(self, repository: str, branch: str) -> str:
        """Fetch the Makefile of an upstream branch."""
        completed = _run_checked(
            [
                self.gh,
                "api",
                f"repos/{repository}/contents/Makefile?ref={branch}",
                "-H",
                "Accept: application/vnd.github.raw",
            ]
        )
        return completed.stdout.decode()

    def tags(self, repository: str) -> list[str]:
        """List every tag of an upstream repository."""
        completed = _run_checked(
            [self.gh, "api", f"repos/{repository}/tags?per_page=100", "--paginate", "--jq", ".[].name"]
        )
        return [line.strip() for line in completed.stdout.decode().splitlines() if line.strip()]


# ----------------------------------------------------------------------- state


def load_state(path: pathlib.Path | str) -> dict[str, Any]:
    """Load and validate a mirror state document."""
    state = read_json(path)
    if not isinstance(state, dict):
        raise MirrorError(f"{path} must contain a JSON object")
    if state.get("schema_version") != STATE_SCHEMA_VERSION:
        raise MirrorError(f"{path}: unsupported schema_version {state.get('schema_version')!r}")
    images = state.get("images")
    if not isinstance(images, list):
        raise MirrorError(f"{path}: images must be a list")
    for entry in images:
        if not isinstance(entry, dict):
            raise MirrorError(f"{path}: images entries must be objects")
        for key in ("name", "source", "target", "digest", "author", "description", "kmod"):
            if key not in entry:
                raise MirrorError(f"{path}: image entry {entry.get('target', '?')} is missing {key}")
        _split_ref(entry["target"])
        _split_ref(entry["source"])
        if entry["source"].split("@", 1)[1] != entry["target"].split("@", 1)[1]:
            raise MirrorError(f"{path}: {entry['name']} mirrors a different digest than it copies")
    return state


def catalogue_images(state: Mapping[str, Any]) -> dict[str, str]:
    """Extension name -> mirrored reference, from a state document."""
    return {entry["name"]: entry["target"] for entry in state["images"]}


def _timestamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _comparable(state: Mapping[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in state.items() if key != "generated_at"}


# -------------------------------------------------------------------- discover


def discover(config: Mapping[str, Any], fetcher: Fetcher, state_dir: pathlib.Path | str = STATE_DIR) -> dict[str, Any]:
    """Verify the upstream kernel module base and list the tags to mirror."""
    makefile = fetcher.makefile(config["upstream_repo"], config["upstream_branch"])
    pkgs = verify_pkgs(makefile, config["expected_pkgs"])
    tags = filter_tags(fetcher.tags(config["upstream_repo"]), config)
    if not tags:
        raise MirrorError(f"{config['upstream_repo']} has no release tags on {config['upstream_branch']}")
    tracked = [tag for tag in tags if _state_file(state_dir, tag).exists()]
    missing = [tag for tag in tags if tag not in tracked]
    backfill = sorted({tag for tag in config["backfill_tags"].values()}, key=tag_sort_key)
    return {
        "line": config["upstream_branch"],
        "pkgs": pkgs,
        "tags": tags,
        "latest": tags[-1],
        "tracked": tracked,
        "latest_tracked": tracked[-1] if tracked else None,
        "missing": missing,
        "backfill": backfill,
    }


# ------------------------------------------------------------------------ sync


def sync(
    config: Mapping[str, Any],
    upstream_tag: str,
    tools: Tools,
    *,
    state_dir: pathlib.Path | str = STATE_DIR,
    out_dir: pathlib.Path | str | None = None,
    dry_run: bool = False,
    log: Any = print,
) -> dict[str, Any]:
    """Mirror one upstream catalogue tag and record its state."""
    validate_catalogue_tag(upstream_tag)
    state_dir = pathlib.Path(state_dir)
    out_dir = pathlib.Path(out_dir) if out_dir is not None else OUT_DIR / upstream_tag
    catalogue = catalogue_ref(config, upstream_tag)
    exported = tools.export(catalogue)
    references = parse_image_digests(exported[IMAGE_DIGESTS].decode())
    descriptions = parse_descriptions(exported[DESCRIPTIONS].decode())

    state_path = _state_file(state_dir, upstream_tag)
    previous: dict[str, Any] | None = None
    if state_path.exists():
        previous = load_state(state_path)
    previous_kmod = {
        entry["target"]: entry["kmod"]
        for entry in (previous or {}).get("images", [])
        if entry["kmod"] is not None
    }

    copied = 0
    up_to_date = 0
    images: list[dict[str, Any]] = []
    for line in references:
        repository, tag, digest = _split_ref(line)
        target = retarget(line, config)
        target_tagged = target.split("@", 1)[0]
        current = tools.digest(target_tagged)
        if current == digest:
            up_to_date += 1
        elif dry_run:
            copied += 1
            log(f"[dry-run] would copy {line} -> {target_tagged}")
        else:
            tools.copy(line, target_tagged)
            copied += 1
            current = tools.digest(target_tagged)
            if current != digest:
                raise MirrorError(
                    f"digest mismatch after copying {line}: mirror has {current}, source has {digest}"
                )
        if dry_run:
            if not tools.signed(target):
                log(f"[dry-run] would sign {target}")
            kmod: bool | None = None
        else:
            if not tools.signed(target):
                tools.sign(target)
            kmod = previous_kmod.get(target)
            if kmod is None:
                kmod = tools.has_kernel_modules(target)
        meta = descriptions.get(line)
        if meta is None:
            print(f"warning: upstream catalogue has no description for {line}", file=sys.stderr)
            meta = {}
        images.append(
            {
                "name": repo_name(repository),
                "source": line,
                "target": target,
                "digest": digest,
                "author": meta.get("author", ""),
                "description": meta.get("description", ""),
                "kmod": kmod,
            }
        )

    summary: dict[str, Any] = {
        "upstream_tag": upstream_tag,
        "copied": copied,
        "up_to_date": up_to_date,
        "images": len(images),
        "changed": False,
        "state": None,
        "catalogue": [],
    }
    if dry_run:
        log(f"[dry-run] {copied} to copy, {up_to_date} already mirrored, nothing written")
        return summary

    state: dict[str, Any] = {
        "schema_version": STATE_SCHEMA_VERSION,
        "upstream_tag": upstream_tag,
        "catalogue": catalogue,
        "pkgs": config["expected_pkgs"],
        "generated_at": _timestamp(),
        "images": images,
    }
    changed = previous is None or _comparable(previous) != _comparable(state)
    if not changed:
        state["generated_at"] = previous["generated_at"]
    else:
        write_json(state_path, state)
    summary["changed"] = changed
    summary["state"] = state
    summary["catalogue"] = write_catalogue(out_dir, catalogue_entries(images))
    log(
        f"{upstream_tag}: {len(images)} images, {copied} copied, {up_to_date} already mirrored, "
        f"state {'written' if changed else 'unchanged'} at {state_path}"
    )
    return summary


# ---------------------------------------------------------------------- render


def load_custom(path: pathlib.Path | str = CUSTOM_PATH) -> dict[str, Any]:
    """Load heimdall/custom.json."""
    custom = read_json(path)
    if not isinstance(custom, dict):
        raise MirrorError(f"{path} must contain a JSON object")
    extensions = custom.get("extensions")
    if not isinstance(extensions, list):
        raise MirrorError(f"{path}: extensions must be a list")
    for entry in extensions:
        if not isinstance(entry, dict):
            raise MirrorError(f"{path}: extensions entries must be objects")
        for key in ("name", "image", "tag", "digest"):
            if not isinstance(entry.get(key), str) or not entry[key]:
                raise MirrorError(f"{path}: custom extension is missing {key}")
    return custom


def render(
    upstream_tag: str,
    state: Mapping[str, Any],
    custom: Mapping[str, Any] | None = None,
    required_refs: Sequence[str] | None = None,
) -> list[dict[str, str]]:
    """Merge mirrored state with custom extensions into catalogue entries."""
    if state.get("upstream_tag") != upstream_tag:
        raise MirrorError(
            f"state describes {state.get('upstream_tag')}, not {upstream_tag}; sync that tag first"
        )
    merged: dict[str, dict[str, str]] = {
        entry["name"]: entry for entry in catalogue_entries(state["images"])
    }
    for entry in (custom or {}).get("extensions", []):
        reference = f"{entry['image']}:{entry['tag']}@{entry['digest']}"
        _split_ref(reference)
        merged[entry["name"]] = {
            "name": entry["name"],
            "image": reference,
            "author": entry.get("author", ""),
            "description": entry.get("description", ""),
        }
    entries = list(merged.values())
    if not entries:
        raise MirrorError(f"{upstream_tag} yields no catalogue entries")
    check_required_refs([entry["image"] for entry in entries], required_refs or [])
    return entries


# ----------------------------------------------------------------- sync-catalog

CATALOG_SECTION_RE = re.compile(r"^([A-Za-z_][\w-]*):\s*$")
CATALOG_ENTRY_RE = re.compile(r"^  - ([A-Za-z_][\w-]*):\s*(.*?)\s*$")
CATALOG_FIELD_RE = re.compile(r"^    ([A-Za-z_][\w-]*):\s*(.*?)\s*$")
CATALOG_BLOCK_RE = re.compile(r"^    ([A-Za-z_][\w-]*):\s*$")
CATALOG_ITEM_RE = re.compile(r"^      - ([A-Za-z_][\w-]*):\s*(.*?)\s*$")
CATALOG_ITEM_FIELD_RE = re.compile(r"^        ([A-Za-z_][\w-]*):\s*(.*?)\s*$")
COMMENT_RE = re.compile(r"^\s*#")


def _section_bounds(lines: Sequence[str], name: str) -> tuple[int, int]:
    for index, line in enumerate(lines):
        match = CATALOG_SECTION_RE.match(line)
        if match and match.group(1) == name:
            end = len(lines)
            for follow in range(index + 1, len(lines)):
                if CATALOG_SECTION_RE.match(lines[follow]):
                    end = follow
                    break
            return index + 1, end
    raise MirrorError(f"catalog.yaml has no top-level {name}: section")


def _reject_inline_comments(lines: Sequence[str]) -> None:
    seen_data = False
    for number, line in enumerate(lines, start=1):
        if COMMENT_RE.match(line):
            if seen_data:
                raise MirrorError(
                    f"catalog.yaml line {number}: comments inside the data block are not supported"
                )
            continue
        if line.strip():
            seen_data = True


def _catalog_entries(lines: Sequence[str], start: int, end: int) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for index in range(start, end):
        line = lines[index]
        if not line.strip():
            continue
        entry = CATALOG_ENTRY_RE.match(line)
        if entry:
            if entry.group(1) != "name":
                raise MirrorError(f"catalog.yaml line {index + 1}: extensions entries must start with name")
            current = {
                "name": unquote_scalar(entry.group(2)),
                "start": index,
                "end": end,
                "images_index": None,
                "items": [],
            }
            entries.append(current)
            continue
        if current is None:
            raise MirrorError(f"catalog.yaml line {index + 1}: content before the first extension entry")
        block = CATALOG_BLOCK_RE.match(line)
        if block:
            if block.group(1) != "images":
                raise MirrorError(
                    f"catalog.yaml line {index + 1}: unsupported nested block {block.group(1)!r}"
                )
            current["images_index"] = index
            continue
        field = CATALOG_FIELD_RE.match(line)
        if field:
            continue
        item = CATALOG_ITEM_RE.match(line)
        if item:
            if current["images_index"] is None:
                raise MirrorError(f"catalog.yaml line {index + 1}: list item outside an images block")
            current["items"].append(
                {"keys": {item.group(1): unquote_scalar(item.group(2))}, "start": index, "end": index}
            )
            continue
        item_field = CATALOG_ITEM_FIELD_RE.match(line)
        if item_field:
            if not current["items"]:
                raise MirrorError(f"catalog.yaml line {index + 1}: images field before an images item")
            current["items"][-1]["keys"][item_field.group(1)] = unquote_scalar(item_field.group(2))
            current["items"][-1]["end"] = index
            continue
        raise MirrorError(f"catalog.yaml line {index + 1}: unsupported content {line!r}")
    for position, entry in enumerate(entries):
        entry["end"] = entries[position + 1]["start"] if position + 1 < len(entries) else end
    return entries


def update_catalog_text(
    text: str, updates: Mapping[str, str], since: str
) -> tuple[str, list[str]]:
    """Move catalog.yaml extension names onto new digests, append-only."""
    if not SAFE_SCALAR_RE.fullmatch(since):
        raise MirrorError(f"{since!r} is not a plain YAML scalar version like v1.15.0-heimdall.3")
    lines = text.splitlines()
    _reject_inline_comments(lines)
    start, end = _section_bounds(lines, "extensions")
    entries = _catalog_entries(lines, start, end)

    inserts: dict[int, list[str]] = {}
    changed: list[str] = []
    for entry in entries:
        if entry["name"] not in updates:
            continue
        reference = updates[entry["name"]]
        _split_ref(reference)
        if not entry["items"]:
            raise MirrorError(f"extension {entry['name']} has no images: list to extend")
        active = entry["items"][-1]
        if "until" in active["keys"]:
            raise MirrorError(
                f"extension {entry['name']} already ends with a closed image "
                f"(until: {active['keys']['until']}); refusing to rewrite a released entry"
            )
        if active["keys"].get("image") == reference:
            continue
        image_index = None
        for index in range(active["start"], active["end"] + 1):
            field = CATALOG_ITEM_FIELD_RE.match(lines[index])
            if field and field.group(1) == "image":
                image_index = index
                break
        if image_index is None:
            raise MirrorError(f"extension {entry['name']}: active images entry has no image: field")
        inserts.setdefault(image_index + 1, []).append(f"        until: {since}")
        inserts.setdefault(active["end"] + 1, []).extend(
            [f"      - since: {since}", f"        image: {reference}"]
        )
        changed.append(entry["name"])

    output: list[str] = []
    for index, line in enumerate(lines):
        output.extend(inserts.get(index, []))
        output.append(line)
    output.extend(inserts.get(len(lines), []))
    return "\n".join(output) + ("\n" if text.endswith("\n") else ""), changed


def sync_catalog(
    catalog_path: pathlib.Path | str,
    state_path: pathlib.Path | str,
    since: str,
    *,
    out_path: pathlib.Path | str | None = None,
    dry_run: bool = False,
    log: Any = print,
) -> dict[str, Any]:
    """Refresh the digests of the extension names an existing catalog.yaml lists."""
    catalog_path = pathlib.Path(catalog_path)
    if not catalog_path.is_file():
        raise MirrorError(f"{catalog_path} does not exist")
    updates = catalogue_images(load_state(state_path))
    text = catalog_path.read_text(encoding="utf-8")
    updated, changed = update_catalog_text(text, updates, since)
    destination = pathlib.Path(out_path) if out_path is not None else catalog_path
    if dry_run:
        log(f"[dry-run] {len(changed)} extensions would move to {since}: {', '.join(changed) or 'none'}")
        return {"changed": changed, "written": None}
    write_text(destination, updated)
    log(f"{len(changed)} extensions moved to {since}: {', '.join(changed) or 'none'} -> {destination}")
    return {"changed": changed, "written": str(destination)}


# ------------------------------------------------------------------------- cli


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mirror.py",
        description="Mirror the Sidero extensions catalogue and render HeimdallOS catalogues.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    discover_parser = subparsers.add_parser("discover", help="verify PKGS and list upstream tags")
    discover_parser.add_argument("--config", default=str(CONFIG_PATH))
    discover_parser.add_argument("--state-dir", default=str(STATE_DIR))
    discover_parser.add_argument("--json", action="store_true", help="print the result as JSON")
    discover_parser.add_argument(
        "--latest", action="store_true", help="print the newest mirrored upstream tag only"
    )

    sync_parser = subparsers.add_parser("sync", help="mirror one upstream catalogue tag")
    sync_parser.add_argument("--config", default=str(CONFIG_PATH))
    sync_parser.add_argument("--state-dir", default=str(STATE_DIR))
    sync_parser.add_argument("--out-dir", default=None)
    sync_parser.add_argument("--upstream-tag", required=True)
    sync_parser.add_argument("--dry-run", action="store_true")

    render_parser = subparsers.add_parser("render", help="render the catalogue staging directory")
    render_parser.add_argument("--state-dir", default=str(STATE_DIR))
    render_parser.add_argument("--custom", default=str(CUSTOM_PATH))
    render_parser.add_argument("--out", default=str(OUT_DIR / "catalogue"))
    render_parser.add_argument("--upstream-tag", required=True)
    render_parser.add_argument("--required-refs-file", default=None)

    catalog_parser = subparsers.add_parser("sync-catalog", help="refresh catalog.yaml digests")
    catalog_parser.add_argument("--catalog", required=True)
    catalog_parser.add_argument("--state", required=True)
    catalog_parser.add_argument("--since", required=True)
    catalog_parser.add_argument("--out", default=None)
    catalog_parser.add_argument("--dry-run", action="store_true")

    return parser


def main(argv: Sequence[str] | None = None, *, tools: Tools | None = None, fetcher: Fetcher | None = None) -> int:
    """Run the CLI, returning the process exit code."""
    arguments = build_parser().parse_args(argv)
    tools = tools or Tools()
    fetcher = fetcher or Fetcher()
    try:
        if arguments.command == "discover":
            config = load_config(arguments.config)
            result = discover(config, fetcher, state_dir=arguments.state_dir)
            if arguments.latest:
                if not result["latest_tracked"]:
                    raise MirrorError(
                        f"no mirrored state under {arguments.state_dir}; run the mirror workflow first"
                    )
                print(result["latest_tracked"])
            elif arguments.json:
                print(json.dumps(result, indent=2, sort_keys=True))
            else:
                print(f"upstream: {config['upstream_repo']} ({result['line']})")
                print(f"pkgs:     {result['pkgs']}")
                print(f"latest:   {result['latest']}")
                print(f"tracked:  {', '.join(result['tracked']) or 'none'}")
                print(f"missing:  {', '.join(result['missing']) or 'none'}")
                print(f"backfill: {', '.join(result['backfill']) or 'none'}")
            return 0
        if arguments.command == "sync":
            config = load_config(arguments.config)
            sync(
                config,
                arguments.upstream_tag,
                tools,
                state_dir=arguments.state_dir,
                out_dir=arguments.out_dir,
                dry_run=arguments.dry_run,
            )
            return 0
        if arguments.command == "render":
            state_path = _state_file(
                arguments.state_dir, validate_catalogue_tag(arguments.upstream_tag)
            )
            state = load_state(state_path)
            required: list[str] = []
            if arguments.required_refs_file:
                required = parse_required_refs(
                    pathlib.Path(arguments.required_refs_file).read_text(encoding="utf-8")
                )
            entries = render(arguments.upstream_tag, state, load_custom(arguments.custom), required)
            refs = write_catalogue(arguments.out, entries)
            print(f"rendered {len(refs)} extensions for {arguments.upstream_tag} into {arguments.out}")
            return 0
        if arguments.command == "sync-catalog":
            sync_catalog(
                arguments.catalog,
                arguments.state,
                arguments.since,
                out_path=arguments.out,
                dry_run=arguments.dry_run,
            )
            return 0
    except MirrorError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    print(f"error: unknown command {arguments.command}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
