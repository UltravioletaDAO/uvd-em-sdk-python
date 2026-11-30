"""Vendor the Execution Market data the parity tests compare the SDK against.

Execution Market is a PRIVATE repository and this one is PUBLIC, so its files
are NOT copied. This script reads them from a commit of an EM clone
(``git show``, never the working tree), parses them (JSON, or ``ast``: never
imported) and writes into ``vendor/em/`` only what this repository's tests
and generators consume (``scripts/sync_networks.py``,
``scripts/sync_enums.py``, ``scripts/sync_feedback_delegates.py`` and
``tests/test_retry.py``):

  - ``networks.json`` — from ``NETWORK_CONFIG``, as EM publishes it resolved
    (``NETWORK_VIEW``, since EM#803: its generator imports the registry under
    production's deployment configuration and EM's CI fails if the file is
    stale), per network: ``chain_id``, ``network_type``, per token
    ``address``/``name``/``decimals``, and ``escrow``/``operator`` reduced to
    whether they are set (the SDK only exposes ``has_escrow``/``has_operator``).
    Every other key (RPC URLs, deployment addresses, internal notes...) stays
    in EM. A view whose ``copied_keys`` leaves out one of those is refused: an
    entry without that key would read as one the registry gives none.
    At a commit without the view (older than EM#803) it says so (a ``NOTE``)
    and reads the registry module itself (``NETWORK_MODULE``) with ``ast``, as
    before: there only the values copied are evaluated, and must be literals;
    one written as code, or an entry built by a call, is ``NotLiteral``: what
    it holds is known only by running EM.
  - ``enums.json`` — the members of the enums ``sync_enums.TARGETS`` renders,
    from ``mcp_server/models.py``.
  - ``retry.json`` — the retry decision table (``RETRY_TABLES``: status ->
    retry, exception -> retry, the tx-hash bodies never retried) from EM's
    ``cli/tests/test_retry.py``, where EM's CI proves its two other client
    implementations (sdk/python, the CLI) against it; exceptions by their
    dotted name. EM's code is not copied: ``tests/test_retry.py`` holds the
    SDK to the same table.
  - ``feedback-delegate.json`` — from EM's FeedbackDelegate deployment record
    (``contracts/deployments/feedback-delegate.json``), its ``deployments``
    and only these fields: per network, ``chain_id`` and ``address`` (the v4
    delegate). Every other key, of the record and of each row, stays in EM.
    A record of another version
    than ``DELEGATE_VERSION`` is refused, not vendored: this table is what
    the SDK lets an EIP-7702 authorization point at
    (``uvd_em_sdk.feedback_delegate``), and a new delegate version is a
    decision, not a re-vendor.
  - ``SOURCE`` — the commit and its date (``committed``, UTC), the EM file
    each vendored file was read from and its sha256 at that commit, and the
    sha256 of each vendored file.
    ``tests/test_vendor_em.py`` checks the vendored hashes on every run, CI
    included; only ``--check``, which needs the EM clone, can confirm the
    commit, its date and the upstream hashes.

``--check`` answers two questions, each on its own line, and exits 1 if
either is no:

  1. Is ``vendor/em/`` exactly what SOURCE's commit yields? (the pin)
  2. Does EM's newer ``--upstream`` ref (default ``origin/main``: fetch the
     clone first) yield the same vendored bytes? A newer commit is not drift
     by itself — most EM commits change nothing the SDK mirrors — so this
     compares the bytes ``vendor/em/`` would get, not the commit or the
     upstream module's sha256. A ref that does not contain SOURCE's commit
     (a clone that was not fetched) is no answer: it says so and exits 1,
     instead of proposing to vendor an older commit. Each file is derived on
     its own: one the ref writes as code where the SDK copies a literal
     (``NotLiteral``, which only a ref without ``NETWORK_VIEW`` can give) is
     ``UNREADABLE`` and exits 1, and the others are still compared, as are
     the networks it can read. A re-vendor derives every file, so it waits
     until none is UNREADABLE.

A commit of the two without ``NETWORK_VIEW`` gets a ``NOTE`` line, on a clone:
its networks are read from ``NETWORK_MODULE``.

It prints file names and commits (and, on a clone, where a module stops
being literal: the entry and its line), never EM data: EM is private, and the
output of a scheduled run ends up in a log. ``--public-log`` is for a log
anyone can read (``.github/workflows/em-drift.yml``, the weekly run: this
repository is public, so is its Actions log) and prints less: the vendored
file names and SOURCE's commit, both already published here, and nothing it
learnt from the clone — not the newer ref's commit or date, not an error
message or a traceback (a ``SyntaxError`` quotes the line of EM it failed
on): a failure is named by its exception class alone. Nor the ``NOTE``:
SOURCE already names the file its commit was read from, and a newer ref
without the view matters when it leaves an entry UNREADABLE, whose ``Fix:``
line names the view. One whose cause is
the network (``TRANSPORT_CAUSES``) is ``NETWORK`` and exits 75, EX_TEMPFAIL:
the check did not finish, which is not drift, and the workflow warns instead
of turning red; a drift found before it still exits 1.
``scripts/upstream-check.plist.template`` is the same check scheduled on a
maintainer's machine, not installed.

Usage (from the repository root, after ``git fetch`` in the EM clone)::

    python scripts/vendor_em.py --em-repo ../execution-market               # vendor origin/main
    python scripts/vendor_em.py --em-repo ../execution-market --commit <sha>
    python scripts/vendor_em.py --em-repo ../execution-market --check       # exit 1 if vendor/em/ is not SOURCE's commit, or origin/main moved past it
    python scripts/vendor_em.py --em-repo ../execution-market --check --upstream <ref>
    python scripts/vendor_em.py --em-repo ../execution-market --check --public-log  # for a public log

then ``python scripts/sync_networks.py && python scripts/sync_enums.py &&
python scripts/sync_feedback_delegates.py && ruff format .`` to carry a change
into the SDK (a change of ``retry.json`` is a change of the retry policy:
``tests/test_retry.py`` names it).
"""

from __future__ import annotations

import argparse
import ast
import contextlib
import hashlib
import io
import json
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

SCRIPT_DIR = Path(__file__).resolve().parent
SDK_ROOT = SCRIPT_DIR.parent
VENDOR_DIR = SDK_ROOT / "vendor" / "em"

REPO = "UltravioletaDAO/execution-market"

#: The ref ``--check`` compares the pin against: EM's main, once fetched.
DEFAULT_UPSTREAM = "origin/main"

#: EM's network registry, resolved by EM (EM#803) to what the SDK copies.
NETWORK_VIEW = "mcp_server/integrations/x402/network_registry.sdk.json"
#: The registry module itself: networks.json at a commit without NETWORK_VIEW.
NETWORK_MODULE = "mcp_server/integrations/x402/network_registry.py"

#: Vendored file -> the EM file it is derived from (POSIX, as git names it).
#: networks.json falls back to NETWORK_MODULE (``upstream_path``).
UPSTREAM: dict[str, str] = {
    "networks.json": NETWORK_VIEW,
    "enums.json": "mcp_server/models.py",
    "retry.json": "cli/tests/test_retry.py",
    "feedback-delegate.json": "contracts/deployments/feedback-delegate.json",
}

#: The only keys copied out of NETWORK_CONFIG. ESCROW_FLAGS become booleans.
NETWORK_KEYS = ("chain_id", "network_type", "tokens", "escrow", "operator")
TOKEN_KEYS = ("address", "name", "decimals")
ESCROW_FLAGS = ("escrow", "operator")
#: The decision table of EM's retry equivalence suite, by its names there.
RETRY_TABLES = ("STATUS_TABLE", "EXCEPTION_TABLE", "TX_HASH_BODIES")
#: The FeedbackDelegate version whose ``deployments`` are copied, and the only
#: keys copied per network.
DELEGATE_VERSION = "v4"
DELEGATE_KEYS = ("chain_id", "address")
#: An EVM address as the SDK accepts one: 0x (lower-case x) and 40 hex digits.
EVM_ADDRESS = re.compile(r"0x[0-9a-fA-F]{40}")

#: git's and ssh's words for "the key, or the repository, was refused".
#: Named, never quoted: a failed git call with one of them is an error.
ACCESS_CAUSES = (
    "Permission denied (publickey)",
    "Repository not found",
    "Host key verification failed",
)
#: Their words for "Execution Market could not be reached". With
#: ``--public-log``, a git failure that says one of these (and neither
#: ACCESS_CAUSES nor SERVER_ANSWERED, which win) is NETWORK, exit
#: EXIT_NETWORK: the check did not finish, and that is not drift.
#: .github/workflows/em-drift.yml names a failed clone from the same lists and
#: rule (tests/test_vendor_em.py holds them equal).
TRANSPORT_CAUSES = (
    "Could not resolve hostname",
    "Connection timed out",
    "Operation timed out",
    "Connection refused",
    "Connection reset",
    "Connection closed",
    "closed by remote host",
    "Network is unreachable",
    "No route to host",
    "not responding",
    "Broken pipe",
    "early EOF",
    "the remote end hung up unexpectedly",
)
EXIT_NETWORK = 75  # EX_TEMPFAIL (sysexits.h): try again later
#: git's prefix for an answer from the server, such as "not our ref" for a
#: SOURCE commit EM no longer has: the network worked, so it is never NETWORK.
SERVER_ANSWERED = "remote error:"

SOURCE_HEADER = (
    "# Derived from Execution Market (private) at `commit`, dated `committed` (UTC):",
    "# NOT a copy of its files, only the fields the tests read (scripts/vendor_em.py",
    "# says which). tests/test_vendor_em.py checks each vendored sha256; `<file> from`",
    "# is the sha256 of the upstream file at `commit` (scripts/vendor_em.py --check).",
    "# To update: python scripts/vendor_em.py --em-repo <EM clone> [--commit <sha>],",
    "# then python scripts/sync_networks.py && python scripts/sync_enums.py &&",
    "# python scripts/sync_feedback_delegates.py && ruff format .",
)
#: The commands that carry a re-vendor into the SDK, as the Fix lines name them.
SYNC_COMMANDS = (
    "python scripts/sync_networks.py && python scripts/sync_enums.py "
    "&& python scripts/sync_feedback_delegates.py && ruff format ."
)


class NotLiteral(SystemExit):
    """What the SDK copies, written upstream as code (a call, a name, an
    ``or``, a ``**`` spread...) instead of a literal. Reading it would mean
    running EM's code, which this script never does: vendoring refuses it,
    and ``--check`` names the file it cannot derive (UNREADABLE) and still
    compares the others. The message says where (entry and line), never the
    value.

    From ``parse_network_config``, with entries it could read: ``readable``
    holds them and ``entries`` names the others, so ``--check`` still compares
    the networks it can read."""

    readable: dict[str, dict[str, Any]] | None = None
    entries: tuple[Any, ...] = ()


def _not_literal(where: str, node: ast.AST, what: str) -> NotLiteral:
    return NotLiteral(f"{where} in {NETWORK_MODULE} (line {node.lineno}) {what}")


def _literal(node: ast.expr, where: str) -> Any:
    """``node``'s value if it is a literal; NotLiteral naming ``where`` if not."""
    try:
        return ast.literal_eval(node)
    except (ValueError, TypeError):
        raise _not_literal(
            where, node, f"is a {type(node).__name__}, not a literal"
        ) from None


def _dict_entries(node: ast.expr, where: str) -> list[tuple[Any, ast.expr]]:
    """A dict literal's ``(key, value node)`` pairs, keys evaluated, values
    not. NotLiteral if ``node`` is not a dict literal, spreads another mapping
    (``**``: which keys it brings is known only by running it) or has a key
    written as code (it could be one the SDK copies)."""
    if not isinstance(node, ast.Dict):
        raise _not_literal(
            where, node, f"is a {type(node).__name__}, not a dict literal"
        )
    entries = []
    for key, value in zip(node.keys, node.values):
        if key is None:
            raise _not_literal(where, value, "spreads another mapping (**)")
        entries.append((_literal(key, f"a key of {where}"), value))
    return entries


def _network(node: ast.expr, where: str) -> dict[str, Any]:
    """One NETWORK_CONFIG entry reduced to NETWORK_KEYS, and each token to
    TOKEN_KEYS: those values alone are evaluated."""
    net: dict[str, Any] = {}
    for key, value in _dict_entries(node, where):
        if key == "tokens":
            tokens = f"{where}['tokens']"
            net[key] = {
                symbol: {
                    k: _literal(v, f"{tokens}[{symbol!r}][{k!r}]")
                    for k, v in _dict_entries(token, f"{tokens}[{symbol!r}]")
                    if k in TOKEN_KEYS
                }
                for symbol, token in _dict_entries(value, tokens)
            }
        elif key in NETWORK_KEYS:
            net[key] = _literal(value, f"{where}[{key!r}]")
    return net


def parse_network_config(source: str) -> dict[str, dict[str, Any]]:
    """``NETWORK_CONFIG`` out of the backend module's text, without importing
    it (importing pulls the x402 package, which reads env vars at import),
    reduced to what the SDK copies: NETWORK_KEYS per entry and TOKEN_KEYS per
    token, the only values evaluated, each as a literal. Any other value may
    be code: it is never evaluated, so it is never refused either.

    NotLiteral, naming every entry it cannot read, when NETWORK_CONFIG, an
    entry, its ``tokens`` or a token is not a dict literal, spreads another
    mapping, or has a key, or a value the SDK copies, written as code."""
    tree = ast.parse(source)
    for node in tree.body:
        target = None
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            target = node.target.id
        elif isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
            target = node.targets[0].id
        if target == "NETWORK_CONFIG" and node.value is not None:
            config: dict[str, dict[str, Any]] = {}
            unreadable: dict[Any, str] = {}
            for name, entry in _dict_entries(node.value, "NETWORK_CONFIG"):
                try:
                    config[name] = _network(entry, f"NETWORK_CONFIG[{name!r}]")
                except NotLiteral as exc:
                    unreadable[name] = str(exc)
            if unreadable:
                refused = NotLiteral("; ".join(unreadable.values()))
                refused.readable, refused.entries = config, tuple(unreadable)
                raise refused
            return config
    raise SystemExit(f"NETWORK_CONFIG not found in {NETWORK_MODULE}")


def parse_network_view(source: str) -> dict[str, dict[str, Any]]:
    """The ``networks`` of EM's resolved registry (NETWORK_VIEW), entry by
    entry as EM wrote them; ``project_networks`` reduces them as it reduces
    the module's.

    Refused when ``copied_keys`` does not list every key the SDK copies (an
    entry without one of them would read as an entry the registry gives
    none, when the view never copied it), when ``networks`` is not a
    non-empty mapping, or when an entry, its ``tokens`` or a token is not
    a mapping."""
    view = json.loads(source)
    copied = view.get("copied_keys") if isinstance(view, dict) else None
    for kind, keys in (("network", NETWORK_KEYS), ("token", TOKEN_KEYS)):
        listed = copied.get(kind) if isinstance(copied, dict) else None
        if not (isinstance(listed, list) and set(keys) <= set(map(str, listed))):
            raise SystemExit(
                f"{NETWORK_VIEW} does not copy every {kind} key the SDK copies "
                f"({', '.join(keys)}): copied_keys.{kind}"
            )
    networks = view.get("networks")
    if not isinstance(networks, dict) or not networks:
        raise SystemExit(f"no networks in {NETWORK_VIEW}")
    for name, entry in networks.items():
        tokens = entry.get("tokens", {}) if isinstance(entry, dict) else None
        if not (
            isinstance(tokens, dict)
            and all(isinstance(token, dict) for token in tokens.values())
        ):
            raise SystemExit(f"networks.{name} in {NETWORK_VIEW} is not a network")
    return networks


def parse_enums(source: str) -> dict[str, dict[str, str]]:
    """Every ``class X(str, Enum)`` out of the backend module's text, without
    importing it (the backend package pulls env-dependent imports)."""
    tree = ast.parse(source)
    enums: dict[str, dict[str, str]] = {}
    for node in tree.body:
        if not isinstance(node, ast.ClassDef):
            continue
        bases = {b.id for b in node.bases if isinstance(b, ast.Name)}
        if "Enum" not in bases:
            continue
        members: dict[str, str] = {}
        for stmt in node.body:
            if (
                isinstance(stmt, ast.Assign)
                and len(stmt.targets) == 1
                and isinstance(stmt.targets[0], ast.Name)
                and isinstance(stmt.value, ast.Constant)
                and isinstance(stmt.value.value, str)
            ):
                members[stmt.targets[0].id] = stmt.value.value
        enums[node.name] = members
    return enums


def _table(node: ast.expr, name: str) -> Any:
    """A literal, with a name (``httpx.ConnectError``) as its dotted text."""
    if isinstance(node, (ast.Name, ast.Attribute)):
        return ast.unparse(node)
    if isinstance(node, (ast.List, ast.Tuple)):
        return [_table(element, name) for element in node.elts]
    if isinstance(node, ast.Dict) and None not in node.keys:
        return {
            _table(key, name): _table(value, name)
            for key, value in zip(node.keys, node.values)
        }
    try:
        return ast.literal_eval(node)
    except ValueError:
        raise SystemExit(f"{name} in {UPSTREAM['retry.json']} is not plain data")


def parse_retry_tables(source: str) -> dict[str, Any]:
    """``RETRY_TABLES`` out of EM's retry suite, without importing it (it
    imports EM's sdk/python and CLI), in ``RETRY_TABLES`` order."""
    tables: dict[str, Any] = {}
    for node in ast.parse(source).body:
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and node.targets[0].id in RETRY_TABLES
        ):
            name = node.targets[0].id
            tables[name] = _table(node.value, name)
    missing = [name for name in RETRY_TABLES if name not in tables]
    if missing:
        raise SystemExit(f"{missing} not found in {UPSTREAM['retry.json']}")
    return {name: tables[name] for name in RETRY_TABLES}


def parse_feedback_delegates(source: str) -> dict[str, dict[str, Any]]:
    """The ``deployments`` of EM's FeedbackDelegate record, reduced to
    DELEGATE_KEYS per network, in upstream order.

    Refused, not vendored, when the record is not of DELEGATE_VERSION, has no
    deployments, or holds a row that is not a positive integer ``chain_id``
    and an ``address`` written 0x and 40 hex digits, or two rows on one
    chain: the SDK refuses any EIP-7702 delegation this table does not name,
    so a row it cannot read is not one to guess at."""
    name = UPSTREAM["feedback-delegate.json"]
    record = json.loads(source)
    if not isinstance(record, dict) or record.get("version") != DELEGATE_VERSION:
        raise SystemExit(f"{name} is not a {DELEGATE_VERSION} FeedbackDelegate record")
    deployments = record.get("deployments")
    if not isinstance(deployments, dict) or not deployments:
        raise SystemExit(f"no deployments in {name}")
    projected: dict[str, dict[str, Any]] = {}
    for network, row in deployments.items():
        row = row if isinstance(row, dict) else {}
        chain_id, address = row.get("chain_id"), row.get("address")
        if not (
            type(chain_id) is int
            and chain_id > 0
            and isinstance(address, str)
            and EVM_ADDRESS.fullmatch(address)
        ):
            raise SystemExit(
                f"deployments.{network} in {name} is not a chain id and an address"
            )
        projected[network] = {"chain_id": chain_id, "address": address}
    chain_ids = [row["chain_id"] for row in projected.values()]
    if len(set(chain_ids)) != len(chain_ids):
        raise SystemExit(f"two deployments of {name} are on the same chain")
    return projected


def enum_names() -> tuple[str, ...]:
    """The enums the SDK renders: every one ``sync_enums.TARGETS`` names."""
    sys.path.insert(0, str(SCRIPT_DIR))
    try:
        from sync_enums import TARGETS
    finally:
        sys.path.pop(0)
    return tuple(dict.fromkeys(e for t in TARGETS.values() for e in t.enums))


def project_networks(config: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """NETWORK_CONFIG reduced to NETWORK_KEYS / TOKEN_KEYS, as upstream has
    them (a key upstream omits stays omitted), escrow flags as booleans."""
    projected: dict[str, dict[str, Any]] = {}
    for name, cfg in config.items():
        net: dict[str, Any] = {}
        for key in NETWORK_KEYS:
            if key not in cfg:
                continue
            if key in ESCROW_FLAGS:
                net[key] = bool(cfg[key])
            elif key == "tokens":
                net[key] = {
                    symbol: {k: token[k] for k in TOKEN_KEYS if k in token}
                    for symbol, token in cfg[key].items()
                }
            else:
                net[key] = cfg[key]
        projected[name] = net
    return projected


def project_enums(enums: dict[str, dict[str, str]]) -> dict[str, dict[str, str]]:
    missing = [name for name in enum_names() if name not in enums]
    if missing:
        raise SystemExit(f"{missing} not found in {UPSTREAM['enums.json']}")
    return {name: enums[name] for name in enum_names()}


def render_json(data: Any) -> bytes:
    """ASCII, LF, trailing newline: the same bytes on every OS."""
    return (json.dumps(data, indent=2, ensure_ascii=True) + "\n").encode("ascii")


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def render_source(
    commit: str,
    committed: str,
    upstream: dict[str, tuple[str, bytes]],
    vendored: dict[str, bytes],
) -> bytes:
    """``upstream``: vendored file -> (the EM file read, its bytes)."""
    lines = [
        *SOURCE_HEADER,
        f"repo: {REPO}",
        f"commit: {commit}",
        f"committed: {committed}",
    ]
    for name in UPSTREAM:
        path, data = upstream[name]
        lines.append(f"{name}: sha256={sha256(vendored[name])}")
        lines.append(f"{name} from: {path} sha256={sha256(data)}")
    return ("\n".join(lines) + "\n").encode("ascii")


def parse_source(text: str) -> dict[str, str]:
    return dict(
        line.split(": ", 1)
        for line in text.splitlines()
        if line and not line.startswith("#")
    )


class GitFailed(SystemExit):
    """A git call failed. Its message quotes git's stderr; ``stderr`` keeps
    that apart, so ``--public-log`` can tell a network failure without
    printing it (in a partial clone, ``git show`` fetches what it reads)."""

    def __init__(self, message: str, stderr: str) -> None:
        super().__init__(message)
        self.stderr = stderr


def _git(em_repo: Path, *args: str) -> bytes:
    try:
        return subprocess.run(
            ["git", "-C", str(em_repo), *args], check=True, capture_output=True
        ).stdout
    except FileNotFoundError:
        raise SystemExit("git not found on PATH: the EM clone is read with git")
    except subprocess.CalledProcessError as exc:
        stderr = exc.stderr.decode("utf-8", "replace").strip()
        raise GitFailed(f"git {' '.join(args)} failed in {em_repo}: {stderr}", stderr)


def resolve_commit(em_repo: Path, ref: str) -> str:
    """The full sha of ``ref`` in the EM clone (a ref moves; SOURCE must not)."""
    return _git(em_repo, "rev-parse", "--verify", f"{ref}^{{commit}}").decode().strip()


def upstream_path(em_repo: Path, commit: str, name: str) -> str:
    """The EM file ``vendor/em/<name>`` is derived from at ``commit``: its
    UPSTREAM file, but for networks.json at a commit without NETWORK_VIEW
    (older than EM#803), NETWORK_MODULE. Asked of the tree (``ls-tree``):
    in a partial clone that reads no blob, so it never reaches the network."""
    path = UPSTREAM[name]
    if name != "networks.json":
        return path
    listed = _git(em_repo, "ls-tree", "--full-tree", "--name-only", commit, "--", path)
    return path if path in listed.decode("utf-8").splitlines() else NETWORK_MODULE


def _without_view(em_repo: Path, commit: str) -> bool:
    """Whether networks.json is read from NETWORK_MODULE at ``commit``."""
    return upstream_path(em_repo, commit, "networks.json") == NETWORK_MODULE


def fallback_note(where: str) -> str:
    """The NOTE for a commit networks.json is read at without NETWORK_VIEW.
    It names no vendored file: the lines that do are the verdicts."""
    return (
        f"NOTE — {where} has no {NETWORK_VIEW} (Execution Market publishes it "
        f"since #803): its networks are read from {NETWORK_MODULE}, with ast, "
        "as before"
    )


def read_upstream(em_repo: Path, commit: str, name: str) -> tuple[str, bytes]:
    """``(the EM file vendor/em/<name> is derived from at commit, its bytes)``."""
    path = upstream_path(em_repo, commit, name)
    return path, _git(em_repo, "show", f"{commit}:{path}")


def derive(name: str, upstream: bytes, path: str) -> bytes:
    """``vendor/em/<name>`` out of ``upstream``, the bytes of the EM file
    ``path`` (``upstream_path``)."""
    text = upstream.decode("utf-8")
    if name == "networks.json":
        if path == NETWORK_MODULE:
            config = parse_network_config(text)
        else:
            config = parse_network_view(text)
        data: Any = project_networks(config)
    elif name == "enums.json":
        data = project_enums(parse_enums(text))
    elif name == "retry.json":
        data = parse_retry_tables(text)
    else:
        data = parse_feedback_delegates(text)
    return render_json(data)


def build(em_repo: Path, commit: str) -> dict[str, bytes]:
    """Every file of ``vendor/em/`` (name -> bytes) for ``commit``."""
    upstream = {name: read_upstream(em_repo, commit, name) for name in UPSTREAM}
    files = {name: derive(name, data, path) for name, (path, data) in upstream.items()}
    files["SOURCE"] = render_source(
        commit, committed_at(em_repo, commit), upstream, files
    )
    return files


def check(em_repo: Path, vendor_dir: Path = VENDOR_DIR) -> list[str]:
    """What in ``vendor_dir`` differs from a fresh build at SOURCE's commit."""
    commit = parse_source((vendor_dir / "SOURCE").read_text(encoding="utf-8"))["commit"]
    expected = build(em_repo, resolve_commit(em_repo, commit))
    return [
        name
        for name, data in expected.items()
        if not (vendor_dir / name).is_file() or (vendor_dir / name).read_bytes() != data
    ]


def check_upstream(
    em_repo: Path, ref: str, vendor_dir: Path = VENDOR_DIR
) -> tuple[str, list[str], dict[str, str]]:
    """``(sha of ref, vendored files a re-vendor at ref would change, files
    that cannot be derived at ref -> where)``.

    Compared on the bytes of the data files, not on the commit or the
    upstream module's sha256: a commit that touches only what is never
    copied (an RPC URL, a comment, another module) yields the same bytes and
    is not drift. SOURCE is left out — its commit line differs for every
    newer ref by construction.

    Each file is derived on its own: one whose upstream writes as code what
    the SDK copies (NotLiteral) cannot be derived, and the others are still
    compared — a network table built by a call must not hide a redeployed
    FeedbackDelegate. Nor a change to a network the SDK has: the entries it
    can read are compared too (``_read_part_changed``).
    """
    commit = resolve_commit(em_repo, ref)
    changed: list[str] = []
    unreadable: dict[str, str] = {}
    for name in UPSTREAM:
        vendored = vendor_dir / name
        try:
            path, data = read_upstream(em_repo, commit, name)
            expected = derive(name, data, path)
        except NotLiteral as exc:
            unreadable[name] = str(exc)
            if _read_part_changed(exc, vendored):
                changed.append(name)
            continue
        if not vendored.is_file() or vendored.read_bytes() != expected:
            changed.append(name)
    return commit, changed, unreadable


def _read_part_changed(exc: NotLiteral, vendored: Path) -> bool:
    """Whether the NETWORK_CONFIG entries ``exc`` could read differ from what
    ``vendored`` holds, the ones it could not read left out of both sides.
    False when it read none (NETWORK_CONFIG itself is code)."""
    if exc.readable is None:
        return False
    if not vendored.is_file():
        return True
    held = json.loads(vendored.read_bytes())
    read = project_networks(exc.readable)
    return render_json(
        {k: v for k, v in held.items() if k not in exc.entries}
    ) != render_json({k: v for k, v in read.items() if k not in exc.entries})


def contains(em_repo: Path, ancestor: str, commit: str) -> bool:
    """Whether ``commit`` has ``ancestor`` in its history."""
    try:
        proc = subprocess.run(
            [
                "git",
                "-C",
                str(em_repo),
                "merge-base",
                "--is-ancestor",
                ancestor,
                commit,
            ],
            capture_output=True,
        )
    except FileNotFoundError:
        raise SystemExit("git not found on PATH: the EM clone is read with git")
    if proc.returncode not in (0, 1):
        stderr = proc.stderr.decode("utf-8", "replace").strip()
        raise GitFailed(
            f"git merge-base --is-ancestor failed in {em_repo}: {stderr}", stderr
        )
    return proc.returncode == 0


def committed_at(em_repo: Path, commit: str) -> str:
    """The commit's committer date, UTC, ISO 8601 (``2026-10-12T12:35:30+00:00``):
    SOURCE's ``committed`` and how fresh a compared ref was. From the epoch
    (``%ct``), not ``%cI``: git writes a UTC ``%cI`` as ``Z`` or as ``+00:00``
    depending on its version, and SOURCE's bytes must not depend on it."""
    epoch = _git(em_repo, "log", "-1", "--format=%ct", commit).decode().strip()
    return datetime.fromtimestamp(int(epoch), tz=timezone.utc).isoformat()


def run_check(
    em_repo: Path,
    ref: str,
    say: Callable[[str], None],
    public: bool = False,
    vendor_dir: Path = VENDOR_DIR,
) -> int:
    """``--check``: both questions, a line each (and a ``Fix:`` line under a
    no) through ``say``; 0 is two yeses. ``public`` leaves out what only the
    clone knows (``ref``'s commit and date), the clone's path and the
    ``NOTE`` lines (a commit read without NETWORK_VIEW)."""
    pinned = parse_source((vendor_dir / "SOURCE").read_text(encoding="utf-8"))
    clone = "<EM clone>" if public else em_repo
    status = 0
    drifted = check(em_repo, vendor_dir)
    if drifted:
        say(f"DRIFT — vendor/em/ is not what SOURCE's commit yields: {drifted}")
        say(
            f"Fix: python scripts/vendor_em.py --em-repo {clone} "
            f"--commit {pinned['commit']} (same pin), "
            "or --commit <newer sha> to move it"
        )
        status = 1
    else:
        say(
            f"OK — vendor/em/ is exactly what SOURCE's commit "
            f"({pinned['commit'][:12]}) yields"
        )
    if not public and _without_view(em_repo, pinned["commit"]):
        say(fallback_note(f"SOURCE's commit ({pinned['commit'][:12]})"))

    head = resolve_commit(em_repo, ref)
    seen = ref
    if not public:
        seen = f"{ref} = {head[:12]}, committed {committed_at(em_repo, head)}"
    if not contains(em_repo, pinned["commit"], head):
        say(
            f"STALE — {seen} does not contain SOURCE's commit "
            f"({pinned['commit'][:12]}): fetch the EM clone and run again"
        )
        return 1
    if not public and _without_view(em_repo, head):
        say(fallback_note(seen))
    _, ahead, unreadable = check_upstream(em_repo, head, vendor_dir)
    if ahead and unreadable:
        say(f"UPSTREAM DRIFT — {seen}: a re-vendor would change {ahead}")
        say(
            "Fix: a re-vendor waits on the UNREADABLE line below: it derives "
            "every file of vendor/em/, and refuses them all while one cannot be"
        )
        status = 1
    elif ahead:
        say(f"UPSTREAM DRIFT — {seen}: a re-vendor would change {ahead}")
        commit = "<the sha --check names on a clone>" if public else head
        say(
            f"Fix: python scripts/vendor_em.py --em-repo {clone} --commit {commit}, "
            f"then {SYNC_COMMANDS} (the parity tests name what the SDK must follow)"
        )
        status = 1
    if unreadable:
        where = (
            "; --check on a clone names where"
            if public
            else ": " + "; ".join(unreadable.values())
        )
        say(
            f"UNREADABLE — {seen}: {list(unreadable)} cannot be derived without "
            f"running Execution Market's code{where}"
        )
        say(
            f"Fix: Execution Market publishes the table resolved in {NETWORK_VIEW}"
            " at that ref, as it does since #803, or writes what the SDK copies as"
            " literals: vendor_em.py reads EM's code, it never runs it"
        )
        status = 1
    if not ahead and not unreadable:
        say(f"OK — {seen}: same vendored bytes, nothing to re-vendor")
    return status


def transport_cause(exc: BaseException) -> str | None:
    """The TRANSPORT_CAUSES entry a failed git call names, if it names one
    and neither an ACCESS_CAUSES entry (a refused key is not the network) nor
    SERVER_ANSWERED (a server that answered was reached)."""
    stderr = getattr(exc, "stderr", "")
    if not isinstance(exc, GitFailed):
        return None
    if SERVER_ANSWERED in stderr or any(c in stderr for c in ACCESS_CAUSES):
        return None
    return next((cause for cause in TRANSPORT_CAUSES if cause in stderr), None)


def public_check(em_repo: Path, ref: str, vendor_dir: Path = VENDOR_DIR) -> int:
    """``--check --public-log``: ``run_check(public=True)``, and its lines are
    all that reaches the output. Anything else written while it runs (a
    warning about EM's code, say) is dropped, and a failure is named by its
    exception class, not its message: a ``SyntaxError`` quotes the EM line it
    failed on, and git's stderr is not this script's to vouch for. A git
    failure whose cause is the network is NETWORK and EXIT_NETWORK, named by
    its TRANSPORT_CAUSES entry: the check did not finish, which is not drift.
    Unless it already found some: the blobs are fetched in two rounds (SOURCE's
    commit, then the newer ref), and a DRIFT the first round found stays 1."""
    out = sys.stdout
    found: list[str] = []

    def say(line: str) -> None:
        if line.startswith(
            ("DRIFT — ", "UPSTREAM DRIFT — ", "UNREADABLE — ", "STALE — ")
        ):
            found.append(line)
        print(line, file=out, flush=True)

    dropped = io.StringIO()
    try:
        with contextlib.redirect_stdout(dropped), contextlib.redirect_stderr(dropped):
            return run_check(em_repo, ref, say, public=True, vendor_dir=vendor_dir)
    except (Exception, SystemExit) as exc:
        cause = transport_cause(exc)
        if cause is not None:
            say(
                "NETWORK — the check did not finish: Execution Market could not be "
                f"reached ({cause}); run it again"
            )
            return 1 if found else EXIT_NETWORK
        say(
            f"ERROR — the check did not finish ({type(exc).__name__}); its message "
            "is left out of a public log, it may quote Execution Market. Run it "
            "on a clone: python scripts/vendor_em.py --em-repo <EM clone> --check"
        )
        return 1


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--em-repo", type=Path, required=True, help="EM clone")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--commit", help="ref to vendor (default: origin/main)")
    mode.add_argument(
        "--check",
        action="store_true",
        help="exit 1 if vendor/em/ is not what SOURCE's commit yields, or if "
        "the --upstream ref yields other bytes",
    )
    parser.add_argument(
        "--upstream",
        metavar="REF",
        help=f"with --check: the newer EM ref to compare (default {DEFAULT_UPSTREAM}"
        "; fetch the clone first)",
    )
    parser.add_argument(
        "--public-log",
        action="store_true",
        help="with --check: print only what is already public (vendored file "
        "names, SOURCE's commit), for a log anyone can read",
    )
    args = parser.parse_args()
    if args.upstream is not None and not args.check:
        parser.error("--upstream is only meaningful with --check")
    if args.public_log and not args.check:
        parser.error("--public-log is only meaningful with --check")

    if args.check:
        ref = args.upstream or DEFAULT_UPSTREAM
        if args.public_log:
            return public_check(args.em_repo, ref)
        return run_check(args.em_repo, ref, print)

    commit = resolve_commit(args.em_repo, args.commit or "origin/main")
    if _without_view(args.em_repo, commit):
        print(fallback_note(commit[:12]), flush=True)
    files = build(args.em_repo, commit)
    VENDOR_DIR.mkdir(parents=True, exist_ok=True)
    for name, data in files.items():
        (VENDOR_DIR / name).write_bytes(data)
    print(f"Vendored {REPO}@{commit[:12]} into vendor/em/. Now run: {SYNC_COMMANDS}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
