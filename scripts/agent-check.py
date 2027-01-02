#!/usr/bin/env python3
"""Run repository-owned CI commands before publishing an agent candidate.

No network API, credentials, reviewer or merge authority is provided here.
The ignored receipt proves local execution only. Configuration is trusted code,
just like package.json; never run a fork's configuration with privileged env.
"""
from __future__ import annotations

import argparse
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager, suppress
import fnmatch
import hashlib
import hmac
import json
import os
from pathlib import Path
import platform
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from typing import Callable, NamedTuple

SCHEMA = "agent-check/v1"
STATE = ".ai/agent-checks"
LAYOUT_RECOVERY = f"{STATE}/layout-recovery.json"
MAX_LAYOUT_RECOVERY_BYTES = 32 * 1024 * 1024
GIT_TIMEOUT = 30
EVIDENCE_GIT = ("git", "-c", "core.fsmonitor=false")
# Owner check/environment names cannot shadow framework stability failures.
INTERNAL_STABILITY_IDS = {"input-stability", "context-stability", "dependency-stability"}

SOURCE_SCOPE_POLICY = ".ai/source-scope-policy.json"
SOURCE_SCOPE_PIN = "AGENT_SOURCE_SCOPE_SHA256"
SOURCE_SCOPE_REPOSITORY = "AGENT_SOURCE_SCOPE_REPOSITORY"
SOURCE_SCOPE_EXIT = 4


class SourceScopeError(ValueError):
    """Content is outside this runner's qualified scope; never a cached PASS."""

    metadata_reason: str | None = None


_SOURCE_SCOPE_METADATA_REASONS = frozenset({
    "unqualified Git metadata alias", "missing Git control metadata", "unqualified Git control metadata",
    "no qualified no-follow metadata reader", "Git control metadata changed",
    "no qualified descriptor metadata reader", "Git metadata directory bound exceeded",
    "Git metadata entry bound exceeded", "Git metadata directory changed",
    "Git metadata aliases require a qualified adapter", "unqualified symbolic HEAD route",
    "symbolic HEAD route bound exceeded", "unqualified Git directory pointer",
    "unqualified linked-worktree control namespace", "unqualified linked-worktree metadata",
    "unqualified linked-worktree topology", "linked-worktree ownership differs",
    "Git config includes require a qualified metadata adapter",
    "Git object alternates require a qualified metadata adapter",
    "source-scope ownership ancestry is ambiguous", "source-scope ownership ancestry bound exceeded",
    "Git common-directory routing requires a qualified adapter",
    "Git work-tree redirection requires a qualified adapter",
})


def _source_scope_failure(error: BaseException) -> SourceScopeError:
    """Expose only closed static diagnostics, never exception paths or bytes."""
    reason = (error.args[0] if type(error) is ValueError and len(error.args) == 1
              and type(error.args[0]) is str and error.args[0] in _SOURCE_SCOPE_METADATA_REASONS else None)
    detail = ": " + reason if reason is not None else ""
    held = SourceScopeError("source-scope metadata unavailable" + detail + "; content reads held")
    held.metadata_reason = reason
    return held


def _source_scope_exists(path: Path) -> bool:
    """An inaccessible declaration is unknown, never evidence of absence."""
    try:
        path.lstat()
        return True
    except FileNotFoundError:
        return False
    except OSError:
        raise ValueError("source-scope metadata unavailable") from None


def _source_scope_resolved_path(path: Path) -> Path:
    """Resolve raw components; a symlink cycle before .. is still a cycle."""
    try:
        return path.resolve(strict=True)
    except FileNotFoundError:
        # Keep absent/dangling observations. The original path is used for
        # payload I/O, so a missing intermediate component cannot open data.
        return path.resolve()


def _source_scope_roots(root: Path) -> tuple[list[Path], bool]:
    """Retain lexical declarations; qualify physical controls outer-owner first."""
    lexical = Path(os.path.abspath(root))
    routes = []
    # Resolving directory names must not erase an enclosing lexical policy.
    # Conversely, an alias must not hide the actual owner's enclosing policy.
    # Resolve the raw request: normpath first changes symlink/.. semantics.
    for path in dict.fromkeys((lexical, _source_scope_resolved_path(root))):
        roots = []
        for parent in (path, *path.parents):
            if _source_scope_exists(parent / SOURCE_SCOPE_POLICY):
                return [], True
            if _source_scope_exists(parent / ".git"):
                roots.append(parent.resolve())
        routes.append(list(dict.fromkeys(reversed(roots))))
    owners = dict.fromkeys(owner for route in routes for owner in route)
    if len(owners) > 256:
        raise ValueError("source-scope ownership ancestry bound exceeded")
    before: dict[Path, set[Path]] = {owner: set() for owner in owners}
    for route in routes:
        for outer, inner in zip(route, route[1:]):
            before[inner].add(outer)
    ordered = []
    while before:
        available = next((owner for owner, required in before.items() if not required), None)
        if available is None:
            raise ValueError("source-scope ownership ancestry is ambiguous")
        ordered.append(available)
        del before[available]
        for required in before.values():
            required.discard(available)
    # Any committed enclosing declaration holds before inner control bytes.
    # The .git marker itself is deliberately not resolved; aliases still hold.
    return ordered, False


def _source_scope_control_metadata(path: Path, *, optional: bool = False):
    """Check a control file without opening it or any aliased payload."""
    for parent in path.parents:
        if parent.is_symlink():
            raise ValueError("unqualified Git metadata alias")
    try:
        before = path.lstat()
    except FileNotFoundError:
        if optional:
            return None
        raise ValueError("missing Git control metadata") from None
    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size > 65536:
        raise ValueError("unqualified Git control metadata")
    return before


def _source_scope_control_bytes(path: Path, *, optional: bool = False) -> bytes | None:
    """Read bounded verified control metadata, never an alias/include target."""
    read = _source_scope_control_read(path, optional=optional)
    return None if read is None else read[0]


def _source_scope_control_read(path: Path, *, optional: bool = False) -> tuple[bytes, tuple] | None:
    """Return verified control bytes with the descriptor identity they were read from."""
    before = _source_scope_control_metadata(path, optional=optional)
    if before is None:
        return None
    if not hasattr(os, "O_NOFOLLOW"):
        raise ValueError("no qualified no-follow metadata reader")
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0))
    try:
        opened = os.fstat(descriptor)
        if (opened.st_dev, opened.st_ino, opened.st_mode, opened.st_nlink) != (
                before.st_dev, before.st_ino, before.st_mode, 1):
            raise ValueError("Git control metadata changed")
        data = os.read(descriptor, 65537)
        after = os.fstat(descriptor)
        if (len(data) > 65536 or (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
                after.st_size, after.st_mtime_ns, after.st_ctime_ns)):
            raise ValueError("Git control metadata changed")
        return data, (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns)
    finally:
        os.close(descriptor)


def _source_scope_alias_metadata(path: Path) -> None:
    """Bounded descriptor-only alias check; never read Git object payload bytes."""
    if not hasattr(os, "O_DIRECTORY") or not hasattr(os, "O_NOFOLLOW"):
        raise ValueError("no qualified descriptor metadata reader")
    count = 0
    def visit(descriptor, depth):
        nonlocal count
        if depth > 128:
            raise ValueError("Git metadata directory bound exceeded")
        before = os.fstat(descriptor)
        with os.scandir(descriptor) as entries:
            for entry in entries:
                count += 1
                if count > 100000:
                    raise ValueError("Git metadata entry bound exceeded")
                details = entry.stat(follow_symlinks=False)
                if stat.S_ISDIR(details.st_mode):
                    child = os.open(entry.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                                    dir_fd=descriptor)
                    try:
                        opened = os.fstat(child)
                        if (opened.st_dev, opened.st_ino) != (details.st_dev, details.st_ino):
                            raise ValueError("Git metadata directory changed")
                        visit(child, depth + 1)
                    finally:
                        os.close(child)
                elif not stat.S_ISREG(details.st_mode) or details.st_nlink != 1:
                    raise ValueError("Git metadata aliases require a qualified adapter")
        after = os.fstat(descriptor)
        if (before.st_dev, before.st_ino, before.st_mtime_ns, before.st_ctime_ns) != (
                after.st_dev, after.st_ino, after.st_mtime_ns, after.st_ctime_ns):
            raise ValueError("Git metadata directory changed")
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        visit(descriptor, 0)
    finally:
        os.close(descriptor)


def _source_scope_head_chain(gitdir: Path, common: Path) -> tuple | None:
    """Bound symbolic HEAD to checked ref namespaces, never other worktrees.

    Returns a cache-key observation (path, bytes, descriptor identity per hop)
    only when every hop has Git's exact written form and the route ends in a
    loose object id; otherwise None. The observation never selects what Git
    probes: Git resolves HEAD itself and must agree before an answer is kept.
    The hold decisions below are unchanged from the uncached guard.
    """
    path = gitdir / "HEAD"
    read = _source_scope_control_read(path)
    route = []
    exact = True
    for _ in range(32):
        if read is None:
            return None  # A missing loose ref may resolve through checked packed refs.
        raw, identity = read
        route.append((str(path), raw, identity))
        text = raw.decode("utf-8").strip()
        if re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", text):
            # Exact form only: 40/64 lowercase hex and at most one newline.
            exact = exact and re.fullmatch(rb"(?:[0-9a-f]{40}|[0-9a-f]{64})\n?", raw) is not None
            return tuple(route) if exact else None
        if not text.startswith("ref: refs/"):
            raise ValueError("unqualified symbolic HEAD route")
        reference = text[5:]
        parts = reference.split("/")
        if (any(part in ("", ".", "..") for part in parts)
                or any(ord(char) < 32 or ord(char) == 127 for char in reference)
                or "\\" in reference):
            raise ValueError("unqualified symbolic HEAD route")
        exact = exact and raw in (b"ref: " + reference.encode("utf-8"), b"ref: " + reference.encode("utf-8") + b"\n")
        # Git keeps these namespaces private to the current linked worktree.
        private = reference.startswith(("refs/bisect/", "refs/worktree/", "refs/rewritten/"))
        path = (gitdir if private else common) / reference
        read = _source_scope_control_read(path, optional=True)
    raise ValueError("symbolic HEAD route bound exceeded")


def _source_scope_pointer_path(parent: Path, target: str) -> Path:
    """Reject raw control aliases before normalization can erase their route."""
    requested = parent / target
    for path in (requested, *requested.parents):
        if path.is_symlink():
            raise ValueError("unqualified Git metadata alias")
    return requested.resolve(strict=True)


def _source_scope_git_controls(root: Path) -> tuple | None:
    """Reject config indirections BEFORE native Git can interpret their targets.

    These repeated observations are not an atomic filesystem/host guarantee.
    Independently pinned owning scope inputs refuse before this metadata route.
    Returns this call's control observation when HEAD ends in a loose object id.
    """
    marker = root / ".git"
    if stat.S_ISDIR(marker.lstat().st_mode):
        gitdir = marker
        common = gitdir
        # Git honours a commondir file here and would read refs, objects and
        # config elsewhere; that routing is not modeled, so it holds.
        if _source_scope_exists(gitdir / "commondir"):
            raise ValueError("Git common-directory routing requires a qualified adapter")
    else:
        raw = _source_scope_control_bytes(marker)
        if raw is None or not raw.startswith(b"gitdir: ") or len(raw.splitlines()) != 1:
            raise ValueError("unqualified Git directory pointer")
        target = raw.decode("utf-8").strip()[8:]
        gitdir = _source_scope_pointer_path(root, target)
        # Qualify the standard control namespace before opening anything at the
        # pointer target. Arbitrary directories are not metadata read grants.
        if gitdir.parent.name != "worktrees" or not gitdir.parent.parent.name.endswith(".git"):
            raise ValueError("unqualified linked-worktree control namespace")
        common_raw = _source_scope_control_bytes(gitdir / "commondir")
        if common_raw is None or len(common_raw.splitlines()) != 1:
            raise ValueError("unqualified linked-worktree metadata")
        common = _source_scope_pointer_path(gitdir, common_raw.decode("utf-8").strip())
        # Only the standard linked-worktree topology is qualified here. An
        # arbitrary Git pointer must not expand this metadata read boundary.
        if gitdir.parent.name != "worktrees" or gitdir.parent.parent != common:
            raise ValueError("unqualified linked-worktree topology")
        backpointer = _source_scope_control_bytes(gitdir / "gitdir")
        if backpointer is None or _source_scope_pointer_path(gitdir, backpointer.decode("utf-8").strip()) != marker:
            raise ValueError("linked-worktree ownership differs")
    configs = []
    for path in (common / "config", gitdir / "config.worktree"):
        raw = _source_scope_control_bytes(path, optional=True)
        if raw is not None and re.search(rb"\[\s*include", raw, re.IGNORECASE):
            raise ValueError("Git config includes require a qualified metadata adapter")
        # core.worktree moves Git's content operations to another tree.
        if raw is not None and re.search(rb"^\s*worktree\s*(=|$)", raw, re.IGNORECASE | re.MULTILINE):
            raise ValueError("Git work-tree redirection requires a qualified adapter")
        configs.append(raw)
    # Native Git must not follow alternate-object routing from this probe.
    if _source_scope_exists(common / "objects/info/alternates"):
        raise ValueError("Git object alternates require a qualified metadata adapter")
    for directory in dict.fromkeys((common, gitdir)):
        for leaf in ("packed-refs", "shallow"):
            _source_scope_control_metadata(directory / leaf, optional=True)
        # The fixed metadata probe disables graft interpretation independently;
        # static graft aliases also hold without opening any graft contents.
        _source_scope_control_metadata(directory / "info/grafts", optional=True)
    route = _source_scope_head_chain(gitdir, common)
    # Native fixed-argv tree metadata probes may access refs, loose objects or
    # pack/index metadata. Reject static external aliases before any such Git
    # access. No file in these directories is opened for content by this walk.
    for path in (common / "refs", common / "objects"):
        _source_scope_alias_metadata(path)
    private_refs = gitdir / "refs"
    if gitdir != common and _source_scope_exists(private_refs):
        _source_scope_alias_metadata(private_refs)
    # Ref storage this resolver does not model is never a cache key; the
    # uncached HEAD probe (Git authoritative) still applies.
    if route is None or any(_source_scope_exists(directory / "reftable")
                            for directory in dict.fromkeys((common, gitdir))) or any(
            raw is not None and re.search(rb"refstorage", raw, re.IGNORECASE) for raw in configs):
        return None
    return (str(root), str(gitdir), str(common), tuple(configs), route)


# Undeclared answers, keyed by this call's complete control observation:
# owner/control paths, config bytes and every exact HEAD route hop (bytes plus
# descriptor identity) ending in a loose commit id. Git is authoritative: it
# resolves HEAD^{commit} itself and the probe lists that id. An answer is kept
# only when Git's id equals the observed id before and after the probe and the
# observation is unchanged; any mismatch is uncached. Every call still re-runs
# pins, enclosing declarations, control checks and the alias walk. Declared,
# unborn, packed-only, inexact and unmodeled routes use the uncached HEAD probe.
_SOURCE_SCOPE_UNDECLARED_TREES: set = set()


def _source_scope_observation_unchanged(observation: tuple) -> bool:
    """Cheap post-probe re-observation of the config bytes and HEAD route."""
    try:
        gitdir, common = Path(observation[1]), Path(observation[2])
        configs = tuple(_source_scope_control_bytes(path, optional=True)
                        for path in (common / "config", gitdir / "config.worktree"))
        return configs == observation[3] and _source_scope_head_chain(gitdir, common) == observation[-1]
    except (OSError, ValueError, TypeError, RuntimeError):
        return False


def _source_scope_tree_declared(owner: Path, environment: dict, timeout: int,
                                observation: tuple | None = None) -> bool:
    """Use fixed metadata probes; distinguish a verified unborn branch from failure."""
    key = None if observation is None else (observation, tuple(sorted(environment.items())))
    if key is not None and key in _SOURCE_SCOPE_UNDECLARED_TREES:
        return False
    def metadata(*arguments):
        return subprocess.run(["git", "--no-replace-objects", "-c", "protocol.allow=never", *arguments],
                              cwd=owner, env=environment, capture_output=True, timeout=timeout, check=False)
    def resolved_commit():
        result = metadata("rev-parse", "--verify", "--quiet", "HEAD^{commit}")
        output = result.stdout
        if result.returncode == 0 and re.fullmatch(rb"(?:[0-9a-f]{40}|[0-9a-f]{64})\n", output):
            return output[:-1].decode("ascii")
        return None
    commit = None
    if observation is None:
        result = metadata("ls-tree", "-z", "HEAD", "--", SOURCE_SCOPE_POLICY)
    else:
        # Git, not this resolver, selects the commit that is listed.
        commit = resolved_commit()
        result = (metadata("ls-tree", "-z", commit, "--", SOURCE_SCOPE_POLICY) if commit is not None
                  else subprocess.CompletedProcess([], 1, b"", b""))
    if result.stdout:
        return True
    if result.returncode == 0:
        if _source_scope_nested_tree_declared(owner, environment, timeout, commit or "HEAD"):
            return True
        if (observation is not None and key is not None
                and commit == observation[-1][-1][1].rstrip(b"\n").decode("ascii")
                and resolved_commit() == commit
                and _source_scope_observation_unchanged(observation)):
            if len(_SOURCE_SCOPE_UNDECLARED_TREES) >= 256:
                _SOURCE_SCOPE_UNDECLARED_TREES.clear()
            _SOURCE_SCOPE_UNDECLARED_TREES.add(key)
        return False
    if commit is not None:
        raise ValueError("source-scope metadata unavailable")  # Git resolved it but cannot list it.
    head = metadata("rev-parse", "--verify", "--quiet", "HEAD")
    symbolic = metadata("symbolic-ref", "--quiet", "HEAD")
    ref = symbolic.stdout.decode("utf-8").strip()
    unborn = (head.returncode != 0 and symbolic.returncode == 0
              and ref.startswith("refs/heads/") and "\0" not in ref and "\n" not in ref
              and metadata("check-ref-format", ref).returncode == 0
              and metadata("show-ref", "--verify", "--quiet", ref).returncode == 1)
    if not unborn:
        raise ValueError("source-scope metadata unavailable")
    return False


SOURCE_SCOPE_WALK_MAX_ENTRIES = 2_000_000
_SOURCE_SCOPE_UNDECLARED_WORKTREES: set = set()
# Bound at import: this names-only walk opens directories, never files.
_WALK_OPEN, _WALK_SCANDIR, _WALK_CLOSE = os.open, os.scandir, os.close


def _source_scope_nested_tree_declared(owner: Path, environment: dict, timeout: int, revision: str) -> bool:
    """List committed names only; any nested policy path declares the owner."""
    result = subprocess.run(["git", "--no-replace-objects", "-c", "protocol.allow=never",
                             "ls-tree", "-r", "-z", "--name-only", revision],
                            cwd=owner, env=environment, capture_output=True, timeout=timeout, check=False)
    if result.returncode != 0:
        raise ValueError("source-scope metadata unavailable")
    suffix = b"/" + SOURCE_SCOPE_POLICY.encode()
    return any(name.endswith(suffix) for name in result.stdout.split(b"\0"))


def _source_scope_nested_working(owner: Path, environment: dict, timeout: int) -> bool:
    """Walk names and link metadata only; nested declarations hold the whole owner.

    A subfolder with its own policy, or a nested repository whose metadata is
    declared or cannot be qualified, holds validation of the enclosing owner:
    its commands could otherwise read that subfolder. No file is opened. The
    undeclared answer is reused within a process only until a recipe or
    check command runs, which may add nested owners (installs). It is not
    an atomic snapshot. Over-bound or unreadable trees hold (fail closed).
    """
    key = owner.resolve()
    if key in _SOURCE_SCOPE_UNDECLARED_WORKTREES:
        return False
    remaining = SOURCE_SCOPE_WALK_MAX_ENTRIES
    flags = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0)
    stack = [owner]
    while stack:
        directory = stack.pop()
        # The final component is opened without following a link. Earlier
        # components are re-resolved by name; only names are listed here.
        descriptor = _WALK_OPEN(directory, flags)
        try:
            listed = []
            with _WALK_SCANDIR(descriptor) as entries:
                for entry in entries:
                    remaining -= 1  # charged before an entry is retained
                    if remaining < 0:
                        raise ValueError("Git metadata entry bound exceeded")
                    listed.append((entry.name, entry.is_dir(follow_symlinks=False)))
        finally:
            _WALK_CLOSE(descriptor)
        for name, is_directory in listed:
            if name == ".git":
                if directory == owner:
                    continue
                # A nested repository is qualified exactly like the owner.
                _source_scope_git_controls(directory)
                if _source_scope_tree_declared(directory, environment, timeout):
                    return True
                continue
            if name == ".ai" and directory != owner:
                # Any .ai entry (directory, link or file) is resolved like the
                # ancestor check does; a linked policy outside the owner counts.
                if _source_scope_exists(directory / SOURCE_SCOPE_POLICY):
                    return True
            if is_directory:
                stack.append(directory / name)
    if len(_SOURCE_SCOPE_UNDECLARED_WORKTREES) >= 256:
        _SOURCE_SCOPE_UNDECLARED_WORKTREES.clear()
    _SOURCE_SCOPE_UNDECLARED_WORKTREES.add(key)
    return False


def _source_scope_git_environment() -> dict:
    """Forward only runtime context to non-authorizing local Git metadata probes."""
    names = {"PATH", "HOME", "USER", "LOGNAME", "LANG", "LANGUAGE", "LC_ALL", "LC_CTYPE", "TZ",
             "TMPDIR", "TMP", "TEMP", "SystemRoot", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT"}
    environment = {key: os.environ[key] for key in names if key in os.environ}
    environment.update({"GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": "", "GIT_TERMINAL_PROMPT": "0",
                        "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
                        "GIT_GRAFT_FILE": os.devnull})
    return environment


def source_scope_declared(root: Path) -> bool:
    """Check enclosing policy declarations and safely bounded Git metadata."""
    if SOURCE_SCOPE_PIN in os.environ or SOURCE_SCOPE_REPOSITORY in os.environ:
        return True
    try:
        roots, declared = _source_scope_roots(root)
    except (OSError, ValueError, TypeError, RuntimeError) as error:
        raise _source_scope_failure(error) from None
    if declared:
        return True
    # Probe-only environment: inherited Git tracing/config/executable routing
    # must not cause reads or side writes before this non-authorizing hold.
    # Normal owner git_environment()/writers retain their existing behavior.
    environment = _source_scope_git_environment()
    for owner in roots:
        try:
            observation = _source_scope_git_controls(owner)
            if _source_scope_tree_declared(owner, environment, GIT_TIMEOUT, observation):
                return True
            if _source_scope_nested_working(owner, environment, GIT_TIMEOUT):
                return True
        except (OSError, ValueError, TypeError, RuntimeError, subprocess.SubprocessError) as error:
            raise _source_scope_failure(error) from None
    return False


def validate_source_scope_policy(raw: bytes, *, expected_sha256: str, repository: str) -> dict:
    """Validate already trusted compiled bytes; this never grants execution scope."""
    if (not isinstance(expected_sha256, str) or not re.fullmatch(r"[a-f0-9]{64}", expected_sha256)
            or expected_sha256 == "0" * 64 or not isinstance(repository, str)
            or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository)
            or not isinstance(raw, bytes) or len(raw) > 16384 or sha(raw) != expected_sha256):
        raise SourceScopeError("source-scope policy differs from independent owner pins")
    def pairs(items):
        value = {}
        for key, item in items:
            if key in value:
                raise SourceScopeError("duplicate source-scope policy field")
            value[key] = item
        return value
    try:
        policy = json.loads(raw, object_pairs_hook=pairs,
                            parse_constant=lambda _: (_ for _ in ()).throw(SourceScopeError("invalid scope number")))
        if (not isinstance(policy, dict)
                or set(policy) != {"schema_version", "repository", "scope", "allowed_paths", "protected_paths"}
                or type(policy["schema_version"]) is not int or policy["schema_version"] != 1
                or policy["repository"] != repository or policy["scope"] != "source-only"):
            raise SourceScopeError("source-scope policy identity or fields differ")
        for field in ("allowed_paths", "protected_paths"):
            values = policy[field]
            if (not isinstance(values, list) or not values or len(values) > 256
                    or any(not isinstance(value, str) or not value or len(value) > 500
                           or value.startswith("/") or "\\" in value or "\0" in value
                           or any(ord(character) < 32 or ord(character) == 127 for character in value)
                           or any(part in ("", ".", "..") for part in value.removesuffix("/").split("/"))
                           or any(character in value for character in "*?[]\r\n") for value in values)
                    or len(set(values)) != len(values)):
                raise SourceScopeError("source-scope paths must be unique bounded literal paths")
            for value in values:
                value.encode("utf-8")
    except (ValueError, TypeError, UnicodeError, RecursionError):
        raise SourceScopeError("source-scope compiled policy invalid") from None
    return policy


def require_source_scope(root: Path) -> None:
    """Refuse broad validation without opening even the working policy file.

    The fixed declaration or independent owner pin is a hold, never an allow
    switch. A future projection must verify trusted compiled policy bytes and
    physical absence of opaque objects before any restricted-scope execution.
    """
    if source_scope_declared(root):
        raise SourceScopeError("source-scope requires a reviewed isolated projection; full validation held")


def require_content_path_scope(path: Path) -> None:
    """Check lexical and resolved owners before any linked payload is opened."""
    if SOURCE_SCOPE_PIN in os.environ or SOURCE_SCOPE_REPOSITORY in os.environ:
        raise SourceScopeError("source-scope content reads require a reviewed isolated projection")
    requested = path.absolute()
    require_source_scope(requested.parent)
    try:
        parent = _source_scope_resolved_path(requested.parent)
        selected = _source_scope_resolved_path(requested)
        if selected.parent != parent:
            require_source_scope(selected.parent)
        try:
            details = selected.stat()
        except FileNotFoundError:
            return  # Preserve legacy absent/dangling input state observations.
        if stat.S_ISDIR(details.st_mode):
            require_source_scope(selected)
    except SourceScopeError:
        raise
    except (OSError, ValueError, TypeError, RuntimeError) as error:
        raise _source_scope_failure(error) from None


def _write_route_stays_inside(requested: Path, owners: list[Path]) -> bool:
    """Resolve the target and its parent against every owner's resolved tree.

    The parent receives the temporary file and the replaced entry, so a leaf
    that links back inside does not make an outside parent safe.
    """
    routes = [_source_scope_resolved_path(route) for route in (requested, requested.parent)]
    roots = [_source_scope_resolved_path(owner) for owner in owners]
    return all(route.is_relative_to(root) for route in routes for root in roots)


def require_write_path_scope(path: Path) -> None:
    """Writes stay inside their lexical owner; reads keep the legacy scope.

    ``require_content_path_scope`` holds only declared owners, so a symlinked
    parent (for example ``.ai/agent-checks``) could route a receipt or cache
    write outside the repository while no owner is declared there. A write
    therefore also resolves against every lexical ``.git`` ancestor: the
    resolved target must stay inside each one's resolved tree. The nearest
    alone is not enough, because a link to another checkout would present
    that checkout as the owner. Paths with no such ancestor keep the previous
    behaviour, and links that stay inside the owner and physically nested
    checkouts still pass.
    """
    require_content_path_scope(path)
    requested = path.absolute()
    try:
        owners = [parent for parent in requested.parents if _source_scope_exists(parent / ".git")]
        if not owners:
            return
        if not _write_route_stays_inside(requested, owners):
            raise SourceScopeError("source-scope write route leaves this owner; writes held")
    except SourceScopeError:
        raise
    except (OSError, ValueError, TypeError, RuntimeError) as error:
        raise _source_scope_failure(error) from None


TOOLS = {
    "git": ["git", "--version"],
    "gh": ["gh", "--version"],
    # Optional Pack Linux source-executor contract; never selected by the
    # portable consumer recipe. Unknown/missing tools remain unavailable.
    "bwrap": ["/usr/bin/bwrap", "--version"],
    "cc": ["/usr/bin/cc", "--version"],
    "python": [sys.executable, "--version"],
    "python3": ["python3", "-I", "-c", """
import hashlib, json, os, sys
from pathlib import Path
path = Path(sys.executable).resolve(strict=True)
identity = hashlib.sha256(os.fsencode(path) + b"\\0")
with path.open("rb") as stream:
    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
        identity.update(chunk)
print(json.dumps([sys.version.split()[0], identity.hexdigest()]))
"""],
    "node": ["node", "--version"],
    "npm": ["npm", "--version"],
    "pnpm": ["pnpm", "--version"],
    "uv": ["uv", "--version"],
    "ruff": [sys.executable, "-m", "ruff", "--version"],
    "go": ["go", "version"],
    "swift": ["swiftc", "--version"],
    "shellcheck": ["shellcheck", "--version"],
    "actionlint": ["actionlint", "--version"],
}


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def encoded(value) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def git_environment(environ: dict | None = None) -> dict:
    # Hooks can export the enclosing repository's locations. An explicit cwd
    # must select this repository, while transport/proxy configuration stays.
    locations = {
        "GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_IMPLICIT_WORK_TREE",
        "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_GRAFT_FILE", "GIT_SHALLOW_FILE", "GIT_PREFIX", "GIT_INTERNAL_SUPER_PREFIX",
        "GIT_QUARANTINE_PATH", "GIT_CONFIG",
    }
    source = os.environ if environ is None else environ
    return {key: value for key, value in source.items() if key not in locations}


_GIT_SIDE_INPUTS_CLEAR: set = set()


def require_git_side_inputs(root: Path) -> None:
    """Hold before Git reads attribute or exclude files from a declared owner.

    core.attributesFile, core.excludesFile and the default user attribute and
    ignore files are read by content-bearing Git commands from outside the
    work tree. A file under a declared owner holds; other locations keep the
    documented unsandboxed limit. Observed once per process and environment.
    """
    environment = git_environment()
    key = (root.resolve(), environment.get("HOME"), environment.get("XDG_CONFIG_HOME"))
    if key in _GIT_SIDE_INPUTS_CLEAR:
        return
    paths = []
    for name in ("core.attributesFile", "core.excludesFile"):
        result = subprocess.run(["git", "config", "--path", "--get", name], cwd=root, env=environment,
                                capture_output=True, timeout=GIT_TIMEOUT, check=False)
        if result.returncode == 0 and result.stdout.strip():
            paths.append(Path(os.fsdecode(result.stdout.strip())))
        elif result.returncode not in (0, 1):
            raise SourceScopeError("source-scope Git side-input metadata unavailable; content reads held")
    if environment.get("XDG_CONFIG_HOME"):
        base = Path(environment["XDG_CONFIG_HOME"])
    elif environment.get("HOME"):
        base = Path(environment["HOME"]) / ".config"
    else:
        base = None
    if base is not None:
        paths += [base / "git" / "attributes", base / "git" / "ignore"]
    for path in paths:
        selected = path if path.is_absolute() else root / path
        try:
            resolved = _source_scope_resolved_path(selected)
            declared = (_source_scope_roots(selected.parent)[1]
                        or _source_scope_roots(resolved.parent)[1])
            if not declared and resolved.exists():
                declared = (source_scope_declared(selected.parent)
                            or (resolved.parent != selected.parent and source_scope_declared(resolved.parent)))
        except FileNotFoundError:
            continue
        except SourceScopeError:
            raise
        except (OSError, ValueError, RuntimeError) as error:
            raise _source_scope_failure(error) from None
        if declared:
            raise SourceScopeError("source-scope Git side input lies in a declared owner; content reads held")
    _GIT_SIDE_INPUTS_CLEAR.add(key)


def git(root: Path, *args: str) -> bytes:
    require_source_scope(root)
    require_git_side_inputs(root)
    if args and args[0] == "diff":
        # Evidence must describe bytes, independently of display-only drivers.
        args = (args[0], "--no-ext-diff", "--no-textconv", "--no-color", *args[1:])
    # Evidence collection must not launch a working-tree watcher after the
    # dependency observations or let a watcher's stat hints hide inputs.
    result = subprocess.run([*EVIDENCE_GIT, *args], cwd=root,
                            env=git_environment(), capture_output=True, timeout=GIT_TIMEOUT, check=True)
    return result.stdout


def execution_environment(item: dict, inherited: dict | None = None, *, extra_env: dict | None = None) -> dict:
    """Use the same effective environment for execution, probes and identity."""
    item_env = {**(extra_env or {}), **item.get("env", {})}  # check configuration wins
    # uv hard-links packages from one shared cache, so setup in another checkout
    # moves the change time of files installed here and fails dependency-stability.
    return {**git_environment(inherited), "CI": "true", "PYTHONDONTWRITEBYTECODE": "1",
            "UV_LINK_MODE": "copy", **item_env}


def check_base_environment(plan: dict, explicit_base: str | None, inherited: dict) -> dict | None:
    """Expose the owning integration base to checks without affecting setup."""
    if explicit_base or not inherited.get("AGENT_CHECK_BASE"):
        return {"AGENT_CHECK_BASE": plan["base_revision"]}
    return None


def private_cache_key(root: Path) -> bytes:
    """Create one ignored private key without exposing inherited secret values."""
    require_source_scope(root)
    path = inside(root, f"{STATE}/environment.key")
    if subprocess.run([*EVIDENCE_GIT, "check-ignore", "-q", str(path.relative_to(root))],
                      cwd=root, env=git_environment(), timeout=GIT_TIMEOUT).returncode:
        raise ValueError(f"ignore {STATE}/environment.key before executing")
    path.parent.mkdir(parents=True, exist_ok=True)
    # Link a complete private temporary file into place atomically. A competing
    # invocation uses the existing key; an unsafe existing path is never replaced.
    if not path.exists() and not path.is_symlink():
        temporary = path.parent / f".environment-key-{os.getpid()}-{secrets.token_hex(8)}"
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(secrets.token_bytes(32))
            try:
                os.link(temporary, path, follow_symlinks=False)
            except FileExistsError:
                print("AGENT-CHECK: reusing concurrently created private cache key")
        finally:
            temporary.unlink(missing_ok=True)
    if path.is_symlink():
        raise ValueError("environment cache key must be a private regular file")
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    with os.fdopen(fd, "rb") as stream:
        for attempt in range(20):
            details = os.fstat(stream.fileno())
            if (not stat.S_ISREG(details.st_mode) or stat.S_IMODE(details.st_mode) != 0o600
                    or details.st_uid != os.getuid()):
                raise ValueError("environment cache key must be an owned private regular file with mode 0600")
            if details.st_nlink == 1:
                break
            # A concurrent publisher briefly owns both the temporary and final names.
            # Keep the same descriptor and require one link before reading any material.
            # Persistent/extra links still fail closed; never replace or repair the key.
            if details.st_nlink != 2 or attempt == 19:
                raise ValueError("environment cache key must be an owned private regular file with mode 0600")
            time.sleep(0.05)
        key = stream.read(33)
    if len(key) != 32:
        raise ValueError("environment cache key is invalid")
    return key


def environment_fingerprint(key: bytes, environ: dict) -> str:
    """Only an aggregate keyed digest may appear in local evidence."""
    return hmac.new(key, encoded(environ), hashlib.sha256).hexdigest()


def inside(root: Path, value: str) -> Path:
    path = root / value
    if Path(value).is_absolute() or not path.resolve().is_relative_to(root):
        raise ValueError(f"path must stay inside the repository: {value}")
    return path


def require_unfiltered_tracked_inputs(root: Path, *, text_checkout_lf: bool = False) -> set[str]:
    """Reject Git metadata that can conceal raw working-file changes."""
    require_source_scope(root)
    require_git_side_inputs(root)
    names = subprocess.run([*EVIDENCE_GIT, "ls-files", "-z"], cwd=root,
                           env=git_environment(), capture_output=True, timeout=GIT_TIMEOUT, check=True).stdout
    attributes = subprocess.run([*EVIDENCE_GIT, "check-attr", "--all", "-z", "--stdin"],
                                input=names, cwd=root, env=git_environment(),
                                capture_output=True, timeout=GIT_TIMEOUT, check=True).stdout.split(b"\0")
    if attributes[-1:] == [b""]:
        attributes.pop()
    if len(attributes) % 3:
        raise ValueError("cannot determine tracked Git filter attributes")
    if any(attributes[i + 1] == b"filter" for i in range(0, len(attributes), 3)):
        raise ValueError("Git filter attributes are unsupported for local validation; "
                         "filtered working files need a raw-input validation adapter")
    flagged = subprocess.run([*EVIDENCE_GIT, "ls-files", "-v", "-z"], cwd=root,
                             env=git_environment(), capture_output=True, timeout=GIT_TIMEOUT, check=True).stdout
    for entry in flagged.split(b"\0"):
        if not entry:
            continue
        if len(entry) < 3 or entry[1:2] != b" ":
            raise ValueError("cannot determine tracked Git index flags")
        tag, path = entry[:1], root / os.fsdecode(entry[2:])
        # Absent skip-worktree entries are normal in a sparse checkout. Existing
        # paths (including dangling symlinks) can carry hidden, unvalidated bytes.
        # Assume-unchanged is unsafe even when a working path has been removed.
        if tag.islower() or (tag == b"S" and os.path.lexists(path)):
            raise ValueError("Git index flags hide tracked working-file changes; "
                             "clear assume-unchanged/skip-worktree on present paths")
    conversions = {b"crlf", b"eol", b"ident", b"working-tree-encoding"}
    # A text declaration alone cannot change canonical bytes on LF checkout.
    # Explicit eol/ident/encoding and all global CRLF cases remain conservative.
    if not text_checkout_lf:
        conversions.add(b"text")
    return {os.fsdecode(attributes[i]) for i in range(0, len(attributes), 3)
            if attributes[i + 1] in conversions}


def directory_state(details: os.stat_result) -> tuple:
    # Reading a directory may update atime, including on every strictatime
    # filesystem scan. Identity, mode and mutation times carry the proof.
    return (details.st_dev, details.st_ino, details.st_mode,
            details.st_mtime_ns, details.st_ctime_ns)


def empty_gitlink_identity(root: Path, name: str) -> str | None:
    require_source_scope(root)
    path = root / name
    # Descriptor enumeration is unavailable on some hosts. The existing
    # unsupported-submodule block remains their conservative fallback.
    if os.scandir not in os.supports_fd:
        return None
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags)
    try:
        details = os.fstat(descriptor)
        before = directory_state(details)
        if not stat.S_ISDIR(details.st_mode) or directory_state(path.lstat()) != before:
            return None
        entries = git(root, "ls-files", "--stage", "-z", "--", name).split(b"\0")
        if len(entries) != 2 or entries[1]:
            return None
        metadata, tracked_name = entries[0].split(b"\t", 1)
        fields = metadata.split()
        if (len(fields) != 3 or fields[0] != b"160000" or fields[2] != b"0"
                or tracked_name != os.fsencode(name)):
            return None
        with os.scandir(descriptor) as scan:
            if next(scan, None) is not None:
                return None
        if (directory_state(os.fstat(descriptor)) != before
                or directory_state(path.lstat()) != before):
            return None
        return fields[1].decode("ascii")
    finally:
        os.close(descriptor)


def require_evidence_route(root: Path, path: Path) -> None:
    """agent-check's own evidence is read only from this owner.

    A leaf link leaving the owner or into a declared owner, or a hard link
    carrying another owner's bytes under this name, holds before the read.
    """
    real_root = root.resolve()
    resolved = path.resolve()
    if not resolved.is_relative_to(real_root):
        raise SourceScopeError("source-scope evidence route leaves this owner; content reads held")
    if resolved != real_root / path.relative_to(root):
        require_content_path_scope(path)
    if resolved.is_file() and resolved.stat().st_nlink != 1:
        raise SourceScopeError("source-scope evidence is hard-linked; content reads held")


def require_routed_read(root: Path, path: Path) -> None:
    """A read routed through a directory link checks the target's owners first."""
    if path.resolve(strict=True) != root.resolve() / path.relative_to(root):
        require_content_path_scope(path)


def raw_tracked_inputs(root: Path) -> dict:
    """Hash physical working bytes independently of Git's stat/index hints."""
    require_source_scope(root)
    algorithm = git(root, "rev-parse", "--show-object-format").decode().strip()
    if algorithm not in {"sha1", "sha256"}:
        raise ValueError("unsupported Git object format for raw-input validation")
    physical_root = root.resolve()
    index_modes = {}
    for index_entry in git(root, "ls-files", "--stage", "-z").split(b"\0"):
        if index_entry:
            metadata, index_name = index_entry.split(b"\t", 1)
            mode, index_identity, index_stage = metadata.decode("ascii").split()
            index_modes[os.fsdecode(index_name)] = (mode, index_stage, index_identity)
    result: dict[str, tuple[str, str]] = {}
    for entry in git(root, "ls-files", "-t", "-z").split(b"\0"):
        if not entry:
            continue
        if len(entry) < 3 or entry[1:2] != b" ":
            raise ValueError("cannot determine tracked raw-input paths")
        name = os.fsdecode(entry[2:])
        path = root / name
        if path.parent.resolve() != physical_root / path.relative_to(root).parent:
            require_content_path_scope(path)
            raise ValueError(f"linked tracked parent: {name}")
        if not os.path.lexists(path):
            index_state = index_modes.get(name)
            if entry[:1] == b"S" and index_state is not None and index_state[:2] == ("160000", "0"):
                result[name] = ("160000-sparse", index_state[2])
            elif entry[:1] != b"S":
                result[name] = ("missing", "")
            continue
        if path.is_symlink():
            mode, content = "120000", os.fsencode(os.readlink(path))
        elif path.is_file():
            named = path.lstat()
            require_routed_read(root, path)
            with os.fdopen(open_qualified_file(physical_root / name), "rb") as stream:
                opened = os.fstat(stream.fileno())
                if not stat.S_ISREG(opened.st_mode) or directory_state(opened) != directory_state(named):
                    raise ValueError(f"tracked input changed before read: {name}")
                content = stream.read()
                if directory_state(os.fstat(stream.fileno())) != directory_state(named):
                    raise ValueError(f"tracked input changed during read: {name}")
            mode = "100755" if opened.st_mode & 0o100 else "100644"
        else:
            # Git creates empty directories for uninitialized submodules. They
            # contain no working bytes; bind their stage-zero gitlink instead.
            # Initialized/nonempty modules still need a recursive raw adapter.
            if path.is_dir() and not path.is_symlink():
                identity = empty_gitlink_identity(root, name)
                if identity is not None:
                    result[name] = ("160000", identity)
                    continue
            raise ValueError("tracked directories/submodules need a raw-input validation adapter")
        digest = hashlib.new(algorithm)
        digest.update(f"blob {len(content)}\0".encode())
        digest.update(content)
        result[name] = (mode, digest.hexdigest())
    return result


def snapshot(root: Path) -> dict:
    require_source_scope(root)
    require_unfiltered_tracked_inputs(root)
    # Include staged AND unstaged edits, additions and deletions. Generated
    # ignored files are not evidence inputs; declare their source/config.
    untracked = {}
    for raw in git(root, "ls-files", "--others", "--exclude-standard", "-z").split(b"\0"):
        if not raw:
            continue
        name = os.fsdecode(raw)
        path = root / name
        if path.is_symlink():
            untracked[name] = sha(b"symlink\0" + os.fsencode(os.readlink(path)))
        elif path.is_file():
            # Git records only the executable bit; bind it like tracked inputs so
            # a helper that loses +x cannot reuse a PASS it can no longer earn.
            kind = b"executable\0" if path.stat().st_mode & 0o111 else b"regular\0"
            require_routed_read(root, path)
            untracked[name] = sha(kind + path.read_bytes())
    # Git records link text, not mutable target contents. Keep normal check
    # execution for linked candidates, but never reuse or save a cached PASS.
    names = set(untracked)
    names.update(os.fsdecode(p) for p in git(root, "ls-files", "-z").split(b"\0") if p)
    symlinks = sorted(name for name in names if (root / name).is_symlink())
    return {
        "head": git(root, "rev-parse", "HEAD").decode().strip(),
        "tree": git(root, "rev-parse", "HEAD^{tree}").decode().strip(),
        "diff": sha(git(root, "diff", "--binary", "HEAD")),
        "index": sha(git(root, "ls-files", "--stage", "-z")),
        "tracked_raw": raw_tracked_inputs(root),
        "untracked": untracked,
        "symlinks": symlinks,
    }


def validate_config_contract(config: dict, root: Path) -> None:
    """Validate the owner recipe contract shared by installer and runner."""
    if (not isinstance(config, dict) or config.get("schema_version") != 1
            or not isinstance(config.get("base"), str) or not config.get("base")):
        raise ValueError("config/agent-checks.json requires schema_version=1 and base")
    if not isinstance(config.get("checks"), list):
        raise ValueError("config/agent-checks.json requires checks")
    identifiers = set()
    for kind in ("checks", "environments"):
        entries = config.get(kind, [])
        if not isinstance(entries, list):
            raise ValueError(f"{kind} must be an array")
        for item in entries:
            if not isinstance(item, dict):
                raise ValueError(f"{kind} entries must be objects")
            identifier = item.get("id", "")
            if not isinstance(identifier, str) or not identifier or identifier in identifiers:
                raise ValueError("check and environment ids must be nonempty and unique")
            if identifier in INTERNAL_STABILITY_IDS:
                raise ValueError(f"{identifier}: reserved validation result id; rename the owner check or environment")
            identifiers.add(identifier)
            cwd = item.get("cwd", ".")
            if not isinstance(cwd, str):
                raise ValueError(f"{identifier}: cwd must be a repository-relative path")
            inside(root, cwd)
            commands = item.get("commands")
            if not isinstance(commands, list) or not commands or not all(
                isinstance(cmd, list) and cmd and all(isinstance(s, str) and s for s in cmd)
                for cmd in commands
            ):
                raise ValueError(f"{identifier}: commands must be nonempty argv arrays")
            if (not isinstance(item.get("paths", ["*"]), list)
                    or any(not isinstance(path, str) for path in item.get("paths", ["*"]))):
                raise ValueError(f"{identifier}: paths must be an array")
            if "cache" in item and (kind != "checks" or not isinstance(item["cache"], bool)):
                raise ValueError(f"{identifier}: cache must be a boolean on a check")
            dotenv_dirs = item.get("dotenv_directories", [])
            if not isinstance(dotenv_dirs, list) or any(
                not isinstance(directory, str) or Path(directory).is_absolute()
                or Path(directory).as_posix() != directory or ".." in Path(directory).parts
                for directory in dotenv_dirs
            ):
                raise ValueError(f"{identifier}: dotenv_directories must name exact repository directories")
            for directory in dotenv_dirs:
                inside(root, directory)
            if kind == "environments":
                outputs = item.get("ready_build_outputs", [])
                if not isinstance(outputs, list) or any(
                    not isinstance(output, str) or Path(output).is_absolute()
                    or Path(output).as_posix() != output or len(Path(output).parts) < 2
                    or {"..", "node_modules"}.intersection(Path(output).parts)
                    for output in outputs
                ):
                    raise ValueError(f"{identifier}: ready_build_outputs must name exact workspace paths")
            ci_sources = item.get("ci_sources", [])
            if not isinstance(ci_sources, list) or any(
                not isinstance(source, dict) or not isinstance(source.get("path"), str)
                or not isinstance(source.get("contains"), str)
                for source in ci_sources
            ):
                raise ValueError(f"{identifier}: ci_sources must be objects with path and contains strings")
            for source in ci_sources:
                inside(root, source["path"])
    environments = {item["id"] for item in config.get("environments", [])}
    for check in config.get("checks", []):
        if check.get("environment") and check["environment"] not in environments:
            raise ValueError(f"unknown environment for {check['id']}")


def config_for(root: Path) -> dict:
    require_source_scope(root)
    config = json.loads(inside(root, "config/agent-checks.json").read_text(encoding="utf-8"))
    validate_config_contract(config, root)
    for check in config.get("checks", []):
        for source in check.get("ci_sources", []):
            text = inside(root, source["path"]).read_text(encoding="utf-8")
            if source["contains"] not in text:
                raise ValueError(f"{check['id']}: CI command changed in {source['path']}; reconcile the local recipe")
    return config


def matches(paths: list[str], patterns: list[str]) -> bool:
    return any(fnmatch.fnmatchcase(path, pattern) for path in paths for pattern in patterns)


def working_tree_matches_base(root: Path, name: str, actual: tuple, baseline: tuple | None) -> bool:
    """Compare to baseline checkout bytes, never clean away a working edit.

    The caller has rejected external filters. Built-in checkout conversions
    (CRLF, ident, encoding) are applied to the immutable base blob, so edits
    hidden by clean conversion still select their owning checks.
    """
    require_source_scope(root)
    if baseline is None or actual[0] == "missing":
        return False
    mode, identity = baseline
    if mode == "160000":
        return actual[1] == identity and actual[0] in {"160000", "160000-sparse"}
    if actual[0] != mode:
        regular = {"100644", "100755"}
        file_mode = git(root, "config", "--type=bool", "--default=true", "--get", "core.filemode").strip()
        symlinks = git(root, "config", "--type=bool", "--default=true", "--get", "core.symlinks").strip()
        if not ((os.name == "nt" and actual[0] in regular and mode in regular and file_mode == b"false")
                or (actual[0] in regular and mode == "120000" and symlinks == b"false")):
            return False
    expected = (git(root, "cat-file", "blob", identity) if mode == "120000" else
                git(root, "cat-file", "--filters", "--path=" + name, identity))
    # raw_tracked_inputs has already validated the repository object format.
    digest = hashlib.new("sha256" if len(identity) == 64 else "sha1")
    digest.update(f"blob {len(expected)}\0".encode())
    digest.update(expected)
    return actual[1] == digest.hexdigest()


def plan_for(root: Path, config: dict, base: str | None = None) -> dict:
    require_source_scope(root)
    # Include conservative potential conversions even when bytes equal the
    # canonical blob (e.g. an expanded ident replaced by literal $Id$).
    autocrlf = git(root, "config", "--default=false", "--get", "core.autocrlf").strip().lower()
    global_conversion = autocrlf not in {b"false", b"no", b"off", b"0", b"input"}
    eol = git(root, "config", "--default=native", "--get", "core.eol").strip().lower()
    lf_checkout = not global_conversion and (eol == b"lf" or (eol == b"native" and os.name != "nt"))
    conversion_paths = require_unfiltered_tracked_inputs(root, text_checkout_lf=lf_checkout)
    ref = base or config["base"]
    base_revision = git(root, "rev-parse", "--verify", f"{ref}^{{commit}}").decode().strip()
    base_sha = git(root, "merge-base", base_revision, "HEAD").decode().strip()
    changed: set[str] = set()
    for command in (("diff", "--no-renames", "--name-only", "-z", base_sha),
                    ("diff", "--cached", "--no-renames", "--name-only", "-z", base_sha),
                    ("ls-files", "--others", "--exclude-standard", "-z")):
        changed.update(os.fsdecode(p) for p in git(root, *command).split(b"\0") if p)
    baseline = {}
    for entry in git(root, "ls-tree", "-r", "--full-tree", "-z", base_sha).split(b"\0"):
        if entry:
            metadata, raw_name = entry.split(b"\t", 1)
            mode, _, identity = metadata.decode().split()
            baseline[os.fsdecode(raw_name)] = (mode, identity)
    working = raw_tracked_inputs(root)
    changed.update(name for name, value in working.items()
                   if (value != baseline.get(name) or name in conversion_paths or global_conversion)
                   and not working_tree_matches_base(root, name, value, baseline.get(name)))
    staged = {os.fsdecode(name) for name in git(
        root, "diff", "--cached", "--no-renames", "--name-only", "-z", "HEAD").split(b"\0") if name}
    mismatches = []
    if staged:
        index = {}
        for entry in git(root, "ls-files", "--stage", "-z").split(b"\0"):
            if not entry:
                continue
            metadata, raw_name = entry.split(b"\t", 1)
            mode, identity, stage = metadata.decode("ascii").split()
            if stage != "0":
                raise ValueError("resolve unmerged Git index entries before validating")
            index[os.fsdecode(raw_name)] = (mode, identity)
        for name in sorted(staged):
            if name not in index:
                path = root / name
                # A directory can occupy a deleted file's name after a valid
                # file-to-directory transition. A file or link still disagrees.
                matches_working = not os.path.lexists(path) or (not path.is_symlink() and path.is_dir())
            else:
                actual = working.get(name)
                # An uninitialized Gitlink may have no working directory.
                # Preserve the existing rule to bind its index and avoid reuse.
                matches_working = actual is not None and (
                    (index[name][0] == "160000" and actual[0] in {"missing", "160000-sparse"}
                     and (actual[0] == "missing" or actual[1] == index[name][1]))
                    or (actual == index[name] and name not in conversion_paths and not global_conversion)
                    or working_tree_matches_base(root, name, actual, index[name]))
            if not matches_working:
                mismatches.append(name)
    paths = sorted(changed)
    # Owners explicitly declare global inputs in each recipe. Framework-only
    # changes must not implicitly install/build every application in the repo.
    checks = []
    for check in config.get("checks", []):
        patterns = check.get("paths", ["*"])
        if not matches(paths, patterns):
            continue
        check = dict(check)
        if check.get("append_changed_paths"):
            affected = [p for p in paths if matches([p], patterns)]
            selected = affected if all(inside(root, p).is_file() for p in affected) else []
            # Deleted workflows require checking remaining callers; no args
            # lets actionlint validate that remaining workflow graph.
            check["commands"] = [cmd + selected for cmd in check["commands"]]
        checks.append(check)
    needed = {c.get("environment") for c in checks}
    return {"base": base_sha, "base_revision": base_revision, "paths": paths, "checks": checks,
            "staged_worktree_mismatches": mismatches,
            "environments": [e for e in config.get("environments", []) if e["id"] in needed],
            "review_paths": [p for p in paths if matches([p], config.get("review_paths", []))],
            "tool_requirements": config.get("tool_requirements", {})}


def tool_contexts(items: list[dict], requirements=()) -> set[tuple[str, str, str]]:
    # Keep the framework interpreter; explicit tool contexts retain owner pins.
    contexts = {("python", ".", "{}")}
    for item in items:
        for name in item.get("tools", []):
            contexts.add((name, str(Path(item.get("cwd", "."))), encoded(item.get("env", {})).decode()))
    # A required tool with no selected context still needs a root probe.
    present = {context[0] for context in contexts}
    contexts.update((name, ".", "{}") for name in requirements if name not in present)
    return contexts


def tool_context_key(name: str, cwd: str, env_json: str) -> str:
    key = name if cwd == "." and env_json == "{}" else f"{name}@{cwd}"
    return key + "#" + sha(env_json.encode())[:12] if env_json != "{}" else key


def versions(root: Path, plan: dict, inherited: dict | None = None) -> dict:
    # Corepack/pyenv and similar shims select versions from their working
    # directory. Probe each distinct execution context, never the caller's cwd.
    require_source_scope(root)
    contexts = tool_contexts([*plan["checks"], *plan["environments"]], plan.get("tool_requirements", {}))
    result = {"platform": platform.platform()}
    for name, cwd, env_json in sorted(contexts):
        if name not in TOOLS:
            raise ValueError(f"unknown tool fingerprint: {name}")
        declared_env = json.loads(env_json)
        key = tool_context_key(name, cwd, env_json)
        env = execution_environment({"env": declared_env}, inherited)
        try:
            directory = inside(root, cwd)
            proc = subprocess.run(TOOLS[name], cwd=directory, env=env,
                                  capture_output=True, text=True, timeout=15)
            result[key] = (proc.stdout or proc.stderr).strip() if proc.returncode == 0 else "unavailable"
            if name == "python3" and proc.returncode == 0:
                version, interpreter_digest = json.loads(proc.stdout)
                search_path = os.pathsep.join(str(directory / entry) for entry in os.get_exec_path(env))
                launcher = shutil.which("python3", path=search_path)
                if not launcher or not isinstance(version, str) or not isinstance(interpreter_digest, str) \
                        or not re.fullmatch(r"[0-9a-f]{64}", interpreter_digest):
                    raise ValueError("Python executable unavailable")
                path = Path(launcher).resolve(strict=True)
                if not path.is_file():
                    raise ValueError("Python launcher is not a regular file")
                identity = hashlib.sha256(os.fsencode(path) + b"\0")
                with path.open("rb") as stream:
                    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                        identity.update(chunk)
                result[key] = f"Python {version} ({identity.hexdigest()}, {interpreter_digest})"
        except (OSError, ValueError, TypeError, subprocess.TimeoutExpired):
            result[key] = "unavailable"
    return result


def execute(root: Path, item: dict, inherited: dict | None = None, *, extra_env: dict | None = None) -> dict:
    require_source_scope(root)
    try:
        return _execute(root, item, inherited, extra_env=extra_env)
    finally:
        _SOURCE_SCOPE_UNDECLARED_WORKTREES.clear()


def _execute(root: Path, item: dict, inherited: dict | None, *, extra_env: dict | None = None) -> dict:
    start = time.monotonic()
    status, reason = "passed", "completed"
    env = execution_environment(item, inherited, extra_env=extra_env)
    for command in item["commands"]:
        # Commands may create nested owners (dependency installs): observe the
        # working tree afresh and hold before launching the next command.
        _SOURCE_SCOPE_UNDECLARED_WORKTREES.clear()
        require_source_scope(root)
        print(f"AGENT-CHECK {item['id']}: {json.dumps(command)}", flush=True)
        try:
            proc = subprocess.run(command, cwd=inside(root, item.get("cwd", ".")), env=env,
                                  timeout=item.get("timeout_seconds", 900), check=False)
            if proc.returncode:
                status, reason = "failed", f"exit={proc.returncode}"
                break
        except FileNotFoundError:
            status, reason = "unavailable", "executable or working directory missing"
            break
        except subprocess.TimeoutExpired:
            status, reason = "failed", "timeout"
            break
    return {"id": item["id"], "status": status, "reason": reason,
            "duration_ms": round((time.monotonic() - start) * 1000)}


def changed_tool_contexts(previous: dict, current: dict) -> list[str]:
    # Classify observed availability/output changes; never disclose raw values.
    changed = []
    for name in sorted(previous.keys() | current.keys()):
        if name in previous and name in current and previous[name] == current[name]:
            continue
        if name not in previous:
            transition = "context-added"
        elif name not in current:
            transition = "context-removed"
        elif previous[name] == "unavailable":
            transition = "unavailable-to-available"
        elif current[name] == "unavailable":
            transition = "available-to-unavailable"
        else:
            transition = "available-output-changed"
        context = "platform" if name == "platform" else "tool:" + name
        changed.append(context + "[" + transition + "]")
    return changed


def report_context_change(identifier: str, changed: list[str]) -> None:
    # Optional stderr evidence preserves receipt schemas and old reason strings.
    print("AGENT-CHECK-DIAGNOSTIC " + json.dumps({"id": identifier, "changed": changed}), file=sys.stderr)


def environment_tools(item: dict, tools: dict, plan: dict) -> dict:
    consumers = [check for check in plan["checks"] if check.get("environment") == item["id"]]
    required = plan.get("tool_requirements", {})
    contexts = tool_contexts([item, *consumers], required)
    # A root requirement constrains every selected context of that tool.
    contexts.update(context for context in tool_contexts([*plan["checks"], *plan["environments"]])
                    if context[0] in required)
    keys = {"platform", *(tool_context_key(*context) for context in contexts)}
    return {name: value for name, value in tools.items() if name in keys}


class EnvironmentIdentity(NamedTuple):
    digest: str
    reusable: bool


def environment_digest(root: Path, item: dict, tools: dict, key: bytes, inherited: dict,
                       *, plan: dict | None = None) -> EnvironmentIdentity:
    require_source_scope(root)
    inputs = {}
    for name in item.get("inputs", []):
        path = inside(root, name)
        inputs[name] = sha(path.read_bytes()) if path.is_file() else None
    identity: dict = {"tool_contract": "agent-environment-tools/v2", "recipe": item, "inputs": inputs,
                      "tools": environment_tools(item, tools, plan) if plan is not None else tools,
                      "execution_environment": environment_fingerprint(key, execution_environment(item, inherited))}
    directories = set(item.get("dotenv_directories", []))
    reusable = True
    if directories:
        dotenv = dotenv_directory_identity(root, directories, key)
        identity["dotenv"] = dotenv
        reusable = all(value is not None for value in dotenv.values())
    return EnvironmentIdentity(sha(encoded(identity)), reusable)


def ready_path(root: Path, value: str) -> Path:
    """Keep the declared name local; external links are usable but never cached."""
    require_source_scope(root)
    path = root / value
    if Path(value).is_absolute() or not Path(os.path.abspath(path)).is_relative_to(root):
        raise ValueError(f"path must stay inside the repository: {value}")
    # Preserve filesystem semantics of ".." through a link. Lexical collapse
    # would probe a different readiness target; open_owned rejects external data.
    return path


def missing_ready_paths(root: Path, item: dict) -> list[str]:
    require_source_scope(root)
    return [p for p in item.get("ready_paths", []) if not ready_path(root, p).exists()]


# Tool caches written while checks run; their churn says nothing about the
# installed dependencies and must not force a reinstall on every invocation.
READY_IDENTITY_SKIP = {".cache", ".vite", ".vite-temp", ".vitest", "__pycache__"}
READY_IDENTITY_MAX_ENTRIES = 250_000
READY_IDENTITY_MAX_BYTES = 2_000_000_000
READY_IDENTITY_CONTRACT = "agent-ready-content/v3"


def scan_entries_budget(entries_budget: list[int] | None) -> list[int]:
    if entries_budget is not None:
        return entries_budget
    return [READY_IDENTITY_MAX_ENTRIES]


def output_contains_dependency_root(root: Path, output: Path, *, entries_budget: list[int] | None = None) -> bool:
    """Fail closed when generated output cannot be scanned inside the owner root."""
    if (not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "O_DIRECTORY")
            or os.open not in os.supports_dir_fd or os.scandir not in os.supports_fd):
        return True
    try:
        relative = output.relative_to(root)
    except ValueError:
        return True
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    leaf_flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0)
    root_fd = -1
    output_fd = -1
    frames: list[dict[str, object]] = []
    budget = scan_entries_budget(entries_budget)

    class UnsafeOutputScan(ValueError):
        pass

    def close_frame(frame: dict[str, object]) -> None:
        descriptor = frame["fd"]
        if isinstance(descriptor, int) and descriptor != -1:
            os.close(descriptor)
            frame["fd"] = -1

    def directory_state(details: os.stat_result) -> tuple[int, ...]:
        return (details.st_dev, details.st_ino, details.st_mode, details.st_size,
                details.st_mtime_ns, details.st_ctime_ns)

    def directory_membership(descriptor: int) -> list[str]:
        entries: list[str] = []
        with os.scandir(descriptor) as stream:
            for entry in stream:
                if len(entries) >= READY_IDENTITY_MAX_ENTRIES:
                    raise ValueError("generated output exceeds bounded dependency scan")
                entries.append(entry.name)
        return sorted(entries)

    def scan_entry_is_directory(entry: os.DirEntry) -> bool:
        try:
            details = entry.stat(follow_symlinks=False)
        except OSError:
            raise UnsafeOutputScan() from None
        if stat.S_ISLNK(details.st_mode):
            raise UnsafeOutputScan()
        if stat.S_ISDIR(details.st_mode):
            return True
        if not stat.S_ISREG(details.st_mode) or details.st_nlink != 1:
            raise UnsafeOutputScan()
        return False

    def scan_frame(frame: dict[str, object], visited: set[tuple[int, int]]) -> bool:
        descriptor = frame["fd"]
        assert isinstance(descriptor, int)
        target = os.fstat(descriptor)
        identity = (target.st_dev, target.st_ino)
        if identity in visited:
            close_frame(frame)
            return False
        visited.add(identity)
        children = []
        membership = []
        with os.scandir(descriptor) as stream:
            for entry in stream:
                budget[0] -= 1
                membership.append(entry.name)
                if budget[0] < 0 or entry.name == "node_modules":
                    raise UnsafeOutputScan()
                if scan_entry_is_directory(entry):
                    children.append(entry.name)
        frame["children"] = children
        frame["membership"] = sorted(membership)
        frame["state"] = directory_state(target)
        return True

    def frame_is_stable(frame: dict[str, object], descriptor: int) -> bool:
        return (directory_state(os.fstat(descriptor)) == frame["state"]
                and directory_membership(descriptor) == frame["membership"])

    try:
        root_fd = os.open(root, directory_flags)
        current = os.dup(root_fd)
        try:
            try:
                for part in relative.parts[:-1]:
                    following = os.open(part, directory_flags, dir_fd=current)
                    os.close(current)
                    current = following
                if relative.parts:
                    output_fd = os.open(relative.parts[-1], leaf_flags, dir_fd=current)
                else:
                    output_fd = os.dup(current)
            except FileNotFoundError:
                return False
        finally:
            os.close(current)
        details = os.fstat(output_fd)
        if stat.S_ISREG(details.st_mode):
            return details.st_nlink != 1
        if not stat.S_ISDIR(details.st_mode):
            return True
        frames.append({"fd": output_fd, "children": None, "index": 0})
        output_fd = -1
        visited: set[tuple[int, int]] = set()
        while frames:
            frame = frames[-1]
            descriptor = frame["fd"]
            assert isinstance(descriptor, int)
            if frame["children"] is None:
                if not scan_frame(frame, visited):
                    frames.pop()
                    continue
            frame_children = frame["children"]
            assert isinstance(frame_children, list)
            index = frame["index"]
            assert isinstance(index, int)
            if index >= len(frame_children):
                if not frame_is_stable(frame, descriptor):
                    return True
                close_frame(frame)
                frames.pop()
                continue
            frame["index"] = index + 1
            child_fd = os.open(frame_children[index], directory_flags, dir_fd=descriptor)
            frames.append({"fd": child_fd, "children": None, "index": 0})
    except (OSError, RuntimeError, ValueError):
        return True
    finally:
        for frame in frames:
            close_frame(frame)
        if output_fd != -1:
            os.close(output_fd)
        if root_fd != -1:
            os.close(root_fd)
    return False


def outermost_outputs(paths: set[Path]) -> set[Path]:
    return {output for output in paths if not any(parent in paths for parent in output.parents)}


def ready_identity(root: Path, item: dict, *, key: bytes | None = None) -> str | None:
    """Bind owned dependency bytes, or return None to require fresh execution.

    Same-size writes can retain every timestamp and inode on a coarse-clock
    filesystem. Metadata alone cannot authorize setup or candidate PASS reuse.
    Read only declared ready trees and linked targets inside this owner root.
    External/unsafe links, special files, unsupported descriptor operations and
    bounded-scan exhaustion disable both caches without suppressing checks.
    """
    require_source_scope(root)
    if (not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "O_DIRECTORY")
            or os.open not in os.supports_dir_fd or os.scandir not in os.supports_fd):
        return None
    domain = READY_IDENTITY_CONTRACT.encode("ascii") + b"\0"
    digest = hmac.new(key, domain, hashlib.sha256) if key is not None else hashlib.sha256(domain)
    remaining_entries = READY_IDENTITY_MAX_ENTRIES
    remaining_bytes = READY_IDENTITY_MAX_BYTES
    try:
        dependency_roots = []
        for name in item.get("ready_paths", []):
            parts = Path(name).parts
            if "node_modules" not in parts:
                continue
            # Bind the containing dependency container, not a package target
            # inside it. A linked workspace package may legitimately resolve
            # back into the repository while its generated output is excluded.
            for index, part in enumerate(parts):
                if part != "node_modules":
                    continue
                container = Path(*parts[:index + 1])
                dependency_root = ready_path(root, str(container)).resolve()
                try:
                    dependency_root.relative_to(root)
                except ValueError:
                    return None
                dependency_roots.append(dependency_root)
        build_outputs = set()
        for output in item.get("ready_build_outputs", []):
            declared_output = root / output
            resolved = declared_output.parent.resolve() / declared_output.name
            try:
                relative_output = resolved.relative_to(root)
            except ValueError:
                return None
            # A symlink alias can collapse a workspace path into the installed
            # dependency tree; an exclusion inside that tree would silently
            # omit installed dependency bytes from the readiness hash. Compare
            # physical roots as well as lexical names because node_modules may
            # itself be a link to another in-repository directory.
            if ("node_modules" in relative_output.parts
                    or any(resolved.is_relative_to(dependency_root)
                           for dependency_root in dependency_roots)):
                return None
            build_outputs.add(resolved)
    except SourceScopeError:
        raise  # A scope hold is not an unknown identity that permits execution.
    except (OSError, RuntimeError, ValueError):
        return None
    directory_states: dict[str, tuple[tuple[int, ...], tuple[int, ...], Path]] = {}
    active_directories: set[int] = set()
    discovered_dependency_roots: set[Path] = set()
    reached_build_outputs: set[Path] = set()
    missing_paths: list[Path] = []
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        root_fd = os.open(root, directory_flags)
    except OSError:
        return None

    def state(details: os.stat_result) -> tuple[int, ...]:
        return (details.st_dev, details.st_ino, details.st_mode, details.st_size,
                details.st_mtime_ns, details.st_ctime_ns)

    def named_target(path: Path, entry: tuple[int, ...], target: tuple[int, ...], resolved: Path) -> bool:
        return (state(path.lstat()) == entry and path.resolve(strict=True) == resolved
                and state(path.stat()) == target)

    def names(descriptor: int, *, count: bool) -> list[str]:
        nonlocal remaining_entries
        entries: list[str] = []
        with os.scandir(descriptor) as stream:
            for entry in stream:
                if count:
                    remaining_entries -= 1
                if remaining_entries < 0 or len(entries) >= READY_IDENTITY_MAX_ENTRIES:
                    raise ValueError("dependency directory exceeds bounded identity scan")
                entries.append(entry.name)
        return sorted(entries)

    def open_owned(path: Path) -> tuple[int, Path]:
        # Resolution only inspects link metadata. No file bytes or directory
        # entries are read until the path is proven inside the held owner root.
        resolved = path.resolve(strict=True)
        relative = resolved.relative_to(root)
        descriptor = os.dup(root_fd)
        try:
            for part in relative.parts[:-1]:
                following = os.open(part, directory_flags, dir_fd=descriptor)
                os.close(descriptor)
                descriptor = following
            if not relative.parts:
                return os.dup(descriptor), resolved
            return os.open(relative.parts[-1], os.O_RDONLY | os.O_NOFOLLOW
                           | getattr(os, "O_NONBLOCK", 0), dir_fd=descriptor), resolved
        finally:
            os.close(descriptor)

    def add(relative: str, path: Path, details: os.stat_result) -> bool:
        nonlocal remaining_bytes
        if not (stat.S_ISREG(details.st_mode) or stat.S_ISDIR(details.st_mode)
                or stat.S_ISLNK(details.st_mode)):
            return False
        link = os.readlink(path) if stat.S_ISLNK(details.st_mode) else None
        descriptor, resolved = open_owned(path)
        try:
            target = os.fstat(descriptor)
            if stat.S_ISDIR(target.st_mode):
                # Excluded tool-cache churn must not move the tree's identity.
                row = [relative, "link", link, "dir", stat.S_IMODE(target.st_mode), target.st_ino] if link is not None else [
                    relative, "dir", stat.S_IMODE(target.st_mode), target.st_ino]
                directory_states[relative] = (state(target), state(details), resolved)
                if Path(relative).name == "node_modules":
                    discovered_dependency_roots.add(resolved)
            elif stat.S_ISREG(target.st_mode):
                if target.st_size > remaining_bytes:
                    return False
                content = hashlib.sha256()
                while block := os.read(descriptor, min(1_048_576, remaining_bytes + 1)):
                    remaining_bytes -= len(block)
                    if remaining_bytes < 0:
                        return False
                    content.update(block)
                after = os.fstat(descriptor)
                if state(target) != state(after):
                    return False
                row = [relative, "file", link, stat.S_IMODE(target.st_mode), target.st_size,
                       target.st_mtime_ns, target.st_ino, target.st_ctime_ns, content.hexdigest()]
            else:
                return False
            if not named_target(path, state(details), state(target), resolved):
                return False
            digest.update(encoded(row) + b"\n")
            return True
        finally:
            os.close(descriptor)

    scan_budget = [READY_IDENTITY_MAX_ENTRIES]
    visited: set[Path] = set()
    try:
        root_identity = state(os.fstat(root_fd))[:3]
        for name in item.get("ready_paths", []):
            path = ready_path(root, name)
            try:
                details = path.lstat()
            except FileNotFoundError:
                digest.update(encoded([name, None]) + b"\n")
                missing_paths.append(path)
                continue
            remaining_entries -= 1
            if remaining_entries < 0 or not add(name, path, details):
                return None
            try:
                resolved_ready_path = path.resolve(strict=True)
            except (FileNotFoundError, RuntimeError):
                resolved_ready_path = path
            if resolved_ready_path in build_outputs:
                reached_build_outputs.add(resolved_ready_path)
                if output_contains_dependency_root(root, resolved_ready_path, entries_budget=scan_budget):
                    return None
            # Exit frames keep each ancestor descriptor live until its whole
            # subtree has been inspected. A buffered listing alone is not proof
            # that new or replaced inputs were absent during the content walk.
            stack: list[tuple[Path, str, int | None, tuple[int, ...] | None, list[str] | None]] = (
                [(path, name, None, None, None)] if path.is_dir() else [])
            while stack:
                directory, logical, descriptor, before_state, entries = stack.pop()
                if descriptor is not None:
                    assert before_state is not None and entries is not None
                    target_state, entry_state, real = directory_states[logical]
                    if (state(os.fstat(descriptor)) != before_state
                            or names(descriptor, count=False) != entries
                            or not named_target(directory, entry_state, target_state, real)):
                        return None
                    active_directories.remove(descriptor)
                    os.close(descriptor)
                    continue
                descriptor, real = open_owned(directory)
                active_directories.add(descriptor)
                target_state, entry_state, expected_real = directory_states[logical]
                before_state = state(os.fstat(descriptor))
                if (before_state != target_state or real != expected_real
                        or not named_target(directory, entry_state, target_state, real)):
                    return None
                if real in visited:
                    digest.update(encoded([logical, "seen", str(real)]) + b"\n")
                    active_directories.remove(descriptor)
                    os.close(descriptor)
                    continue
                visited.add(real)
                entries = names(descriptor, count=True)
                if state(os.fstat(descriptor)) != before_state:
                    return None
                stack.append((directory, logical, descriptor, before_state, entries))
                children = []
                for entry in entries:
                    full = directory / entry
                    entry_details = full.lstat()
                    if entry in READY_IDENTITY_SKIP and (stat.S_ISDIR(entry_details.st_mode)
                                                         or stat.S_ISLNK(entry_details.st_mode)):
                        continue
                    # A linked workspace can produce build output during validation.
                    # Match the declared physical path and keep symlinks and installed packages bound.
                    if real / entry in build_outputs and (stat.S_ISDIR(entry_details.st_mode)
                                                          or stat.S_ISREG(entry_details.st_mode)):
                        reached_build_outputs.add(real / entry)
                        if output_contains_dependency_root(root, real / entry, entries_budget=scan_budget):
                            return None
                        continue
                    relative = f"{logical}/{entry}"
                    if not add(relative, full, entry_details):
                        return None
                    if full.is_dir():
                        children.append((full, relative, None, None, None))
                stack.extend(reversed(children))
        if state(root.lstat())[:3] != root_identity or any(os.path.lexists(path) for path in missing_paths):
            return None
        # A linked workspace can expose a nested dependency container that is
        # not named in ready_paths. If a declared build-output exclusion
        # resolves inside any dependency container reached during the walk,
        # that exclusion could omit installed dependency bytes; decline reuse.
        if any(
            output in reached_build_outputs and output.is_relative_to(dependency_root)
            for output in build_outputs
            for dependency_root in discovered_dependency_roots
        ):
            return None
        # Scan only exclusions actually encountered in the dependency walk. An
        # unrelated stale output cannot disqualify an otherwise exact identity.
        # Parent outputs already cover nested outputs, and one shared entry
        # budget bounds the total post-walk scan rather than each output alone.
        # Walk each output's own ancestors instead of comparing it against every
        # other output, which scales as O(n * depth) rather than O(n^2).
        scan_outputs = outermost_outputs(reached_build_outputs)
        for output in scan_outputs:
            if output_contains_dependency_root(root, output, entries_budget=scan_budget):
                return None
        return digest.hexdigest()
    except SourceScopeError:
        raise  # A scope hold is not an unknown identity that permits execution.
    except (OSError, RuntimeError, ValueError):
        # Unknown identity is not missing readiness and is never a cache key.
        return None
    finally:
        for descriptor in active_directories:
            os.close(descriptor)
        os.close(root_fd)


def readiness_status(previous: str | None, current: str | None) -> str:
    """Distinguish observed byte changes from an unavailable comparison.

    Two unknown observations still allow fresh execution without cache reuse.
    A known identity on only one side cannot prove unchanged or changed bytes.
    """
    if previous == current:
        return "passed"
    return "unavailable" if previous is None or current is None else "failed"


def dotenv_identity(root: Path, plan: dict, key: bytes) -> dict[str, str | None]:
    """Keyed digests of ignored .env* files used by checks and setup.

    Frameworks read them during builds and tests, but Git ignores them, so the
    candidate snapshot does not. Keyed so cache files never hold a bare hash.
    """
    require_source_scope(root)
    directories = {"."}
    for item in [*plan["checks"], *plan["environments"]]:
        directories.add(item.get("cwd", "."))
        directories.update(item.get("dotenv_directories", []))
    return dotenv_directory_identity(root, directories, key)


def dotenv_directory_identity(root: Path, directories: set[str], key: bytes) -> dict[str, str | None]:
    require_source_scope(root)
    result: dict[str, str | None] = {}
    budget = [READY_IDENTITY_MAX_ENTRIES, READY_IDENTITY_MAX_BYTES]
    for directory in sorted(directories):
        paths = []
        try:
            with os.scandir(inside(root, directory)) as entries:
                for entry in entries:
                    budget[0] -= 1
                    if budget[0] < 0:
                        result[f"{directory}/.env*"] = None
                        return result
                    if entry.name.startswith(".env"):
                        paths.append(Path(entry.path))
        except OSError:
            result[f"{directory}/.env*"] = None
            continue
        for path in sorted(paths):
            name = path.relative_to(root).as_posix()
            data: bytes | None
            if path.is_symlink():
                budget[0] -= 1
                if budget[0] < 0:
                    result[name] = None
                    continue
                # Bind the link text and what the link resolves to: the
                # framework reads the target's bytes, not the link.
                try:
                    link_data = b"symlink\0" + os.fsencode(os.readlink(path)) + b"\0"
                except OSError:
                    data = b"symlink\0" + unreadable_state(path)
                else:
                    target = dotenv_bytes(path, budget=budget) if path.exists() else b"dangling"
                    data = link_data + target if target is not None else None
            else:
                data = dotenv_bytes(path, budget=budget)
            result[name] = hmac.new(key, data, hashlib.sha256).hexdigest() if data is not None else None
    return result


def unreadable_state(path: Path) -> bytes:
    """What can still be seen of an entry whose contents cannot be read.

    A tool that rewrites or replaces a file cannot keep its inode and ctime,
    so an unreadable file still changes identity when it changes.
    """
    require_content_path_scope(path)
    try:
        details = path.stat() if path.exists() else path.lstat()
    except OSError:
        return b"unreadable\0gone"
    return b"unreadable\0" + encoded([details.st_mode, details.st_size, details.st_mtime_ns,
                                      details.st_ino, details.st_ctime_ns])


def file_digest(path: Path) -> str:
    """SHA-256 of a file read in blocks, or its visible state if unreadable."""
    require_content_path_scope(path)
    try:
        digest = hashlib.sha256()
        with open(path, "rb") as stream:
            for block in iter(lambda: stream.read(1 << 20), b""):
                digest.update(block)
        return digest.hexdigest()
    except OSError:
        return unreadable_state(path).hex()


class UnqualifiedFileRead(ValueError):
    """A payload could not be bound to its qualified file."""


def open_qualified_file(path: Path) -> int:
    return open_qualified_path(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))


def open_qualified_path(path: Path, mode: int) -> int:
    if (not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "O_DIRECTORY")
            or os.open not in os.supports_dir_fd):
        raise UnqualifiedFileRead("no qualified file descriptor reader")
    search_mode = getattr(os, "O_PATH", getattr(os, "O_SEARCH", os.O_RDONLY))
    flags = search_mode | os.O_DIRECTORY | os.O_NOFOLLOW
    parent = os.open(path.anchor, flags)
    try:
        for part in path.parts[1:-1]:
            child = os.open(part, flags, dir_fd=parent)
            os.close(parent)
            parent = child
        return os.open(path.name, mode | os.O_NOFOLLOW, dir_fd=parent)
    finally:
        os.close(parent)


class CheckoutValidation(NamedTuple):
    require_owner: Callable[[], None]
    revoke_receipt: Callable[[], None]


@contextmanager
def _checkout_validation_lock_windows(root: Path, msvcrt) -> Iterator[CheckoutValidation]:
    """Windows checkout lock: an ``msvcrt`` byte lock on a state lock file.

    The POSIX backend locks the qualified checkout directory descriptor;
    Windows has neither ``fcntl`` nor that dir_fd route, so this backend
    locks one byte of ``<STATE>/checkout.lock`` instead. A symlinked lock
    path, or a lock route leaving the owner, fails closed — the same refusal
    shape as the resolver mutex in ``ai-resolve.py``.
    """
    lock_path = root / STATE / "checkout.lock"
    require_write_path_scope(lock_path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    if lock_path.is_symlink():
        raise ValueError("checkout validation lock path is unsafe")
    descriptor = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if os.fstat(descriptor).st_size == 0:
            os.write(descriptor, b"\0")
        # locking() starts at the file offset, which the initializing write advanced.
        os.lseek(descriptor, 0, os.SEEK_SET)
        details = os.fstat(descriptor)
        try:
            msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
        except OSError:
            raise ValueError("another validation or installation owns this checkout") from None

        def require_owner() -> None:
            if not os.path.samestat(lock_path.lstat(), details):
                raise ValueError("checkout validation lock was replaced")

        def revoke_receipt() -> None:
            require_owner()
            receipt = root / STATE / "receipt.json"
            require_write_path_scope(receipt)
            with suppress(FileNotFoundError):
                receipt.unlink()

        require_owner()
        yield CheckoutValidation(require_owner, revoke_receipt)
    finally:
        with suppress(OSError):
            msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
        os.close(descriptor)


@contextmanager
def _checkout_validation_lock_posix(root: Path, fcntl) -> Iterator[CheckoutValidation]:
    """POSIX checkout lock on the qualified checkout directory descriptor."""
    directory_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    descriptor = open_qualified_path(root, directory_flags)
    try:
        details = os.fstat(descriptor)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("another validation or installation owns this checkout") from None

        def require_owner() -> None:
            if not os.path.samestat(root.lstat(), details):
                raise ValueError("checkout validation lock was replaced")

        def revoke_receipt() -> None:
            require_owner()
            with suppress(FileNotFoundError):
                parent = open_qualified_path(root / STATE, directory_flags)
                try:
                    os.unlink("receipt.json", dir_fd=parent)
                finally:
                    os.close(parent)

        require_owner()
        yield CheckoutValidation(require_owner, revoke_receipt)
    finally:
        os.close(descriptor)


@contextmanager
def checkout_validation_lock(root: Path) -> Iterator[CheckoutValidation]:
    """Give one validator or installer exclusive ownership in this worktree.

    POSIX keeps the qualified directory-descriptor lock. Windows has no
    ``fcntl`` (and no dir_fd route), so it uses the ``msvcrt`` byte-lock
    backend instead of failing outright; a platform with neither backend
    still refuses closed.
    """
    try:
        import fcntl
    except ImportError:
        try:
            import msvcrt
        except ImportError:
            raise ValueError("checkout validation requires advisory file locking") from None
        with _checkout_validation_lock_windows(root, msvcrt) as checkout:
            yield checkout
    else:
        with _checkout_validation_lock_posix(root, fcntl) as checkout:
            yield checkout


def require_completed_layout_install(root: Path) -> None:
    """Read private recovery evidence without following links or logging it."""
    path = root / LAYOUT_RECOVERY
    try:
        descriptor = open_qualified_file(path)
    except FileNotFoundError:
        return
    except OSError:
        raise ValueError("invalid layout recovery journal path") from None
    with os.fdopen(descriptor, "rb") as stream:
        details = os.fstat(stream.fileno())
        if not stat.S_ISREG(details.st_mode) or details.st_nlink != 1:
            raise ValueError("invalid layout recovery journal")
        raw = stream.read(MAX_LAYOUT_RECOVERY_BYTES + 1) if details.st_size <= MAX_LAYOUT_RECOVERY_BYTES else None
    if raw is None or len(raw) > MAX_LAYOUT_RECOVERY_BYTES:
        raise ValueError("layout recovery journal exceeds 32 MiB and requires reconciliation")

    def unique_mapping(pairs):
        record = dict(pairs)
        if len(record) != len(pairs):
            raise ValueError("duplicate recovery journal field")
        return record

    try:
        record = json.loads(raw, object_pairs_hook=unique_mapping)
    except (ValueError, RecursionError):
        raise ValueError("invalid layout recovery journal") from None
    if (not isinstance(record, dict) or set(record) != {"schema", "status", "before", "completed"}
            or record["schema"] != "agent-validation-recovery/v1"
            or record["status"] not in ("prepared", "complete")
            or not isinstance(record["before"], dict) or not isinstance(record["completed"], list)):
        raise ValueError("invalid layout recovery journal")
    if record["status"] == "prepared":
        raise ValueError("layout installation recovery is incomplete")


def dotenv_bytes(path: Path, *, budget: list[int] | None = None) -> bytes | None:
    """Contents of a .env* file, or of every file under a .env* directory.

    Unreadable entries bind their visible state rather than blocking the run.
    A link inside a directory binds its text and, when it resolves to a file,
    that file's contents; links to directories are not followed, so a link
    cycle cannot loop. Shared entry/byte exhaustion returns None, never a
    reusable identity; all payload reads are bounded before growth.
    """
    require_content_path_scope(path)
    if budget is None:
        budget = [READY_IDENTITY_MAX_ENTRIES, READY_IDENTITY_MAX_BYTES]

    def digest_file(file: Path) -> str:
        require_content_path_scope(file)
        try:
            resolved = file.resolve(strict=True)
            require_content_path_scope(resolved)
            details = resolved.lstat()
        except (FileNotFoundError, RuntimeError):
            raise UnqualifiedFileRead("dotenv route changed during qualification") from None
        if not stat.S_ISREG(details.st_mode):
            raise UnqualifiedFileRead("dotenv input is no longer a regular file")
        if details.st_size > budget[1]:
            raise OverflowError("dotenv identity byte limit")

        def observation(info: os.stat_result) -> tuple:
            return (*directory_state(info), info.st_size, info.st_nlink)

        expected = observation(details)

        def route_matches() -> bool:
            try:
                return file.resolve(strict=True) == resolved and observation(resolved.lstat()) == expected
            except (OSError, RuntimeError):
                return False

        digest = hashlib.sha256()
        try:
            descriptor = open_qualified_file(resolved)
            try:
                if observation(os.fstat(descriptor)) != expected or not route_matches():
                    raise UnqualifiedFileRead("dotenv route changed before reading")
                while block := os.read(descriptor, min(1 << 20, budget[1] + 1)):
                    budget[1] -= len(block)
                    if budget[1] < 0:
                        raise OverflowError("dotenv identity byte limit")
                    digest.update(block)
                if observation(os.fstat(descriptor)) != expected or not route_matches():
                    raise UnqualifiedFileRead("dotenv route changed while reading")
            finally:
                os.close(descriptor)
            return digest.hexdigest()
        except OSError:
            if not route_matches():
                raise UnqualifiedFileRead("dotenv route changed during descriptor access") from None
            return unreadable_state(file).hex()

    try:
        budget[0] -= 1
        if budget[0] < 0:
            return None
        if path.is_file():
            return b"regular-sha256\0" + digest_file(path).encode("ascii")
        if not path.is_dir():
            return b"other\0"
        rows = []
        stack = [(path, "")]
        while stack:
            directory, prefix = stack.pop()
            require_content_path_scope(directory)
            try:
                entries = []
                with os.scandir(directory) as stream:
                    for directory_entry in stream:
                        budget[0] -= 1
                        if budget[0] < 0:
                            return None
                        entries.append(Path(directory_entry.path))
                entries.sort()
            except OSError:
                rows.append([prefix, "dir", unreadable_state(directory).hex()])
                continue
            for entry in entries:
                relative = f"{prefix}{entry.name}"
                if entry.is_symlink():
                    try:
                        row = [relative, "link", os.readlink(entry)]
                    except OSError:
                        rows.append([relative, "link", unreadable_state(entry).hex()])
                        continue
                    if entry.is_file():
                        row.append(digest_file(entry))
                    elif entry.is_dir():
                        # Link text cannot bind a directory's contents: fail closed
                        # to an unknown identity so cached PASS reuse is disabled.
                        return None
                    rows.append(row)
                elif entry.is_dir():
                    rows.append([relative, "dir"])
                    stack.append((entry, relative + "/"))
                elif entry.is_file():
                    rows.append([relative, "file", digest_file(entry)])
                else:
                    rows.append([relative, "other"])
        return b"directory\0" + encoded(sorted(rows))
    except (OverflowError, UnqualifiedFileRead):
        return None
    except OSError:
        return unreadable_state(path)


def write_json(path: Path, value: dict, *, before_publish: Callable[[], bool] | None = None) -> bool:
    require_write_path_scope(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(prefix=".agent-check-", suffix=".tmp", dir=path.parent,
                                         delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(encoded(value) + b"\n")
        if before_publish is not None and not before_publish():
            return False
        temporary.replace(path)
        return True
    finally:
        if temporary is not None:
            with suppress(OSError):
                temporary.unlink(missing_ok=True)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, default=Path.cwd())
    parser.add_argument("--base")
    parser.add_argument("--provider", choices=["claude", "codex", "cursor", "devin", "amp", "unknown"], default="unknown")
    parser.add_argument("--plan", "--dry-run", dest="plan", action="store_true")
    parser.add_argument("--select-only", action="store_true", help="with --plan, classify without tool probes or readiness evidence")
    parser.add_argument("--provision", action="store_true", help="install selected development dependencies once per input/tool digest")
    parser.add_argument("--no-cache", action="store_true")
    args = parser.parse_args(argv)
    if args.select_only and not args.plan:
        parser.error("--select-only requires --plan and cannot qualify execution")
    requested_root = args.repo_root.absolute()
    inherited = git_environment()
    receipt_path = None
    validation_lock = ExitStack()
    checkout: CheckoutValidation | None = None
    try:
        require_source_scope(requested_root)
        try:
            root = requested_root.resolve()
        except (OSError, ValueError, RuntimeError) as error:
            raise _source_scope_failure(error) from None
        if not args.plan:
            state = inside(root, STATE)
            checkout = validation_lock.enter_context(checkout_validation_lock(root))
            receipt_path = state / "receipt.json"
            # Revoke old evidence before config, Git or setup can block this
            # execution. Planning remains a read-only operation.
            checkout.revoke_receipt()
            require_completed_layout_install(root)
            before = snapshot(root)
        config = config_for(root)
        plan = plan_for(root, config, args.base)
        if not args.plan and plan["staged_worktree_mismatches"]:
            raise ValueError("staged paths differ from the working files the checks would read: "
                             + json.dumps(plan["staged_worktree_mismatches"]))
        if args.plan and args.select_only:
            print(json.dumps(plan, indent=2))
            return 0
        tools = versions(root, plan, inherited)
        if args.plan:
            print(json.dumps({**plan, "tool_versions": tools}, indent=2))
            return 0
        assert receipt_path is not None
        assert checkout is not None
        check_base_extra = check_base_environment(plan, args.base, inherited)
        require_lock_owner = checkout.require_owner
        # Receipts must be ignored even before first use; never commit local
        # evidence or accidentally add it to its own cache fingerprint.
        if subprocess.run([*EVIDENCE_GIT, "check-ignore", "-q", f"{STATE}/receipt.json"],
                          cwd=root, env=git_environment(), timeout=GIT_TIMEOUT).returncode:
            raise ValueError(f"ignore {STATE}/ in .gitignore before executing")
        key = private_cache_key(root)
        index_entries = git(root, "ls-files", "--stage", "-z").split(b"\0")
        # Checks against live services must run even when local inputs match.
        cache_reusable = (all(check.get("cache", True) for check in plan["checks"])
                          and not before["symlinks"]
                          and not any(entry.startswith(b"160000 ") for entry in index_entries))
        results = []
        provisioned = []
        reused_environments = []
        # Candidate authority starts at the readiness actually validated by
        # setup/reuse. A later scan may compare it, never replace this baseline.
        ready_identities: dict[str, str | None] = {}
        setup_input_digests: dict[str, EnvironmentIdentity] = {}
        results.append(execute(root, {"id": "diff-check", "commands": [[*EVIDENCE_GIT, "diff", "--check", plan["base"]]]}, inherited))
        for environment in plan["environments"]:
            env_digest = environment_digest(root, environment, tools, key, inherited, plan=plan)
            cache_reusable = cache_reusable and env_digest.reusable
            # One slot per environment prevents an earlier tool fingerprint
            # from resurrecting success after a failed reinstall changes tools.
            env_receipt = state / "environments" / f"environment-{sha(encoded(environment['id']))}.json"
            ready = not missing_ready_paths(root, environment)
            previous_environment = {}
            require_evidence_route(root, env_receipt)
            if env_receipt.is_file():
                try:
                    previous_environment = json.loads(env_receipt.read_text(encoding="utf-8"))
                except (json.JSONDecodeError, UnicodeDecodeError):
                    print(f"AGENT-CHECK {environment['id']}: invalid environment receipt; frozen setup needs validation")
            current_ready = ready_identity(root, environment, key=key)
            if (env_digest.reusable and isinstance(previous_environment, dict)
                    and previous_environment.get("digest") == env_digest.digest
                    and isinstance(previous_environment.get("result"), dict)
                    and previous_environment["result"].get("status") == "passed" and ready
                    and current_ready is not None and previous_environment.get("ready") == current_ready):
                ready_identities[environment["id"]] = current_ready
                if environment.get("dotenv_directories"):
                    setup_input_digests[environment["id"]] = env_digest
                reused_environments.append((environment, env_receipt, env_digest, current_ready,
                    environment_tools(environment, tools, plan),
                    environment_fingerprint(key, execution_environment(environment, inherited))))
                continue
            if not args.provision:
                results.append({"id": environment["id"], "status": "unavailable",
                                "reason": "run again with --provision to validate frozen dependencies"})
                continue
            # An interrupted/failed reinstall must revoke the old success
            # before it can leave a partially populated dependency directory.
            env_receipt.unlink(missing_ok=True)
            setup_execution_context = environment_fingerprint(key, execution_environment(environment, inherited))
            input_digest = environment_digest(root, environment, {}, key, inherited, plan=plan)
            result = execute(root, environment, inherited)
            missing = missing_ready_paths(root, environment)
            if result["status"] == "passed" and missing:
                result.update(status="failed", reason="declared ready paths missing: " + ",".join(missing))
            results.append(result)
            if result["status"] == "passed":
                # Bind setup to the tools it actually left ready, before a
                # later selected environment can replace any of those tools.
                tools = versions(root, plan, inherited)
                validated_digest = environment_digest(root, environment, tools, key, inherited, plan=plan)
                cache_reusable = cache_reusable and validated_digest.reusable
                if environment.get("dotenv_directories"):
                    setup_input_digests[environment["id"]] = validated_digest
                validated_ready = ready_identity(root, environment, key=key)
                ready_identities[environment["id"]] = validated_ready
                provisioned.append((environment, env_receipt, input_digest, validated_digest, validated_ready, result,
                    environment_tools(environment, tools, plan), setup_execution_context))
        # Provisioning may install tools. Missing tools must not be mistaken
        # for a source failure, or cached as a successful old fingerprint.
        tools = versions(root, plan, inherited)
        # A later setup may remove an earlier environment's readiness output.
        # Recheck all selected environments before recording setup or candidate PASS.
        for environment in plan["environments"]:
            missing = missing_ready_paths(root, environment)
            if missing:
                matching = next((r for r in results if r["id"] == environment["id"]), None)
                if matching is None:
                    results.append({"id": environment["id"], "status": "failed",
                                    "reason": "declared ready paths missing: " + ",".join(missing)})
                elif matching["status"] == "passed":
                    matching.update(status="failed", reason="declared ready paths missing: " + ",".join(missing))
                (state / "environments" / f"environment-{sha(encoded(environment['id']))}.json").unlink(missing_ok=True)
        # A cache hit was proved against the initial tools. Later setup can
        # change a shared tool, so it must still match before checks can run.
        # Revoke stale setup evidence and require a bounded fresh invocation.
        for environment, env_receipt, reused_digest, reused_ready, reused_tools, reused_context in reused_environments:
            invalidated = False
            status = "failed"
            changed = []
            if environment_digest(root, environment, tools, key, inherited, plan=plan) != reused_digest:
                invalidated = True
                changed = changed_tool_contexts(reused_tools, environment_tools(environment, tools, plan))
                if not changed:
                    changed = ["execution-environment" if environment_fingerprint(
                        key, execution_environment(environment, inherited)) != reused_context else "setup-context"]
            elif (readiness := readiness_status(reused_ready, ready_identity(root, environment, key=key))) != "passed":
                invalidated, status = True, readiness
                changed = ["dependency-readiness" if status == "failed" else "dependency-readiness-unavailable"]
            if invalidated:
                env_receipt.unlink(missing_ok=True)
                results.append({"id": environment["id"], "status": status,
                                "reason": "dependency readiness comparison unavailable; rerun with --provision"
                                if status == "unavailable" else
                                "cached environment invalidated by later provisioning; rerun with --provision"})
                report_context_change(environment["id"], changed)
        # Diagnostic observations are captured in this invocation; old receipts
        # do not supply missing historical tool or execution-context vectors.
        for (environment, env_receipt, input_digest, validated_digest, validated_ready, result,
             validated_tools, setup_context) in provisioned:
            if result["status"] != "passed":
                continue
            invalidated = False
            status = "failed"
            changed = []
            if environment_digest(root, environment, {}, key, inherited, plan=plan) != input_digest:
                invalidated = True
                changed = ["execution-environment" if environment_fingerprint(
                    key, execution_environment(environment, inherited)) != setup_context else "setup-inputs"]
            elif environment_digest(root, environment, tools, key, inherited, plan=plan) != validated_digest:
                invalidated = True
                changed = changed_tool_contexts(validated_tools, environment_tools(environment, tools, plan)) or ["setup-context"]
            elif (readiness := readiness_status(validated_ready, ready_identity(root, environment, key=key))) != "passed":
                invalidated, status = True, readiness
                changed = ["dependency-readiness" if status == "failed" else "dependency-readiness-unavailable"]
            if invalidated:
                env_receipt.unlink(missing_ok=True)
                result.update(status=status,
                              reason="dependency readiness comparison unavailable; rerun with --provision"
                              if status == "unavailable" else
                              "provisioned environment invalidated by later provisioning or changed inputs; rerun with --provision")
                report_context_change(environment["id"], changed)
            elif validated_digest.reusable:
                write_json(env_receipt, {"digest": validated_digest.digest, "result": result, "ready": validated_ready})
        identity: dict = {"schema": SCHEMA, "source": sha(Path(__file__).read_bytes()),
                    "config": config, "plan": plan, "tools": tools, "snapshot": before,
                    "dotenv": dotenv_identity(root, plan, key),
                    # A cached PASS is bound to the dependency trees it ran
                    # against, so reprovisioned or edited dependencies rerun checks.
                    "ready": ready_identities,
                    "execution_environment": environment_fingerprint(key, {
                        "default": execution_environment({}, inherited),
                        "checks": {item["id"]: execution_environment(item, inherited, extra_env=check_base_extra) for item in plan["checks"]},
                        "environments": {item["id"]: execution_environment(item, inherited) for item in plan["environments"]}})}
        cache_reusable = (cache_reusable and len(ready_identities) == len(plan["environments"])
                          and all(value is not None for value in ready_identities.values())
                          and all(value is not None for value in identity["dotenv"].values()))
        candidate_digest = sha(encoded(identity))
        cache = state / "cache" / f"{candidate_digest}.json"
        unavailable = [name for name, version in tools.items() if version == "unavailable"]
        if unavailable:
            results.append({"id": "toolchain", "status": "unavailable", "reason": ",".join(unavailable)})
        for name, prefix in config.get("tool_requirements", {}).items():
            for context, version in tools.items():
                if context.partition("@")[0] == name and not version.startswith(prefix):
                    results.append({"id": f"toolchain-{context}", "status": "unavailable",
                                    "reason": f"requires {prefix}; provision the CI toolchain before validation"})
        def record_stability(identifier: str, status: str, reason: str, changed: list[str]) -> None:
            previous = next((r for r in results if r["id"] == identifier), None)
            if status != "passed" and (previous is None or
                                       (status == "failed" and previous["status"] == "unavailable")):
                if previous is None:
                    results.append({"id": identifier, "status": status, "reason": reason})
                else:
                    previous.update(status=status, reason=reason)
                report_context_change(identifier, changed)

        def require_stable_inputs() -> None:
            nonlocal cache_reusable
            # These are repeated observations, not an atomic filesystem snapshot.
            # Recheck after reading a cache entry as well as after fresh checks.
            current_dotenv = dotenv_identity(root, plan, key)
            if any(value is None for value in current_dotenv.values()):
                cache_reusable = False
            if current_dotenv != identity["dotenv"]:
                context_stable, changed_context = False, ["dotenv"]
            else:
                current_tools = versions(root, plan, inherited)
                context_stable = current_tools == tools
                changed_context = changed_tool_contexts(tools, current_tools)
            # A change between setup and the candidate's first dotenv scan
            # must still be compared with the inputs that produced setup output.
            changed_setup = [item["id"] for item in plan["environments"]
                             if item["id"] in setup_input_digests
                             and environment_digest(root, item, tools, key, inherited, plan=plan)
                             != setup_input_digests[item["id"]]]
            if changed_setup:
                context_stable = False
                changed_context.append("setup-inputs")
                for identifier in changed_setup:
                    (state / "environments" / f"environment-{sha(encoded(identifier))}.json").unlink(missing_ok=True)
            source_stable = snapshot(root) == before
            record_stability("input-stability", "passed" if source_stable else "failed",
                             "inputs changed during validation; inspect diff and rerun", ["source-inputs"])
            record_stability("context-stability", "passed" if context_stable else "failed",
                             "dotenv or tool context changed during validation; inspect setup and rerun", changed_context)

        def dependencies_stable() -> bool:
            nonlocal cache_reusable
            current_ready_identities = {
                item["id"]: ready_identity(root, item, key=key) for item in plan["environments"]}
            incomplete = {item["id"] for item in plan["environments"] if missing_ready_paths(root, item)}
            dependency_statuses = []
            for identifier, previous in ready_identities.items():
                current = current_ready_identities[identifier]
                comparison = "failed" if identifier in incomplete else readiness_status(previous, current)
                dependency_statuses.append(comparison)
                if comparison != "passed" or current is None:
                    # No setup receipt may outlive a changed or unqualified
                    # observation. Two unknowns may still run fresh, uncached.
                    (state / "environments" / f"environment-{sha(encoded(identifier))}.json").unlink(missing_ok=True)
            # An observed change remains a defect even if another scan is
            # unavailable; uncertainty must not conceal a known changed input.
            dependency_status = ("failed" if "failed" in dependency_statuses else
                                 "unavailable" if "unavailable" in dependency_statuses else "passed")
            if "unavailable" in dependency_statuses:
                cache_reusable = False
            unavailable = dependency_status == "unavailable"
            record_stability("dependency-stability", dependency_status,
                             "dependency readiness comparison unavailable during validation; inspect setup and rerun"
                             if unavailable else "dependency inputs changed during validation; inspect setup and rerun",
                             ["dependency-readiness-unavailable" if unavailable else "dependency-readiness"])
            return dependency_status == "passed"

        def ready_to_publish() -> bool:
            stable = dependencies_stable()
            require_lock_owner()
            require_completed_layout_install(root)
            return stable

        require_stable_inputs()
        dependencies_stable()
        if cache_reusable and all(r["status"] == "passed" for r in results) and cache.is_file() and not args.no_cache:
            require_evidence_route(root, cache)
            try:
                previous = json.loads(cache.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                previous = None
            if not isinstance(previous, dict):
                print("AGENT-CHECK: invalid candidate cache; running fresh checks")
            elif previous.get("digest") == candidate_digest and previous.get("outcome") == "passed":
                require_stable_inputs()
                if all(r["status"] == "passed" for r in results):
                    previous = {**previous, "provider": args.provider, "cached": True}
                    if write_json(receipt_path, previous, before_publish=ready_to_publish):
                        print(f"AGENT-CHECK-CACHED {candidate_digest[:12]}")
                        return 0
        if all(r["status"] == "passed" for r in results):
            results.extend(execute(root, check, inherited, extra_env=check_base_extra) for check in plan["checks"])
        require_stable_inputs()
        receipt = {"schema": SCHEMA, "digest": candidate_digest, "provider": args.provider, "cached": False,
                   "cache_reusable": cache_reusable,
                   "created_at": time.time(), "outcome": "passed", "snapshot": before,
                   "base": plan["base"], "tool_versions": tools, "results": results,
                   "review_paths": plan["review_paths"], "merge_authority": False}
        # A held cache route must hold before a PASS is published, because the
        # held exit leaves evidence in place. The failure path removes a cache
        # entry through the same route, so this applies to every outcome.
        require_write_path_scope(cache)
        # Compare ready paths after the source scan and after staging the
        # receipt, immediately before replacing the public path.
        if all(r["status"] == "passed" for r in results):
            published = write_json(receipt_path, receipt, before_publish=ready_to_publish)
        else:
            dependencies_stable()
            published = False
        outcome = "passed" if published else "failed"
        if not published:
            require_lock_owner()
            require_completed_layout_install(root)
            receipt.update(outcome=outcome, cache_reusable=cache_reusable)
            write_json(receipt_path, receipt)
        if outcome == "passed" and cache_reusable:
            write_json(cache, receipt)
        elif outcome == "failed":
            # A fresh failure outranks an earlier PASS for the same identity:
            # something outside the identity changed, so never serve it again.
            cache.unlink(missing_ok=True)
        for result in results:
            if result["status"] != "passed":
                print("AGENT-CHECK-RESULT " + json.dumps(
                    {key: result[key] for key in ("id", "status", "reason")},
                    sort_keys=True,
                ))
        print(f"AGENT-CHECK-{outcome.upper()} {candidate_digest[:12]}")
        return 0 if outcome == "passed" else 1
    except SourceScopeError as error:
        # Do not read, delete or rewrite stale state under an unqualified
        # boundary. Callers must honor this held exit before any old receipt.
        reason = getattr(error, "metadata_reason", None)
        detail = " Reason: " + reason if type(reason) is str and reason in _SOURCE_SCOPE_METADATA_REASONS else ""
        print("AGENT-CHECK-SOURCE-SCOPE-HELD: no qualified content projection; no validation authority." + detail,
              file=sys.stderr)
        return SOURCE_SCOPE_EXIT
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        if receipt_path is not None and checkout is not None:
            try:
                checkout.revoke_receipt()
            except (OSError, ValueError) as cleanup_error:
                print(f"AGENT-CHECK-BLOCKED: cannot revoke receipt: {cleanup_error}", file=sys.stderr)
        print(f"AGENT-CHECK-BLOCKED: {exc}", file=sys.stderr)
        return 2
    finally:
        validation_lock.close()


if __name__ == "__main__":
    raise SystemExit(main())
