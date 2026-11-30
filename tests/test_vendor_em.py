"""The vendored Execution Market data (``vendor/em/``) and its extractor.

``tests/test_networks_sync.py`` and ``tests/test_enums_sync.py`` compare the
SDK against ``vendor/em/``; this file checks that ``vendor/em/`` is what
``vendor/em/SOURCE`` says (one sha256 per file), that it carries only the
fields the SDK reads (EM is private, this repository is public), and that
``scripts/vendor_em.py`` derives it from a COMMIT of an EM clone. The
extractor runs against a throwaway git repository with a fake backend: no
network, no EM clone needed.
"""

import hashlib
import importlib.util
import json
import os
import re
import shlex
import stat
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

SDK_ROOT = Path(__file__).resolve().parents[1]
VENDOR = SDK_ROOT / "vendor" / "em"
VENDOR_SCRIPT = SDK_ROOT / "scripts" / "vendor_em.py"


def _load_vendor_module():
    spec = importlib.util.spec_from_file_location("vendor_em", VENDOR_SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


vendor = _load_vendor_module()


def _source() -> dict:
    return vendor.parse_source((VENDOR / "SOURCE").read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# The vendored copy is what SOURCE says
# ---------------------------------------------------------------------------


def test_source_names_the_repo_a_full_commit_and_its_utc_date():
    fields = _source()
    assert fields["repo"] == "UltravioletaDAO/execution-market"
    assert re.fullmatch(r"[0-9a-f]{40}", fields["commit"])
    committed = datetime.fromisoformat(fields["committed"])
    assert committed.utcoffset() == timedelta(0)
    assert committed.isoformat() == fields["committed"]  # one spelling, not `Z`


def test_each_vendored_file_has_the_sha256_of_source():
    fields = _source()
    on_disk = sorted(p.name for p in VENDOR.iterdir() if p.name != "SOURCE")
    assert on_disk == sorted(vendor.UPSTREAM), (
        f"vendor/em/ holds {on_disk}; SOURCE hashes {sorted(vendor.UPSTREAM)}"
    )
    for name in vendor.UPSTREAM:
        digest = hashlib.sha256((VENDOR / name).read_bytes()).hexdigest()
        assert fields[name] == f"sha256={digest}", (
            f"vendor/em/{name} is not the file SOURCE hashes — re-vendor with "
            "python scripts/vendor_em.py --em-repo <EM clone>"
        )


def test_source_names_the_upstream_module_of_each_file():
    """networks.json's is EM's resolved registry, or the module at a commit
    older than it (EM#803)."""
    fields = _source()
    for name, path in vendor.UPSTREAM.items():
        upstream_path, digest = fields[f"{name} from"].split(" sha256=")
        if name == "networks.json":
            assert upstream_path in (path, vendor.NETWORK_MODULE)
        else:
            assert upstream_path == path
        assert re.fullmatch(r"[0-9a-f]{64}", digest)


def test_vendored_copy_holds_only_the_fields_the_sdk_reads():
    """Literal allowlists on purpose: widening what is copied out of a
    private repository has to change this test too."""
    networks = json.loads((VENDOR / "networks.json").read_text(encoding="utf-8"))
    assert networks
    for name, net in networks.items():
        assert set(net) <= {"chain_id", "network_type", "tokens", "escrow", "operator"}
        for flag in ("escrow", "operator"):
            assert isinstance(net.get(flag, False), bool), (name, flag)
        for symbol, token in net["tokens"].items():
            assert set(token) <= {"address", "name", "decimals"}, (name, symbol)
    enums = json.loads((VENDOR / "enums.json").read_text(encoding="utf-8"))
    assert list(enums) == [
        "TaskStatus",
        "TaskCategory",
        "EvidenceType",
        "TargetExecutorType",
    ]
    retry = json.loads((VENDOR / "retry.json").read_text(encoding="utf-8"))
    assert list(retry) == ["STATUS_TABLE", "EXCEPTION_TABLE", "TX_HASH_BODIES"]
    for status, should_retry in retry["STATUS_TABLE"]:
        assert type(status) is int and type(should_retry) is bool, status
    for name, should_retry in retry["EXCEPTION_TABLE"]:
        assert re.fullmatch(r"httpx\.[A-Za-z]+", name), name
        assert type(should_retry) is bool, name
    assert all(type(body) is dict for body in retry["TX_HASH_BODIES"])
    delegates = json.loads(
        (VENDOR / "feedback-delegate.json").read_text(encoding="utf-8")
    )
    assert delegates
    for network, row in delegates.items():
        assert set(row) == {"chain_id", "address"}, network
        assert type(row["chain_id"]) is int and row["chain_id"] > 0, network
        assert re.fullmatch(r"0x[0-9a-fA-F]{40}", row["address"]), network


def _no_git_env() -> dict:
    """os.environ without GIT_*: a hook (pre-push runs this suite) exports
    GIT_DIR & co, and git would act on that repository instead."""
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def test_vendored_files_keep_their_bytes_on_checkout():
    """The sha256 is of the bytes: a CRLF checkout (core.autocrlf on
    Windows) would break it, so git must not touch their line endings."""
    rules = (SDK_ROOT / ".gitattributes").read_text(encoding="utf-8").splitlines()
    assert "vendor/em/** -text" in rules
    if not (SDK_ROOT / ".git").exists():
        return  # an sdist: no git to ask, the rule above is all there is
    # What git will actually apply: a later line (`*.json text eol=crlf`)
    # must not override the rule.
    paths = [f"vendor/em/{name}" for name in (*vendor.UPSTREAM, "SOURCE")]
    applied = subprocess.run(
        ["git", "check-attr", "text", "eol", "--", *paths],
        cwd=SDK_ROOT,
        env=_no_git_env(),
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()
    assert applied == [
        line
        for path in paths
        for line in (f"{path}: text: unset", f"{path}: eol: unspecified")
    ]


# ---------------------------------------------------------------------------
# scripts/vendor_em.py against a fake EM clone
# ---------------------------------------------------------------------------

FAKE_REGISTRY = '''"""Fake backend registry: only the shape matters."""

from typing import Any, Dict

NETWORK_CONFIG: Dict[str, Dict[str, Any]] = {
    "base": {
        "chain_id": 8453,
        "network_type": "evm",
        "rpc_url": "https://rpc.example.invalid/KEY",
        "tokens": {
            "USDC": {"address": "0xA", "name": "USD Coin", "version": "2", "decimals": 6},
            "EURC": {"address": "0xB", "name": "EURC \u20ac", "version": "2"},
        },
        "escrow": "0xE",
        "deployer": "0xF",
        "operator": "0x0",
        "infra": {"collector": "0xC"},
        "internal_note": "not for the public repository",
    },
    "solana": {
        "network_type": "svm",
        "tokens": {"USDC": {"address": "So1", "name": "USD Coin", "decimals": 6}},
    },
    "base-sepolia": {
        "chain_id": 84532,
        "network_type": "evm",
        "tokens": {"USDC": {"address": "0xT", "name": "USDC", "decimals": 6}},
        "escrow": "0xE2",
        "operator": None,
    },
}
'''

FAKE_MODELS = '''"""Fake backend models: parsed, never imported."""

from enum import Enum

import module_that_does_not_exist  # importing this file would fail


class TaskStatus(str, Enum):
    PUBLISHED = "published"
    ACCEPTED = "accepted"


class TaskCategory(str, Enum):
    SIMPLE_ACTION = "simple_action"


class EvidenceType(str, Enum):
    PHOTO = "photo"


class TargetExecutorType(str, Enum):
    HUMAN = "human"
    ANY = "any"


class ApplicationStatus(str, Enum):
    PENDING = "pending"
'''

FAKE_RETRY = '''"""Fake EM retry suite: parsed, never imported."""

import httpx
from execution_market._signer import with_backoff  # importing this would fail

REPO_ROOT = "not a table"

STATUS_TABLE = [
    # (status, should_retry)
    (400, False),
    (503, True),
]

EXCEPTION_TABLE = [
    (httpx.ConnectError, True),
]

TX_HASH_BODIES = [
    {"transaction": {"hash": "0xabc"}},
    {"txHash": "0xabc"},
]


def test_cli_status_table():
    assert with_backoff
'''

FAKE_DELEGATE_A = "0x" + "aA" * 20
FAKE_DELEGATE_B = "0x" + "b1" * 20

#: A fake record: only ``version`` and ``deployments`` (with each row's
#: ``chain_id`` and ``address``) are the extractor's; every other key is made
#: up, and none of it may reach vendor/em/.
FAKE_DELEGATES = json.dumps(
    {
        "fake_text": "PRIVATENOTE: not for the public repository",
        "fake_map": {"fake_key": "0xPRIVATEMAP"},
        "deployments": {
            "base": {
                "chain_id": 8453,
                "address": FAKE_DELEGATE_A,
                "fake_row_key": "0xPRIVATEROW",
            },
            "base-sepolia": {
                "chain_id": 84532,
                "address": FAKE_DELEGATE_B,
                "fake_row_text": "PRIVATENOTE",
            },
        },
        "fake_list": [{"fake_key": "0xPRIVATELIST"}],
        "version": "v4",
    },
    indent=2,
)

EXPECTED_NETWORKS = {
    "base": {
        "chain_id": 8453,
        "network_type": "evm",
        "tokens": {
            "USDC": {"address": "0xA", "name": "USD Coin", "decimals": 6},
            "EURC": {"address": "0xB", "name": "EURC \u20ac"},
        },
        "escrow": True,
        "operator": True,
    },
    "solana": {
        "network_type": "svm",
        "tokens": {"USDC": {"address": "So1", "name": "USD Coin", "decimals": 6}},
    },
    "base-sepolia": {
        "chain_id": 84532,
        "network_type": "evm",
        "tokens": {"USDC": {"address": "0xT", "name": "USDC", "decimals": 6}},
        "escrow": True,
        "operator": False,
    },
}

EXPECTED_ENUMS = {
    "TaskStatus": {"PUBLISHED": "published", "ACCEPTED": "accepted"},
    "TaskCategory": {"SIMPLE_ACTION": "simple_action"},
    "EvidenceType": {"PHOTO": "photo"},
    "TargetExecutorType": {"HUMAN": "human", "ANY": "any"},
}

EXPECTED_RETRY = {
    "STATUS_TABLE": [[400, False], [503, True]],
    "EXCEPTION_TABLE": [["httpx.ConnectError", True]],
    "TX_HASH_BODIES": [{"transaction": {"hash": "0xabc"}}, {"txHash": "0xabc"}],
}

EXPECTED_DELEGATES = {
    "base": {"chain_id": 8453, "address": FAKE_DELEGATE_A},
    "base-sepolia": {"chain_id": 84532, "address": FAKE_DELEGATE_B},
}

DELEGATES = Path("contracts/deployments/feedback-delegate.json")


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def em_clone(tmp_path, monkeypatch):
    """A git repository shaped like EM, one commit. Returns (path, sha)."""
    # A hook (pre-push runs this suite) exports GIT_DIR & co: git would act
    # on THIS repository instead of the throwaway one (see _no_git_env).
    for key in [k for k in os.environ if k.startswith("GIT_")]:
        monkeypatch.delenv(key)
    # Fixed dates, the committer's after the author's and off UTC: SOURCE's
    # `committed` is the committer date, in UTC.
    monkeypatch.setenv("GIT_AUTHOR_DATE", "2026-01-01T00:00:00+0200")
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2026-01-02T03:04:05+0200")
    repo = tmp_path / "em"
    registry = repo / "mcp_server" / "integrations" / "x402" / "network_registry.py"
    registry.parent.mkdir(parents=True)
    registry.write_bytes(FAKE_REGISTRY.encode("utf-8"))
    (repo / "mcp_server" / "models.py").write_bytes(FAKE_MODELS.encode("utf-8"))
    (repo / "cli" / "tests").mkdir(parents=True)
    (repo / "cli" / "tests" / "test_retry.py").write_bytes(FAKE_RETRY.encode("utf-8"))
    (repo / DELEGATES).parent.mkdir(parents=True)
    (repo / DELEGATES).write_bytes(FAKE_DELEGATES.encode("utf-8"))
    (tmp_path / "no-hooks").mkdir()
    _git(repo, "init", "-q")
    _git(repo, "add", "mcp_server", "cli", "contracts")
    _git(
        repo,
        "-c",
        "user.name=test",
        "-c",
        "user.email=test@example.invalid",
        "-c",
        "commit.gpgsign=false",
        "-c",
        f"core.hooksPath={tmp_path / 'no-hooks'}",
        "commit",
        "-q",
        "-m",
        "fake backend",
    )
    return repo, _git(repo, "rev-parse", "HEAD")


def test_build_copies_only_the_allowlisted_network_fields(em_clone):
    repo, sha = em_clone
    networks = json.loads(vendor.build(repo, sha)["networks.json"])
    assert networks == EXPECTED_NETWORKS
    assert list(networks) == ["base", "solana", "base-sepolia"]  # backend order


def test_build_copies_only_the_enums_the_sdk_renders(em_clone):
    repo, sha = em_clone
    enums = json.loads(vendor.build(repo, sha)["enums.json"])
    assert enums == EXPECTED_ENUMS
    assert list(enums["TaskStatus"]) == ["PUBLISHED", "ACCEPTED"]  # backend order


def test_build_copies_only_the_retry_decision_table(em_clone):
    repo, sha = em_clone
    retry = json.loads(vendor.build(repo, sha)["retry.json"])
    assert retry == EXPECTED_RETRY
    assert list(retry) == ["STATUS_TABLE", "EXCEPTION_TABLE", "TX_HASH_BODIES"]


def test_build_copies_only_each_delegate_chain_and_address(em_clone):
    """Every other key of the record and of each row stays in EM: per
    network, its chain id and the address."""
    repo, sha = em_clone
    data = vendor.build(repo, sha)["feedback-delegate.json"]
    assert json.loads(data) == EXPECTED_DELEGATES
    assert list(json.loads(data)) == ["base", "base-sepolia"]  # upstream order
    for private in (b"PRIVATE", b"fake_"):
        assert private not in data, private


def _record(**change) -> str:
    record = json.loads(FAKE_DELEGATES)
    record.update(change)
    return json.dumps(record)


def _row(**change) -> str:
    deployments = json.loads(FAKE_DELEGATES)["deployments"]
    deployments["base"] = {**deployments["base"], **change}
    return _record(deployments=deployments)


@pytest.mark.parametrize(
    "source, match",
    [
        pytest.param(_record(version="v5"), "not a v4", id="another-version"),
        pytest.param(_record(version=None), "not a v4", id="no-version"),
        pytest.param("[]", "not a v4", id="not-an-object"),
        pytest.param(_record(deployments={}), "no deployments", id="no-deployments"),
        pytest.param(_record(deployments=[]), "no deployments", id="a-list"),
        pytest.param(_row(chain_id=0), "deployments.base", id="chain-0"),
        pytest.param(_row(chain_id=-1), "deployments.base", id="chain-negative"),
        pytest.param(_row(chain_id=True), "deployments.base", id="chain-true"),
        pytest.param(_row(chain_id="8453"), "deployments.base", id="chain-string"),
        pytest.param(_row(chain_id=None), "deployments.base", id="chain-absent"),
        pytest.param(
            _row(address="0X" + "aA" * 20), "deployments.base", id="address-0X"
        ),
        pytest.param(
            _row(address="0x" + "aA" * 19), "deployments.base", id="address-short"
        ),
        pytest.param(
            _row(address="0x" + "aA" * 20 + "\n"),
            "deployments.base",
            id="address-newline",
        ),
        pytest.param(_row(address=None), "deployments.base", id="address-absent"),
        pytest.param(_row(chain_id=84532), "same chain", id="two-rows-one-chain"),
    ],
)
def test_a_delegate_record_the_sdk_cannot_pin_is_refused(source, match):
    """Refused, not vendored: the SDK refuses every delegation this table does
    not name, so a row it cannot read is not one to guess at, and a new
    delegate version is a decision, not a re-vendor."""
    with pytest.raises(SystemExit, match=match):
        vendor.parse_feedback_delegates(source)


def test_source_dates_the_commit_with_its_committer_date_in_utc(em_clone):
    """The committer date (2026-01-02T03:04:05+0200), not the author's, and in
    UTC: git writes a UTC ``%cI`` as ``Z`` or ``+00:00`` depending on its
    version, and --check compares SOURCE's bytes across machines."""
    repo, sha = em_clone
    fields = vendor.parse_source(vendor.build(repo, sha)["SOURCE"].decode())
    assert fields["committed"] == "2026-01-02T01:04:05+00:00"


def test_build_reads_the_commit_not_the_working_tree(em_clone):
    repo, sha = em_clone
    models = repo / "mcp_server" / "models.py"
    committed = models.read_bytes()
    models.write_bytes(committed.replace(b'"photo"', b'"uncommitted"'))
    files = vendor.build(repo, sha)
    assert json.loads(files["enums.json"])["EvidenceType"] == {"PHOTO": "photo"}
    fields = vendor.parse_source(files["SOURCE"].decode())
    assert fields["enums.json from"] == (
        f"mcp_server/models.py sha256={hashlib.sha256(committed).hexdigest()}"
    )


def test_source_pins_the_full_commit_and_each_hash(em_clone):
    repo, sha = em_clone
    files = vendor.build(repo, vendor.resolve_commit(repo, "HEAD"))
    fields = vendor.parse_source(files["SOURCE"].decode())
    assert fields["repo"] == "UltravioletaDAO/execution-market"
    assert fields["commit"] == sha and len(sha) == 40
    for name in vendor.UPSTREAM:
        assert fields[name] == f"sha256={hashlib.sha256(files[name]).hexdigest()}"
    assert fields["networks.json from"].startswith(
        "mcp_server/integrations/x402/network_registry.py sha256="
    )


def test_rendered_files_are_ascii_lf_and_end_in_a_newline(em_clone):
    repo, sha = em_clone
    for name, data in vendor.build(repo, sha).items():
        assert data.endswith(b"\n") and b"\r" not in data, name
        data.decode("ascii")


def test_check_passes_on_a_fresh_vendor_and_names_each_edit(em_clone, tmp_path):
    repo, sha = em_clone
    out = tmp_path / "vendor"
    out.mkdir()
    for name, data in vendor.build(repo, sha).items():
        (out / name).write_bytes(data)
    assert vendor.check(repo, out) == []

    source = out / "SOURCE"
    pinned = source.read_bytes()
    source.write_bytes(pinned.replace(b"models.py sha256=", b"models.py sha256=0"))
    assert vendor.check(repo, out) == ["SOURCE"]
    source.write_bytes(pinned)

    networks = out / "networks.json"
    networks.write_bytes(networks.read_bytes().replace(b"0xA", b"0xa"))
    (out / "enums.json").unlink()
    assert vendor.check(repo, out) == ["networks.json", "enums.json"]


def test_a_backend_without_an_enum_the_sdk_renders_is_refused():
    with pytest.raises(SystemExit, match="TargetExecutorType"):
        vendor.project_enums(
            {k: v for k, v in EXPECTED_ENUMS.items() if k != "TargetExecutorType"}
        )


def test_a_retry_suite_without_its_table_is_refused():
    with pytest.raises(SystemExit, match="EXCEPTION_TABLE"):
        vendor.parse_retry_tables("STATUS_TABLE = []\nTX_HASH_BODIES = []\n")


def test_a_retry_table_that_is_not_plain_data_is_refused():
    """A table built by code is not data: refused, not evaluated."""
    with pytest.raises(SystemExit, match="STATUS_TABLE"):
        vendor.parse_retry_tables(
            "STATUS_TABLE = build()\nEXCEPTION_TABLE = []\nTX_HASH_BODIES = []\n"
        )


def test_a_backend_without_network_config_is_refused():
    with pytest.raises(SystemExit, match="NETWORK_CONFIG not found"):
        vendor.parse_network_config("OTHER_CONFIG = {}\n")


#: What EM's registry grew after the pin, on values the SDK never copies: an
#: env lookup with a fallback (an ``or``: the BoolOp ast.literal_eval refused,
#: and every weekly run with it), a helper's answer, a flag computed from
#: another. Only the shape is EM's; none of it is evaluated.
CODE_THE_SDK_NEVER_COPIES = (
    '        "deployment_contract": os.environ.get("FAKE_CONTRACT", "").strip()\n'
    "        or FAKE_DEFAULT_CONTRACT,\n"
    '        "fee_recipient": _from_env("FAKE_FEE_RECIPIENT"),\n'
    '        "testnet": not PRODUCTION,\n'
)
NOTE_LINE = '        "internal_note": "not for the public repository",\n'
USDC_TAIL = '"version": "2", "decimals": 6}'


def _with_code_the_sdk_never_copies(registry: str) -> str:
    """FAKE_REGISTRY with code in values the SDK never copies, of an entry
    and of a token."""
    assert registry.count(NOTE_LINE) == registry.count(USDC_TAIL) == 1
    return registry.replace(NOTE_LINE, NOTE_LINE + CODE_THE_SDK_NEVER_COPIES).replace(
        USDC_TAIL, USDC_TAIL[:-1] + ', "payment_enabled": not TESTNET}'
    )


def test_a_value_the_sdk_never_copies_may_be_code():
    """Only NETWORK_KEYS and TOKEN_KEYS are evaluated: code anywhere else is
    read past, not refused, and the copy is the same as without it."""
    registry = _with_code_the_sdk_never_copies(FAKE_REGISTRY)
    networks = vendor.project_networks(vendor.parse_network_config(registry))
    assert networks == EXPECTED_NETWORKS


def _one_entry(entry: str) -> str:
    """A registry whose NETWORK_CONFIG holds one entry, ``x``, on line 2."""
    return "NETWORK_CONFIG = {\n" + f'    "x": {entry},\n' + "}\n"


_X = "NETWORK_CONFIG['x']"
_USDC = f"{_X}['tokens']['USDC']"
_CALL = "is a Call, not a literal"
_NAME = "is a Name, not a literal"
_CALL_NOT_A_DICT = "is a Call, not a dict literal"
_SPREAD = "spreads another mapping (**)"


#: What the SDK copies, written as code: refused, by where it is, not guessed.
@pytest.mark.parametrize(
    "registry, where, what",
    [
        (_one_entry("_fake_config(testnet=True)"), _X, _CALL_NOT_A_DICT),
        (
            _one_entry('{"chain_id": 1 if TESTNET else 2}'),
            f"{_X}['chain_id']",
            "is a IfExp, not a literal",
        ),
        (_one_entry('{"network_type": TYPE}'), f"{_X}['network_type']", _NAME),
        # literal_eval says TypeError, not ValueError: an unhashable key.
        (
            _one_entry('{"chain_id": {[1]: 2}}'),
            f"{_X}['chain_id']",
            "is a Dict, not a literal",
        ),
        (_one_entry('{"escrow": _configured("E")}'), f"{_X}['escrow']", _CALL),
        (
            _one_entry('{"operator": OPERATOR or None}'),
            f"{_X}['operator']",
            "is a BoolOp, not a literal",
        ),
        (_one_entry('{**BASE, "chain_id": 1}'), _X, _SPREAD),
        (_one_entry("{CHAIN_ID: 1}"), f"a key of {_X}", _NAME),
        (_one_entry('{"tokens": _tokens()}'), f"{_X}['tokens']", _CALL_NOT_A_DICT),
        (_one_entry('{"tokens": {**USDC}}'), f"{_X}['tokens']", _SPREAD),
        (_one_entry('{"tokens": {SYMBOL: {}}}'), f"a key of {_X}['tokens']", _NAME),
        (_one_entry('{"tokens": {"USDC": _usdc()}}'), _USDC, _CALL_NOT_A_DICT),
        (_one_entry('{"tokens": {"USDC": {**USDC}}}'), _USDC, _SPREAD),
        (_one_entry('{"tokens": {"USDC": {"name": N}}}'), f"{_USDC}['name']", _NAME),
        (_one_entry('{"tokens": {"USDC": {KEY: 6}}}'), f"a key of {_USDC}", _NAME),
        ("NETWORK_CONFIG = fake_build()\n", "NETWORK_CONFIG", _CALL_NOT_A_DICT),
        ("NETWORK_CONFIG = {**OTHER}\n", "NETWORK_CONFIG", _SPREAD),
        ("NETWORK_CONFIG = {NAME: {}}\n", "a key of NETWORK_CONFIG", _NAME),
    ],
)
def test_what_the_sdk_copies_written_as_code_is_refused(registry, where, what):
    line = 2 if registry.startswith("NETWORK_CONFIG = {\n") else 1
    with pytest.raises(vendor.NotLiteral) as refused:
        vendor.parse_network_config(registry)
    path = vendor.NETWORK_MODULE
    assert str(refused.value) == f"{where} in {path} (line {line}) {what}"


def test_a_value_on_several_lines_is_named_by_its_first():
    """EM writes its ``or`` over two lines: the line named is where it starts."""
    registry = (
        "NETWORK_CONFIG = {\n"
        '    "x": {\n'
        '        "escrow": os.environ.get("FAKE_ESCROW", "").strip()\n'
        "        or FAKE_DEFAULT_ESCROW,\n"
        "    },\n"
        "}\n"
    )
    with pytest.raises(vendor.NotLiteral) as refused:
        vendor.parse_network_config(registry)
    assert str(refused.value) == (
        f"NETWORK_CONFIG['x']['escrow'] in {vendor.NETWORK_MODULE}"
        " (line 3) is a BoolOp, not a literal"
    )


def test_every_entry_it_cannot_read_is_named_by_where_never_by_value():
    """All of them at once, the readable ones left out; the line, never the
    code there (EM is private, and the message reaches a clone's log)."""
    registry = (
        "NETWORK_CONFIG = {\n"
        '    "a": _fake_config("PRIVATE_CANARY"),\n'
        '    "b": {"chain_id": 1, "rpc_url": _rpc("PRIVATE_CANARY")},\n'
        '    "c": {"escrow": ADDRESSES["PRIVATE_CANARY"]},\n'
        "}\n"
    )
    path = vendor.NETWORK_MODULE

    with pytest.raises(vendor.NotLiteral) as refused:
        vendor.parse_network_config(registry)

    assert str(refused.value) == (
        f"NETWORK_CONFIG['a'] in {path} (line 2) is a Call, not a dict literal; "
        f"NETWORK_CONFIG['c']['escrow'] in {path} (line 4) is a Subscript, "
        "not a literal"
    )


def test_an_unknown_commit_is_refused(em_clone):
    repo, _ = em_clone
    with pytest.raises(SystemExit, match="git rev-parse"):
        vendor.resolve_commit(repo, "0" * 40)


def test_a_missing_git_is_named(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))  # an empty directory: no git
    with pytest.raises(SystemExit, match="git not found"):
        vendor.resolve_commit(tmp_path, "HEAD")


def test_check_does_not_take_a_commit(tmp_path):
    """--check always rebuilds at SOURCE's commit; a --commit next to it
    would be silently ignored, so it is refused."""
    result = subprocess.run(
        [sys.executable, str(VENDOR_SCRIPT), "--em-repo", str(tmp_path)]
        + ["--check", "--commit", "HEAD"],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 2
    assert "not allowed with" in result.stderr


# ---------------------------------------------------------------------------
# --check against Execution Market's newer commits (the periodic job)
# ---------------------------------------------------------------------------


def _commit(repo: Path, tmp_path: Path, message: str) -> str:
    _git(repo, "add", "-A")
    _git(
        repo,
        "-c",
        "user.name=test",
        "-c",
        "user.email=test@example.invalid",
        "-c",
        "commit.gpgsign=false",
        "-c",
        f"core.hooksPath={tmp_path / 'no-hooks'}",
        "commit",
        "-q",
        "--allow-empty",
        "-m",
        message,
    )
    return _git(repo, "rev-parse", "HEAD")


def _fetched(repo: Path, sha: str) -> None:
    """What ``git fetch origin`` leaves behind: ``origin/main`` at ``sha``."""
    _git(repo, "update-ref", "refs/remotes/origin/main", sha)


@pytest.fixture
def sdk_tree(em_clone, tmp_path):
    """This repository's two scripts in a throwaway SDK tree whose
    ``vendor/em/`` is vendored at the fake clone's first commit: SOURCE is
    intact, and ``--check`` runs as a maintainer runs it, as a process."""
    repo, sha = em_clone
    root = tmp_path / "sdk"
    (root / "scripts").mkdir(parents=True)
    for name in ("vendor_em.py", "sync_enums.py"):
        (root / "scripts" / name).write_bytes(
            (SDK_ROOT / "scripts" / name).read_bytes()
        )
    (root / "vendor" / "em").mkdir(parents=True)
    for name, data in vendor.build(repo, sha).items():
        (root / "vendor" / "em" / name).write_bytes(data)
    return root


def _check(
    root: Path, repo: Path, *extra: str, env: dict | None = None
) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(root / "scripts" / "vendor_em.py")]
        + ["--em-repo", str(repo), "--check", *extra],
        capture_output=True,
        text=True,
        env={**_no_git_env(), **(env or {})},
    )


REGISTRY = Path("mcp_server/integrations/x402/network_registry.py")


def test_check_flags_an_upstream_that_changed_what_the_sdk_mirrors(
    em_clone, sdk_tree, tmp_path
):
    """SOURCE intact, EM's registry changed on origin/main: drift. Checking
    only SOURCE's commit, --check said OK here and stayed blind to EM."""
    repo, pinned = em_clone
    registry = repo / REGISTRY
    registry.write_bytes(registry.read_bytes().replace(b'"0xA"', b'"0xA2"'))
    head = _commit(repo, tmp_path, "the USDC address changes upstream")
    _fetched(repo, head)

    result = _check(sdk_tree, repo)

    assert result.returncode == 1, result.stdout + result.stderr
    assert "networks.json" in result.stdout
    assert "enums.json" not in result.stdout
    assert head[:12] in result.stdout
    assert f"OK — vendor/em/ is exactly what SOURCE's commit ({pinned[:12]})" in (
        result.stdout
    )


def test_check_flags_an_enum_member_added_upstream(em_clone, sdk_tree, tmp_path):
    repo, _ = em_clone
    models = repo / "mcp_server" / "models.py"
    models.write_bytes(
        models.read_bytes().replace(
            b'    ACCEPTED = "accepted"\n',
            b'    ACCEPTED = "accepted"\n    EXPIRED = "expired"\n',
        )
    )
    _fetched(repo, _commit(repo, tmp_path, "a new task status"))

    result = _check(sdk_tree, repo)

    assert result.returncode == 1, result.stdout + result.stderr
    assert "enums.json" in result.stdout
    assert "networks.json" not in result.stdout


def test_check_flags_a_retry_policy_changed_upstream(em_clone, sdk_tree, tmp_path):
    repo, _ = em_clone
    suite = repo / "cli" / "tests" / "test_retry.py"
    suite.write_bytes(suite.read_bytes().replace(b"(503, True)", b"(503, False)"))
    _fetched(repo, _commit(repo, tmp_path, "503 is no longer retried"))

    result = _check(sdk_tree, repo)

    assert result.returncode == 1, result.stdout + result.stderr
    assert "a re-vendor would change ['retry.json']" in result.stdout


def test_check_flags_a_delegate_redeployed_upstream(em_clone, sdk_tree, tmp_path):
    """A new delegate address is what the SDK must not miss: it refuses every
    delegation its table does not name, so EM's next delegate is refused until
    a re-vendor carries it. The weekly run says so, without the address."""
    repo, pinned = em_clone
    record = repo / DELEGATES
    record.write_bytes(
        record.read_bytes().replace(FAKE_DELEGATE_A.encode(), b"0x" + b"cC" * 20)
    )
    _fetched(repo, _commit(repo, tmp_path, "base gets a new FeedbackDelegate"))

    result = _check(sdk_tree, repo)
    public = _check(sdk_tree, repo, "--public-log")

    assert result.returncode == public.returncode == 1, result.stdout
    assert "a re-vendor would change ['feedback-delegate.json']" in result.stdout
    assert _public(public, pinned)[1] == (
        "UPSTREAM DRIFT — origin/main: a re-vendor would change "
        "['feedback-delegate.json']"
    )
    assert "cC" * 20 not in result.stdout + public.stdout


def test_check_is_green_when_only_a_delegate_note_changes(em_clone, sdk_tree, tmp_path):
    repo, _ = em_clone
    record = repo / DELEGATES
    record.write_bytes(record.read_bytes().replace(b"PRIVATENOTE", b"OTHERNOTE"))
    _fetched(repo, _commit(repo, tmp_path, "a note of the record changes"))

    result = _check(sdk_tree, repo)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "same vendored bytes" in result.stdout


def test_check_is_green_when_upstream_yields_the_same_bytes(
    em_clone, sdk_tree, tmp_path
):
    """A newer EM commit is not drift by itself: EM commits every day and
    most commits change nothing the SDK mirrors. Here the registry changes a
    field that is never copied (the RPC URL) and a later commit touches
    another module: the vendored bytes are the same, so it is green."""
    repo, pinned = em_clone
    registry = repo / REGISTRY
    registry.write_bytes(
        registry.read_bytes().replace(b"rpc.example.invalid", b"rpc2.example.invalid")
    )
    _commit(repo, tmp_path, "an RPC URL changes")
    (repo / "mcp_server" / "other.py").write_bytes(b"X = 1\n")
    head = _commit(repo, tmp_path, "another module")
    _fetched(repo, head)

    result = _check(sdk_tree, repo)

    assert result.returncode == 0, result.stdout + result.stderr
    assert head[:12] in result.stdout
    assert head != pinned


def test_check_is_green_when_upstream_writes_as_code_only_what_it_never_copies(
    em_clone, sdk_tree, tmp_path
):
    """Every weekly run from 2026-11-09 on said ERROR (ValueError): EM's
    registry wrote, as code, values the SDK never copies, and the check
    literal_eval'd the whole table. Read past, they yield the same bytes."""
    repo, pinned = em_clone
    registry = repo / REGISTRY
    registry.write_bytes(
        _with_code_the_sdk_never_copies(registry.read_bytes().decode("utf-8")).encode(
            "utf-8"
        )
    )
    _fetched(repo, _commit(repo, tmp_path, "values the SDK never copies are code"))

    result = _check(sdk_tree, repo)
    public = _check(sdk_tree, repo, "--public-log")

    assert result.returncode == 0, result.stdout + result.stderr
    assert "same vendored bytes" in result.stdout
    assert public.returncode == 0, public.stdout
    assert _public(public, pinned) == [
        f"OK — vendor/em/ is exactly what SOURCE's commit ({pinned[:12]}) yields",
        "OK — origin/main: same vendored bytes, nothing to re-vendor",
    ]


#: An entry built by a helper, as one of EM's has been since the pin: its
#: escrow is an env lookup, so what it holds is known only by running EM.
CALL_HELPER = (
    "def _fake_config():\n"
    '    return {"network_type": "svm", "escrow": _configured("FAKE_ESCROW")}\n'
    "\n\n"
)
SOLANA_ENTRY = (
    '    "solana": {\n'
    '        "network_type": "svm",\n'
    '        "tokens": {"USDC": {"address": "So1", "name": "USD Coin", "decimals": 6}},\n'
    "    },\n"
)
SOLANA_BY_A_CALL = '    "solana": _fake_config(),'
UNREADABLE_PUBLIC = (
    "UNREADABLE — origin/main: ['networks.json'] cannot be derived without "
    "running Execution Market's code; --check on a clone names where"
)
UNREADABLE_FIX = (
    "Fix: Execution Market publishes the table resolved in "
    "mcp_server/integrations/x402/network_registry.sdk.json at that ref, as it "
    "does since #803, or writes what the SDK copies as literals: vendor_em.py "
    "reads EM's code, it never runs it"
)
DRIFT_FIX_WAITS = (
    "Fix: a re-vendor waits on the UNREADABLE line below: it derives every "
    "file of vendor/em/, and refuses them all while one cannot be"
)


def _with_an_entry_built_by_a_call(registry: str) -> tuple[str, int]:
    """FAKE_REGISTRY with ``solana`` built by a call, and that entry's line."""
    assert registry.count(SOLANA_ENTRY) == registry.count("NETWORK_CONFIG:") == 1
    registry = registry.replace(
        "NETWORK_CONFIG:", CALL_HELPER + "NETWORK_CONFIG:"
    ).replace(SOLANA_ENTRY, SOLANA_BY_A_CALL + "\n")
    return registry, registry.splitlines().index(SOLANA_BY_A_CALL) + 1


def test_check_names_a_table_it_cannot_read_and_still_compares_the_rest(
    em_clone, sdk_tree, tmp_path
):
    """A network table it cannot read must not blind the check to the other
    files: here a redeployed FeedbackDelegate, the table the SDK lets an
    EIP-7702 authorization point at. Red with both; on a clone, where."""
    repo, pinned = em_clone
    registry = repo / REGISTRY
    text, line = _with_an_entry_built_by_a_call(registry.read_bytes().decode("utf-8"))
    registry.write_bytes(text.encode("utf-8"))
    record = repo / DELEGATES
    record.write_bytes(
        record.read_bytes().replace(FAKE_DELEGATE_A.encode(), b"0x" + b"cC" * 20)
    )
    head = _commit(repo, tmp_path, "an entry built by a call, and a new delegate")
    _fetched(repo, head)

    result = _check(sdk_tree, repo)
    public = _check(sdk_tree, repo, "--public-log")

    assert result.returncode == public.returncode == 1, result.stdout + result.stderr
    assert "a re-vendor would change ['feedback-delegate.json']" in result.stdout
    (unreadable,) = [
        line for line in result.stdout.splitlines() if line.startswith("UNREADABLE")
    ]
    assert f"UNREADABLE — origin/main = {head[:12]}, committed " in unreadable
    assert unreadable.endswith(
        ": ['networks.json'] cannot be derived without running Execution "
        f"Market's code: NETWORK_CONFIG['solana'] in {REGISTRY.as_posix()} "
        f"(line {line}) is a Call, not a dict literal"
    )
    # Why, on a clone: that ref has no resolved registry (EM#803).
    seen = unreadable.split(": ['networks.json']")[0].removeprefix("UNREADABLE — ")
    assert vendor.fallback_note(seen) in result.stdout.splitlines()
    lines = _public(public, pinned)
    assert lines[:2] == [
        f"OK — vendor/em/ is exactly what SOURCE's commit ({pinned[:12]}) yields",
        "UPSTREAM DRIFT — origin/main: a re-vendor would change "
        "['feedback-delegate.json']",
    ]
    assert lines[2:] == [DRIFT_FIX_WAITS, UNREADABLE_PUBLIC, UNREADABLE_FIX]
    assert "cC" * 20 not in result.stdout + public.stdout


def test_check_compares_the_networks_it_can_read_beside_one_it_cannot(
    em_clone, sdk_tree, tmp_path
):
    """While an entry is UNREADABLE, a change to a network the SDK has must
    not hide behind it: the entries it can read are compared, the one it
    cannot left out of both sides."""
    repo, pinned = em_clone
    registry = repo / REGISTRY
    text, _ = _with_an_entry_built_by_a_call(registry.read_bytes().decode("utf-8"))
    registry.write_bytes(text.replace('"0xA"', '"0xA2"').encode("utf-8"))
    _fetched(repo, _commit(repo, tmp_path, "an entry by a call; base's USDC moves"))

    result = _check(sdk_tree, repo, "--public-log")

    assert result.returncode == 1, result.stdout
    assert _public(result, pinned) == [
        f"OK — vendor/em/ is exactly what SOURCE's commit ({pinned[:12]}) yields",
        "UPSTREAM DRIFT — origin/main: a re-vendor would change ['networks.json']",
        DRIFT_FIX_WAITS,
        UNREADABLE_PUBLIC,
        UNREADABLE_FIX,
    ]


def test_what_it_read_beside_what_it_could_not_leaves_those_out_of_both(tmp_path):
    vendored = tmp_path / "networks.json"
    vendored.write_bytes(vendor.render_json({"a": {"chain_id": 1}}))
    refused = vendor.NotLiteral("fake")
    refused.readable = {"a": {"chain_id": 1}, "b": {"chain_id": 2}}
    refused.entries = ("b",)

    assert not vendor._read_part_changed(refused, vendored)
    refused.readable = {"a": {"chain_id": 3}}
    assert vendor._read_part_changed(refused, vendored)
    refused.readable = None  # NETWORK_CONFIG itself is code: nothing read
    assert not vendor._read_part_changed(refused, vendored)
    refused.readable = {"a": {"chain_id": 1}}
    assert vendor._read_part_changed(refused, tmp_path / "gone.json")


def test_check_is_red_when_a_table_it_cannot_read_is_all_it_finds(
    em_clone, sdk_tree, tmp_path
):
    """Nothing else changed upstream: that file still has no answer, so the
    run is not green, and does not say the bytes are the same."""
    repo, pinned = em_clone
    registry = repo / REGISTRY
    text, _ = _with_an_entry_built_by_a_call(registry.read_bytes().decode("utf-8"))
    registry.write_bytes(text.encode("utf-8"))
    _fetched(repo, _commit(repo, tmp_path, "an entry built by a call"))

    result = _check(sdk_tree, repo, "--public-log")

    assert result.returncode == 1, result.stdout
    assert _public(result, pinned) == [
        f"OK — vendor/em/ is exactly what SOURCE's commit ({pinned[:12]}) yields",
        UNREADABLE_PUBLIC,
        UNREADABLE_FIX,
    ]


def test_vendoring_refuses_a_table_it_cannot_read(em_clone, sdk_tree, tmp_path):
    """Vendored without the entry it cannot read, the SDK would drop a
    network EM has: refused, by where, and vendor/em/ is left as it was."""
    repo, _ = em_clone
    registry = repo / REGISTRY
    text, line = _with_an_entry_built_by_a_call(registry.read_bytes().decode("utf-8"))
    registry.write_bytes(text.encode("utf-8"))
    head = _commit(repo, tmp_path, "an entry built by a call")
    vendored = sdk_tree / "vendor" / "em"
    before = {path.name: path.read_bytes() for path in vendored.iterdir()}

    result = subprocess.run(
        [sys.executable, str(sdk_tree / "scripts" / "vendor_em.py")]
        + ["--em-repo", str(repo), "--commit", head],
        capture_output=True,
        text=True,
        env=_no_git_env(),
    )

    assert result.returncode == 1, result.stdout + result.stderr
    assert (
        f"NETWORK_CONFIG['solana'] in {REGISTRY.as_posix()} (line {line}) is a Call"
    ) in result.stderr
    assert {path.name: path.read_bytes() for path in vendored.iterdir()} == before


def test_check_reads_the_ref_it_is_given(em_clone, sdk_tree, tmp_path):
    """--upstream names the ref; origin/main is only the default."""
    repo, pinned = em_clone
    _fetched(repo, pinned)
    registry = repo / REGISTRY
    registry.write_bytes(registry.read_bytes().replace(b'"0xA"', b'"0xA2"'))
    head = _commit(repo, tmp_path, "the USDC address changes upstream")

    assert _check(sdk_tree, repo).returncode == 0
    flagged = _check(sdk_tree, repo, "--upstream", head)
    assert flagged.returncode == 1, flagged.stdout + flagged.stderr
    assert "networks.json" in flagged.stdout


def test_check_names_a_vendored_file_that_is_gone_on_both_lines(em_clone, sdk_tree):
    repo, pinned = em_clone
    _fetched(repo, pinned)
    (sdk_tree / "vendor" / "em" / "enums.json").unlink()

    result = _check(sdk_tree, repo)

    assert result.returncode == 1, result.stdout + result.stderr
    assert "DRIFT — vendor/em/ is not what SOURCE's commit yields: ['enums.json']" in (
        result.stdout
    )
    assert "a re-vendor would change ['enums.json']" in result.stdout


def test_check_against_a_ref_behind_source_is_not_drift(em_clone, sdk_tree, tmp_path):
    """A clone that was not fetched answers with an OLDER commit than the
    pin. That is no answer, and certainly not "re-vendor the older one"."""
    repo, older = em_clone
    registry = repo / REGISTRY
    registry.write_bytes(registry.read_bytes().replace(b'"0xA"', b'"0xA2"'))
    newer = _commit(repo, tmp_path, "EM moves on")
    for name, data in vendor.build(repo, newer).items():  # SOURCE pins `newer`
        (sdk_tree / "vendor" / "em" / name).write_bytes(data)
    _fetched(repo, older)  # origin/main never fetched past `older`

    result = _check(sdk_tree, repo)

    assert result.returncode == 1, result.stdout + result.stderr
    assert f"STALE — origin/main = {older[:12]}" in result.stdout
    assert "--commit" not in result.stdout
    assert "UPSTREAM DRIFT" not in result.stdout


def test_check_without_the_upstream_ref_is_not_green(em_clone, sdk_tree):
    """A clone that was never fetched has no origin/main: that is no answer,
    so it must not read as one."""
    repo, _ = em_clone

    result = _check(sdk_tree, repo)

    assert result.returncode != 0
    assert "origin/main" in result.stderr


def test_check_prints_no_execution_market_content(em_clone, sdk_tree, tmp_path):
    """EM is private: what --check prints (a log, a job's output) names
    files and commits, never the data that changed."""
    repo, _ = em_clone
    registry = repo / REGISTRY
    registry.write_bytes(registry.read_bytes().replace(b'"0xA"', b'"0xPRIVATEADDRESS"'))
    _fetched(repo, _commit(repo, tmp_path, "the USDC address changes upstream"))

    result = _check(sdk_tree, repo)

    assert result.returncode == 1
    assert "PRIVATEADDRESS" not in result.stdout + result.stderr


def test_upstream_is_only_meaningful_with_check(tmp_path):
    result = subprocess.run(
        [sys.executable, str(VENDOR_SCRIPT), "--em-repo", str(tmp_path)]
        + ["--upstream", "origin/main"],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 2
    assert "--upstream" in result.stderr


# ---------------------------------------------------------------------------
# networks.json from EM's resolved registry (EM#803), and without it
# ---------------------------------------------------------------------------

VIEW = Path(vendor.NETWORK_VIEW)
_EURC_NAME = EXPECTED_NETWORKS["base"]["tokens"]["EURC"]["name"]

#: EM's resolved registry for FAKE_REGISTRY, as EM's generator writes it: what
#: the SDK copies, escrow and operator as the address they resolve to (null:
#: none), and EM's own keys beside the networks, none of which may reach
#: vendor/em/.
FAKE_VIEW = {
    "about": ["PRIVATENOTE: not for the public repository"],
    "copied_keys": {
        "network": ["chain_id", "network_type", "tokens", "escrow", "operator"],
        "token": ["address", "name", "decimals"],
    },
    "networks": {
        "base": {
            "chain_id": 8453,
            "network_type": "evm",
            "tokens": {
                "USDC": {"address": "0xA", "name": "USD Coin", "decimals": 6},
                # Not ASCII (FAKE_REGISTRY's EURC name): JSON escapes it.
                "EURC": {"address": "0xB", "name": _EURC_NAME},
            },
            "escrow": "0xE",
            "operator": "0x0",
        },
        "solana": {
            "network_type": "svm",
            "tokens": {"USDC": {"address": "So1", "name": "USD Coin", "decimals": 6}},
        },
        "base-sepolia": {
            "chain_id": 84532,
            "network_type": "evm",
            "tokens": {"USDC": {"address": "0xT", "name": "USDC", "decimals": 6}},
            "escrow": "0xE2",
            "operator": None,
        },
    },
}


def _view_bytes(view: dict) -> bytes:
    return (json.dumps(view, indent=2) + "\n").encode("ascii")


@pytest.fixture
def em_view(em_clone, tmp_path):
    """The fake EM as Execution Market went past EM#803: its first commit has
    no resolved registry (as SOURCE's pin before 0.13.0), the second adds it,
    and builds ``solana`` by a call in the module, as EM builds robinhood:
    unreadable with ast, resolved in the view. Returns (path, first, second)."""
    repo, before = em_clone
    registry = repo / REGISTRY
    text, _ = _with_an_entry_built_by_a_call(registry.read_bytes().decode("utf-8"))
    registry.write_bytes(text.encode("utf-8"))
    (repo / VIEW).write_bytes(_view_bytes(FAKE_VIEW))
    return repo, before, _commit(repo, tmp_path, "EM publishes the resolved registry")


def test_build_reads_the_resolved_registry_where_the_commit_has_one(em_view):
    """The entry the module builds by a call, refused by ast, is read from
    the view; SOURCE names the view, and the bytes are the module's where it
    could read them."""
    repo, before, after = em_view
    files = vendor.build(repo, after)

    assert json.loads(files["networks.json"]) == EXPECTED_NETWORKS
    assert files["networks.json"] == vendor.build(repo, before)["networks.json"]
    fields = vendor.parse_source(files["SOURCE"].decode())
    view = hashlib.sha256(_view_bytes(FAKE_VIEW)).hexdigest()
    assert fields["networks.json from"] == f"{vendor.NETWORK_VIEW} sha256={view}"
    assert b"PRIVATENOTE" not in b"".join(files.values())
    with pytest.raises(vendor.NotLiteral):  # what the view spares the SDK
        vendor.parse_network_config(
            _git(repo, "show", f"{after}:{REGISTRY.as_posix()}")
        )


def test_a_commit_without_the_resolved_registry_is_read_from_the_module(em_view):
    repo, before, after = em_view
    assert vendor.upstream_path(repo, before, "networks.json") == vendor.NETWORK_MODULE
    assert vendor.upstream_path(repo, after, "networks.json") == vendor.NETWORK_VIEW
    # git show reads `<commit>:<path>` from the root wherever git runs; so
    # must the question, or a clone named by a subdirectory reads the module.
    inside = repo / "mcp_server"
    assert vendor.upstream_path(inside, after, "networks.json") == vendor.NETWORK_VIEW
    fields = vendor.parse_source(vendor.build(repo, before)["SOURCE"].decode())
    assert fields["networks.json from"].startswith(f"{vendor.NETWORK_MODULE} sha256=")
    for name in ("enums.json", "retry.json", "feedback-delegate.json"):
        assert vendor.upstream_path(repo, before, name) == vendor.UPSTREAM[name]


def test_the_resolved_registry_is_reduced_to_what_the_sdk_copies():
    """A key EM's view copies and the SDK does not stays out; escrow and
    operator become whether they resolve; a key the view leaves out stays
    out."""
    view = json.loads(_view_bytes(FAKE_VIEW))
    view["copied_keys"]["network"].append("rpc_url")
    view["copied_keys"]["token"].append("version")
    view["networks"]["base"]["rpc_url"] = "https://rpc.example.invalid/KEY"
    view["networks"]["base"]["tokens"]["USDC"]["version"] = "2"

    networks = vendor.project_networks(vendor.parse_network_view(json.dumps(view)))

    assert networks == EXPECTED_NETWORKS
    assert "escrow" not in networks["solana"]


def _view(**change) -> str:
    """FAKE_VIEW with its top-level keys changed (None deletes one)."""
    view = {**json.loads(_view_bytes(FAKE_VIEW)), **change}
    return json.dumps({k: v for k, v in view.items() if v is not None})


_NETWORK_KEYS = ["chain_id", "network_type", "tokens", "escrow", "operator"]
_TOKEN_KEYS = ["address", "name", "decimals"]
_COPIED_NETWORK = "copied_keys.network"
_NOT_A_NETWORK = "networks.x in .*network_registry.sdk.json is not a network"


#: What makes the view unreadable to the SDK: refused, not guessed at.
@pytest.mark.parametrize(
    "source, match",
    [
        # An entry without `operator` would read as "no operator" when the
        # view never copied it: a network that runs escrow, hidden.
        (
            _view(copied_keys={"network": _NETWORK_KEYS[:4], "token": _TOKEN_KEYS}),
            _COPIED_NETWORK,
        ),
        (
            _view(copied_keys={"network": _NETWORK_KEYS, "token": _TOKEN_KEYS[:2]}),
            "copied_keys.token",
        ),
        (_view(copied_keys=None), _COPIED_NETWORK),
        (
            _view(copied_keys={"network": " ".join(_NETWORK_KEYS), "token": []}),
            _COPIED_NETWORK,
        ),
        (_view(networks=None), "no networks in"),
        (_view(networks={}), "no networks in"),
        (_view(networks={"x": ["chain_id"]}), _NOT_A_NETWORK),
        (_view(networks={"x": {"tokens": ["USDC"]}}), _NOT_A_NETWORK),
        (_view(networks={"x": {"tokens": {"USDC": "0xA"}}}), _NOT_A_NETWORK),
        (json.dumps([FAKE_VIEW]), _COPIED_NETWORK),
    ],
)
def test_a_resolved_registry_the_sdk_cannot_read_is_refused(source, match):
    with pytest.raises(SystemExit, match=match):
        vendor.parse_network_view(source)


def test_a_view_without_a_copied_key_is_refused_by_the_check_and_the_vendoring(
    em_view, sdk_tree, tmp_path
):
    """The guard, end to end: a view that no longer copies ``operator`` would
    vendor every network as without one (``get_escrow_networks()`` empty), and
    a weekly run would call that drift. It is refused instead: --check fails,
    in a public log by the class alone, and a re-vendor leaves vendor/em/ as
    it was."""
    repo, pinned, _ = em_view
    view = json.loads(_view_bytes(FAKE_VIEW))
    view["copied_keys"]["network"].remove("operator")
    for entry in view["networks"].values():
        entry.pop("operator", None)
    (repo / VIEW).write_bytes(_view_bytes(view))
    head = _commit(repo, tmp_path, "the view stops copying operator")
    _fetched(repo, head)
    vendored = sdk_tree / "vendor" / "em"
    before = {path.name: path.read_bytes() for path in vendored.iterdir()}

    plain = _check(sdk_tree, repo)
    public = _check(sdk_tree, repo, "--public-log")
    revendor = subprocess.run(
        [sys.executable, str(sdk_tree / "scripts" / "vendor_em.py")]
        + ["--em-repo", str(repo), "--commit", head],
        capture_output=True,
        text=True,
        env=_no_git_env(),
    )

    assert plain.returncode == public.returncode == revendor.returncode == 1
    for result in (plain, revendor):
        assert "copied_keys.network" in result.stderr, result.stdout + result.stderr
    assert _public(public, pinned)[-1].startswith(
        "ERROR — the check did not finish (SystemExit); "
    )
    assert {path.name: path.read_bytes() for path in vendored.iterdir()} == before


def test_check_is_green_from_a_pin_without_the_view_to_a_ref_with_it(em_view, sdk_tree):
    """SOURCE pinned before EM#803, origin/main after it: the pin is read from
    the module (and on a clone it says so), origin/main from the view, and the
    same networks yield the same bytes."""
    repo, before, after = em_view
    _fetched(repo, after)

    plain = _check(sdk_tree, repo)
    public = _check(sdk_tree, repo, "--public-log")

    assert plain.returncode == public.returncode == 0, plain.stdout + plain.stderr
    lines = plain.stdout.splitlines()
    assert lines[:2] == [
        f"OK — vendor/em/ is exactly what SOURCE's commit ({before[:12]}) yields",
        vendor.fallback_note(f"SOURCE's commit ({before[:12]})"),
    ]
    assert lines[2].startswith(f"OK — origin/main = {after[:12]}, committed ")
    assert len(lines) == 3  # origin/main has the view: no NOTE for it
    assert not any(name in lines[1] for name in vendor.UPSTREAM)
    assert _public(public, before) == [
        f"OK — vendor/em/ is exactly what SOURCE's commit ({before[:12]}) yields",
        "OK — origin/main: same vendored bytes, nothing to re-vendor",
    ]


PUBLIC_FIX_UPSTREAM = (
    "Fix: python scripts/vendor_em.py --em-repo <EM clone> --commit <the sha "
    f"--check names on a clone>, then {vendor.SYNC_COMMANDS} (the parity tests "
    "name what the SDK must follow)"
)


def test_check_flags_what_the_resolved_registry_changes(em_view, sdk_tree, tmp_path):
    """A token EM adds to a network (as arc's EURC) is a re-vendor, said
    without the data, plain and in a public log."""
    repo, before, _ = em_view
    view = json.loads(_view_bytes(FAKE_VIEW))
    view["networks"]["base-sepolia"]["tokens"]["EURC"] = {
        "address": "0xPRIVATETOKEN",
        "name": "EURC",
        "decimals": 6,
    }
    (repo / VIEW).write_bytes(_view_bytes(view))
    _fetched(repo, _commit(repo, tmp_path, "a token on base-sepolia"))

    plain = _check(sdk_tree, repo)
    public = _check(sdk_tree, repo, "--public-log")

    assert plain.returncode == public.returncode == 1, plain.stdout + plain.stderr
    assert "a re-vendor would change ['networks.json']" in plain.stdout
    assert _public(public, before)[1:] == [
        "UPSTREAM DRIFT — origin/main: a re-vendor would change ['networks.json']",
        PUBLIC_FIX_UPSTREAM,
    ]
    assert "PRIVATETOKEN" not in plain.stdout + plain.stderr + public.stdout


@pytest.mark.parametrize(
    "change",
    [
        {"near": {"chain_id": None, "network_type": "near", "tokens": {}}},
        {"base": {**FAKE_VIEW["networks"]["base"], "operator": None}},
    ],
    ids=["a new network", "an operator no longer resolved"],
)
def test_check_flags_each_change_the_sdk_follows(em_view, sdk_tree, tmp_path, change):
    """A network EM adds (as near), an operator it no longer resolves (the
    escrow lifecycle the SDK says a network supports)."""
    repo, _, _ = em_view
    view = json.loads(_view_bytes(FAKE_VIEW))
    view["networks"].update(change)
    (repo / VIEW).write_bytes(_view_bytes(view))
    _fetched(repo, _commit(repo, tmp_path, "the resolved registry changes"))

    result = _check(sdk_tree, repo)

    assert result.returncode == 1, result.stdout + result.stderr
    assert "a re-vendor would change ['networks.json']" in result.stdout


def test_where_the_view_is_the_module_is_not_read(em_view, sdk_tree, tmp_path):
    """EM's CI keeps the view current with its module (EM#803); the SDK reads
    the view alone, so a module edited without regenerating it is not drift
    here, and its code is never parsed."""
    repo, _, _ = em_view
    registry = repo / REGISTRY
    registry.write_bytes(
        registry.read_bytes().replace(b'"0xA"', b'"0xA2"') + b"PRIVATE_CANARY = (\n"
    )
    _fetched(repo, _commit(repo, tmp_path, "the module moves, the view does not"))

    result = _check(sdk_tree, repo)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "same vendored bytes" in result.stdout


def test_vendoring_a_commit_without_the_view_says_so(em_view, sdk_tree):
    """A commit older than EM#803 is vendored as before, from the module, and
    the run says so; one with the view, from the view, without a NOTE."""
    repo, before, after = em_view
    script = [sys.executable, str(sdk_tree / "scripts" / "vendor_em.py")]
    vendored = sdk_tree / "vendor" / "em"

    def vendor_at(commit: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [*script, "--em-repo", str(repo), "--commit", commit],
            capture_output=True,
            text=True,
            env=_no_git_env(),
        )

    old = vendor_at(before)
    assert old.returncode == 0, old.stdout + old.stderr
    assert old.stdout.splitlines()[0] == vendor.fallback_note(before[:12])
    assert vendor.parse_source((vendored / "SOURCE").read_text(encoding="utf-8"))[
        "networks.json from"
    ].startswith(f"{vendor.NETWORK_MODULE} sha256=")

    new = vendor_at(after)
    assert new.returncode == 0, new.stdout + new.stderr
    assert "NOTE" not in new.stdout
    assert vendor.parse_source((vendored / "SOURCE").read_text(encoding="utf-8"))[
        "networks.json from"
    ].startswith(f"{vendor.NETWORK_VIEW} sha256=")
    assert json.loads((vendored / "networks.json").read_bytes()) == EXPECTED_NETWORKS


def test_where_networks_come_from_is_asked_of_the_tree_not_of_a_blob(em_view, tmp_path):
    """The weekly run's clone has no blobs, and git show fetches the ones it
    reads: whether a commit has the view must not fetch anything. Here the
    remote is gone, so a fetch fails, and the answer still comes."""
    repo, before, after = em_view
    _git(repo, "config", "uploadpack.allowFilter", "true")
    clone = tmp_path / "blobless"
    _git(
        tmp_path,
        "clone",
        "-q",
        "--no-checkout",
        "--filter=blob:none",
        repo.as_uri(),
        str(clone),
    )
    _git(clone, "remote", "set-url", "origin", (tmp_path / "gone").as_uri())

    assert vendor.upstream_path(clone, after, "networks.json") == vendor.NETWORK_VIEW
    assert vendor.upstream_path(clone, before, "networks.json") == (
        vendor.NETWORK_MODULE
    )
    with pytest.raises(vendor.GitFailed):  # the blob itself is not here
        vendor.read_upstream(clone, after, "networks.json")


# ---------------------------------------------------------------------------
# The scheduled run (scripts/upstream-check.plist.template), not installed
# ---------------------------------------------------------------------------

JOB_TEMPLATE = SDK_ROOT / "scripts" / "upstream-check.plist.template"
JOB_PLACEHOLDERS = {"EM_CLONE", "PYTHON", "SDK_CHECKOUT", "HOME", "EVERY", "LOG"}


def _job(**values: str) -> dict:
    import plistlib

    text = JOB_TEMPLATE.read_text(encoding="utf-8")
    for name, value in values.items():
        text = text.replace("{{" + name + "}}", value)
    return plistlib.loads(text.encode("utf-8"))


def test_the_job_template_has_only_its_placeholders():
    """Nothing of one machine (a home path, a clone path) and nothing
    secret: what varies is a placeholder, and the set is fixed."""
    text = JOB_TEMPLATE.read_text(encoding="utf-8")
    assert set(re.findall(r"\{\{([A-Z_]+)\}\}", text)) == JOB_PLACEHOLDERS
    assert "/Users/" not in text and "C:\\" not in text
    plist = re.sub(r"<!--.*?-->", "", text, flags=re.S)  # the prose may say "secret"
    assert not re.search(r"token|secret|password|ghp_|github_pat_", plist, re.I)
    # No variable through which a credential could ride along.
    env = _job(EVERY="60")["EnvironmentVariables"]
    assert set(env) == {"HOME", "PATH"}


def test_the_job_fetches_then_checks_upstream_and_stops_if_the_fetch_fails():
    job = _job(
        EM_CLONE="/em",
        PYTHON="/py",
        SDK_CHECKOUT="/sdk",
        HOME="/home",
        EVERY="86400",
        LOG="/log",
    )
    shell, flag, command = job["ProgramArguments"]
    assert (shell, flag) == ("/bin/sh", "-c")
    clean, pull, fetch, check = command.split(" && ")
    # This checkout first: on main, without local edits (a stale checkout
    # reports drift main already fixed; an edited one checks the edits).
    assert clean == 'git -C "/sdk" diff --quiet HEAD --'
    assert pull == 'git -C "/sdk" pull --ff-only --quiet origin main'
    # The refspec is explicit: a clone configured without main still updates
    # origin/main, the ref the check compares.
    assert fetch == (
        'git -C "/em" fetch --quiet origin +refs/heads/main:refs/remotes/origin/main'
    )
    assert check == (
        'exec "/py" scripts/vendor_em.py --em-repo "/em" --check --upstream origin/main'
    )
    assert job["WorkingDirectory"] == "/sdk"
    assert job["StartInterval"] == 86400
    assert job["StandardOutPath"] == job["StandardErrorPath"] == "/log"


def test_the_job_runs_the_script_it_names(tmp_path):
    """The template calls flags the script accepts (argparse exits 2 on an
    unknown one): run the check part with a clone that does not exist."""
    job = _job(
        EM_CLONE=str(tmp_path / "no-clone"),
        PYTHON=sys.executable,
        SDK_CHECKOUT=str(SDK_ROOT),
        HOME=str(tmp_path),
        EVERY="60",
        LOG=str(tmp_path / "log"),
    )
    argv = shlex.split(job["ProgramArguments"][2].split(" && ")[-1])[1:]
    result = subprocess.run(
        argv, cwd=job["WorkingDirectory"], capture_output=True, text=True
    )
    assert result.returncode == 1, result.stderr
    assert "git rev-parse" in result.stderr


# ---------------------------------------------------------------------------
# --check --public-log: the weekly run's log is as public as this repository
# ---------------------------------------------------------------------------

_NAMES = (
    r"\[(?:'(?:networks\.json|enums\.json|retry\.json|feedback-delegate\.json"
    r"|SOURCE)'(?:, )?)+\]"
)
#: Every line --public-log may print. Literal on purpose: what a public log
#: says about a private repository widens only by changing this too.
PUBLIC_LINES = (
    r"OK — vendor/em/ is exactly what SOURCE's commit \([0-9a-f]{12}\) yields",
    rf"DRIFT — vendor/em/ is not what SOURCE's commit yields: {_NAMES}",
    r"Fix: python scripts/vendor_em\.py --em-repo <EM clone> --commit [0-9a-f]{40}"
    r" \(same pin\), or --commit <newer sha> to move it",
    r"STALE — origin/main does not contain SOURCE's commit \([0-9a-f]{12}\):"
    r" fetch the EM clone and run again",
    rf"UPSTREAM DRIFT — origin/main: a re-vendor would change {_NAMES}",
    r"Fix: python scripts/vendor_em\.py --em-repo <EM clone> --commit <the sha"
    r" --check names on a clone>, then python scripts/sync_networks\.py && python"
    r" scripts/sync_enums\.py && python scripts/sync_feedback_delegates\.py && ruff"
    r" format \. \(the parity tests name what the SDK must follow\)",
    r"OK — origin/main: same vendored bytes, nothing to re-vendor",
    rf"UNREADABLE — origin/main: {_NAMES} cannot be derived without running"
    r" Execution Market's code; --check on a clone names where",
    r"Fix: Execution Market publishes the table resolved in"
    r" mcp_server/integrations/x402/network_registry\.sdk\.json at that ref, as it"
    r" does since #803, or writes what the SDK copies as literals: vendor_em\.py"
    r" reads EM's code, it never runs it",
    r"Fix: a re-vendor waits on the UNREADABLE line below: it derives every file"
    r" of vendor/em/, and refuses them all while one cannot be",
    r"ERROR — the check did not finish \([A-Za-z]+\); its message is left out of"
    r" a public log, it may quote Execution Market\. Run it on a clone: python"
    r" scripts/vendor_em\.py --em-repo <EM clone> --check",
    r"NETWORK — the check did not finish: Execution Market could not be reached"
    rf" \((?:{'|'.join(map(re.escape, vendor.TRANSPORT_CAUSES))})\); run it again",
)


def _public(result: subprocess.CompletedProcess, pinned: str) -> list[str]:
    """The lines of a --public-log run: nothing on stderr, each line one of
    PUBLIC_LINES, and the only commit named is SOURCE's (public already)."""
    assert result.stderr == ""
    lines = result.stdout.splitlines()
    for line in lines:
        assert any(re.fullmatch(p, line) for p in PUBLIC_LINES), line
    # A whole word: "feedback" (feedback-delegate.json, sync_feedback_delegates.py)
    # holds the hex run "feedbac". Every commit PUBLIC_LINES lets through sits
    # between spaces or parentheses.
    for sha in re.findall(r"\b[0-9a-f]{7,}\b", result.stdout):
        assert pinned.startswith(sha), f"{sha} is not SOURCE's commit"
    return lines


def test_public_lines_name_a_commit_only_as_a_whole_word():
    """The guard above reads a commit as a whole word, so a commit glued to
    a word would slip it: PUBLIC_LINES must not let one through."""
    for line in (
        "OK — vendor/em/ is exactly what SOURCE's commit (x0123456789ab) yields",
        "OK — vendor/em/ is exactly what SOURCE's commit (0123456789abx) yields",
    ):
        assert not any(re.fullmatch(p, line) for p in PUBLIC_LINES), line


def test_public_log_names_the_drift_not_the_commit_nor_its_data(
    em_clone, sdk_tree, tmp_path
):
    repo, pinned = em_clone
    registry = repo / REGISTRY
    registry.write_bytes(registry.read_bytes().replace(b'"0xA"', b'"0xPRIVATEADDRESS"'))
    head = _commit(repo, tmp_path, "the USDC address changes upstream")
    _fetched(repo, head)

    plain = _check(sdk_tree, repo)
    result = _check(sdk_tree, repo, "--public-log")

    assert plain.returncode == result.returncode == 1
    assert f"{head[:12]}, committed " in plain.stdout  # on a clone, it says
    lines = _public(result, pinned)
    assert lines[:2] == [
        f"OK — vendor/em/ is exactly what SOURCE's commit ({pinned[:12]}) yields",
        "UPSTREAM DRIFT — origin/main: a re-vendor would change ['networks.json']",
    ]
    assert lines[2].startswith("Fix: ") and len(lines) == 3
    assert "PRIVATEADDRESS" not in result.stdout


def test_public_log_is_green_when_upstream_yields_the_same_bytes(
    em_clone, sdk_tree, tmp_path
):
    repo, pinned = em_clone
    registry = repo / REGISTRY
    registry.write_bytes(
        registry.read_bytes().replace(b"rpc.example.invalid", b"rpc2.example.invalid")
    )
    _fetched(repo, _commit(repo, tmp_path, "an RPC URL changes"))

    result = _check(sdk_tree, repo, "--public-log")

    assert result.returncode == 0, result.stdout
    assert _public(result, pinned) == [
        f"OK — vendor/em/ is exactly what SOURCE's commit ({pinned[:12]}) yields",
        "OK — origin/main: same vendored bytes, nothing to re-vendor",
    ]


def test_public_log_names_a_pin_drift_without_the_clone(em_clone, sdk_tree):
    repo, pinned = em_clone
    _fetched(repo, pinned)
    (sdk_tree / "vendor" / "em" / "enums.json").unlink()

    result = _check(sdk_tree, repo, "--public-log")

    assert result.returncode == 1
    lines = _public(result, pinned)
    assert lines[0] == (
        "DRIFT — vendor/em/ is not what SOURCE's commit yields: ['enums.json']"
    )
    assert f"--commit {pinned} (same pin)" in lines[1]
    assert lines[2] == (
        "UPSTREAM DRIFT — origin/main: a re-vendor would change ['enums.json']"
    )
    assert str(repo) not in result.stdout


def test_public_log_on_a_stale_clone_names_only_the_pin(em_clone, sdk_tree, tmp_path):
    repo, older = em_clone
    registry = repo / REGISTRY
    registry.write_bytes(registry.read_bytes().replace(b'"0xA"', b'"0xA2"'))
    newer = _commit(repo, tmp_path, "EM moves on")
    for name, data in vendor.build(repo, newer).items():  # SOURCE pins `newer`
        (sdk_tree / "vendor" / "em" / name).write_bytes(data)
    _fetched(repo, older)

    result = _check(sdk_tree, repo, "--public-log")

    assert result.returncode == 1
    assert _public(result, newer)[1] == (
        f"STALE — origin/main does not contain SOURCE's commit ({newer[:12]}):"
        " fetch the EM clone and run again"
    )


def test_public_log_does_not_quote_the_em_line_it_failed_on(
    em_clone, sdk_tree, tmp_path
):
    """A SyntaxError's traceback prints the line it failed on: on a clone
    that is fine, in a public log it is EM's code."""
    repo, pinned = em_clone
    models = repo / "mcp_server" / "models.py"
    models.write_bytes(models.read_bytes() + b"PRIVATE_CANARY = (\n")
    _fetched(repo, _commit(repo, tmp_path, "a module that does not parse"))

    plain = _check(sdk_tree, repo)
    result = _check(sdk_tree, repo, "--public-log")

    assert "PRIVATE_CANARY" in plain.stderr  # the hazard
    assert result.returncode == 1
    assert _public(result, pinned)[1].startswith(
        "ERROR — the check did not finish (SyntaxError); "
    )
    assert "PRIVATE_CANARY" not in result.stdout


def test_public_log_does_not_relay_git_errors(em_clone, sdk_tree):
    """A clone without origin/main: git's stderr is not this script's to
    vouch for, so --public-log names the failure and leaves the message."""
    repo, pinned = em_clone

    plain = _check(sdk_tree, repo)
    result = _check(sdk_tree, repo, "--public-log")

    assert "git rev-parse" in plain.stderr
    assert result.returncode == 1
    assert _public(result, pinned)[1].startswith(
        "ERROR — the check did not finish (GitFailed); "
    )


def test_public_log_drops_whatever_else_the_check_writes(
    em_clone, sdk_tree, capsys, monkeypatch
):
    """Only run_check's lines reach the output: a print or a warning written
    along the way (today none; tomorrow a library's) is dropped."""
    repo, pinned = em_clone
    _fetched(repo, pinned)
    build = vendor.build

    def noisy(em_repo, commit):
        print("PRIVATE_CANARY on stdout")
        print("PRIVATE_CANARY on stderr", file=sys.stderr)
        return build(em_repo, commit)

    monkeypatch.setattr(vendor, "build", noisy)

    status = vendor.public_check(repo, "origin/main", sdk_tree / "vendor" / "em")

    out, err = capsys.readouterr()
    assert status == 0
    assert err == ""
    assert out.splitlines() == [
        f"OK — vendor/em/ is exactly what SOURCE's commit ({pinned[:12]}) yields",
        "OK — origin/main: same vendored bytes, nothing to re-vendor",
    ]


@pytest.mark.parametrize(
    "said, status",
    [
        ("DRIFT — fake", 1),
        ("UPSTREAM DRIFT — fake", 1),
        ("UNREADABLE — fake", 1),
        ("STALE — fake", 1),
        ("OK — fake", vendor.EXIT_NETWORK),
    ],
)
def test_public_log_keeps_any_finding_said_before_the_network_red(
    tmp_path, capsys, monkeypatch, said, status
):
    """NETWORK is not drift only while nothing was found: whichever finding
    the check said before EM stopped answering keeps the run red."""

    def said_then_unreachable(em_repo, ref, say, public, vendor_dir):
        say(said)
        raise vendor.GitFailed(
            "git show failed", "ssh: connect to host github.com: Connection timed out"
        )

    monkeypatch.setattr(vendor, "run_check", said_then_unreachable)

    assert vendor.public_check(tmp_path, "origin/main", tmp_path) == status
    assert capsys.readouterr().out.splitlines()[0] == said


def test_public_log_is_only_meaningful_with_check(tmp_path):
    result = subprocess.run(
        [sys.executable, str(VENDOR_SCRIPT), "--em-repo", str(tmp_path)]
        + ["--public-log"],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 2
    assert "--public-log" in result.stderr


posix = pytest.mark.skipif(
    sys.platform == "win32", reason="a sh script stands in for ssh or git"
)
GITHUB_EM = "git@github.com:UltravioletaDAO/execution-market.git"


def _fake_ssh(tmp_path: Path, *said: str) -> str:
    """A GIT_SSH_COMMAND that never connects: it says ``said`` and a canary
    on stderr and fails as ssh does (255). The network stays closed."""
    script = tmp_path / "fake-ssh"
    lines = "".join(
        f"echo {shlex.quote(line)} >&2\n" for line in (*said, "PRIVATE_CANARY")
    )
    script.write_text(f"#!/bin/sh\n{lines}exit 255\n", encoding="utf-8")
    script.chmod(0o755)
    return str(script)


@pytest.fixture
def partial_clone(em_clone, tmp_path):
    """What the weekly run reads: the fake EM's main without blobs (git show
    fetches them), with GitHub's EM as its remote, so that fetch goes through
    GIT_SSH_COMMAND: a test's fake ssh, never the network."""
    repo, sha = em_clone
    _git(repo, "branch", "-M", "main")
    _git(repo, "config", "uploadpack.allowFilter", "true")
    clone = tmp_path / "partial"
    _git(
        tmp_path,
        "clone",
        "-q",
        "--no-checkout",
        "--filter=blob:none",
        repo.as_uri(),
        str(clone),
    )
    _git(clone, "remote", "set-url", "origin", GITHUB_EM)
    return clone, sha


@posix
def test_public_log_names_a_network_failure_not_drift(
    partial_clone, sdk_tree, tmp_path
):
    """EM cannot be reached when git show fetches what it reads: the check
    did not run. That is NETWORK and 75, not ERROR and 1, so the weekly run
    warns instead of reading as drift. Plain --check is unchanged."""
    clone, pinned = partial_clone
    ssh = {
        "GIT_SSH_COMMAND": _fake_ssh(
            tmp_path, "ssh: connect to host github.com port 22: Connection timed out"
        )
    }

    plain = _check(sdk_tree, clone, env=ssh)
    result = _check(sdk_tree, clone, "--public-log", env=ssh)

    assert plain.returncode == 1 and "Connection timed out" in plain.stderr
    assert result.returncode == vendor.EXIT_NETWORK == 75
    assert _public(result, pinned) == [
        "NETWORK — the check did not finish: Execution Market could not be reached"
        " (Connection timed out); run it again"
    ]


@posix
def test_public_log_keeps_a_drift_found_before_the_network_red(
    em_clone, sdk_tree, tmp_path
):
    """The blobs come in two rounds: SOURCE's commit, then origin/main. A
    DRIFT the first round found stays red (1) when the second cannot reach
    EM: NETWORK is not drift only while no drift was seen."""
    repo, pinned = em_clone
    enums = sdk_tree / "vendor" / "em" / "enums.json"
    enums.write_bytes(enums.read_bytes() + b" ")  # vendor/em/ edited by hand
    registry = repo / REGISTRY
    registry.write_bytes(registry.read_bytes().replace(b'"0xA"', b'"0xA2"'))
    _commit(repo, tmp_path, "EM's main moves: origin/main needs a new blob")
    _git(repo, "branch", "-M", "main")
    _git(repo, "config", "uploadpack.allowFilter", "true")
    clone = tmp_path / "partial"
    _git(
        tmp_path,
        "clone",
        "-q",
        "--no-checkout",
        "--filter=blob:none",
        repo.as_uri(),
        str(clone),
    )
    for name in vendor.UPSTREAM:  # the first round reaches EM
        _git(clone, "show", f"{pinned}:{vendor.upstream_path(clone, pinned, name)}")
    _git(clone, "remote", "set-url", "origin", GITHUB_EM)
    ssh = {"GIT_SSH_COMMAND": _fake_ssh(tmp_path, "send disconnect: Broken pipe")}

    result = _check(sdk_tree, clone, "--public-log", env=ssh)

    assert result.returncode == 1
    lines = _public(result, pinned)
    assert lines[0] == (
        "DRIFT — vendor/em/ is not what SOURCE's commit yields: ['enums.json']"
    )
    assert lines[2] == (
        "NETWORK — the check did not finish: Execution Market could not be reached"
        " (Broken pipe); run it again"
    )


@posix
@pytest.mark.parametrize(
    "said",
    [
        # A refused key wins over the connection closing after it.
        (
            "git@github.com: Permission denied (publickey).",
            "Connection closed by 192.0.2.1 port 22",
        ),
        # GitHub answered (a SOURCE commit EM no longer has, measured against
        # GitHub): that is STALE's business, never NETWORK, even if git then
        # says the remote hung up. Any answer, not only upload-pack's.
        (
            f"fatal: remote error: upload-pack: not our ref {'0' * 40}",
            "fatal: the remote end hung up unexpectedly",
        ),
        (
            "fatal: remote error: access denied or repository not exported",
            "fatal: the remote end hung up unexpectedly",
        ),
    ],
)
def test_public_log_keeps_an_answer_from_github_an_error(
    partial_clone, sdk_tree, tmp_path, said
):
    """Only a GitHub that could not be reached is NETWORK: a refused key, or
    any answer from the server, is someone's to fix, and stays red."""
    clone, pinned = partial_clone
    ssh = {"GIT_SSH_COMMAND": _fake_ssh(tmp_path, *said)}

    result = _check(sdk_tree, clone, "--public-log", env=ssh)

    assert result.returncode == 1
    assert _public(result, pinned)[0].startswith(
        "ERROR — the check did not finish (GitFailed); "
    )


# ---------------------------------------------------------------------------
# The weekly run (.github/workflows/em-drift.yml): EM is private, its log is not
# ---------------------------------------------------------------------------

WORKFLOW = SDK_ROOT / ".github" / "workflows" / "em-drift.yml"
CLONE_STEP = "Clone Execution Market's main (read-only deploy key)"
CHECK_STEP = "Check vendor/em/ against it"
#: https://api.github.com/meta, .ssh_keys
GITHUB_HOST_KEY = (
    "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl"
)


def _workflow_text() -> str:
    if not WORKFLOW.exists() and not (SDK_ROOT / ".git").exists():
        pytest.skip("an sdist: .github/ is the repository's, not the package's")
    return WORKFLOW.read_text(encoding="utf-8")


def _yaml(text: str) -> dict:
    import yaml  # [dev]: only the workflow tests need it, the rest runs without

    return yaml.safe_load(text)


def _workflow() -> dict:
    return _yaml(_workflow_text())


def _drift_job() -> dict:
    (job,) = _workflow()["jobs"].values()
    return job


def _steps() -> dict:
    return {step.get("name", step.get("uses")): step for step in _drift_job()["steps"]}


def test_the_weekly_run_has_no_trigger_a_fork_can_fire():
    """No pull_request (nor push, workflow_run...): only this repository's
    schedule and its maintainers start a job that holds the key."""
    workflow = _workflow()
    on = workflow.get("on", workflow.get(True))  # YAML 1.1 reads `on` as true
    assert set(on) == {"schedule", "workflow_dispatch"}
    assert on["workflow_dispatch"] is None  # no inputs: nothing reaches a script
    (entry,) = on["schedule"]
    minute, hour, day, month, weekday = entry["cron"].split()
    assert (day, month) == ("*", "*") and weekday.isdigit(), entry  # weekly


def test_the_weekly_run_only_reads_this_repository():
    workflow = _workflow()
    assert workflow["permissions"] == {"contents": "read"}
    job = _drift_job()
    assert "permissions" not in job
    # This repository by id (gh api repos/UltravioletaDAO/uvd-em-sdk-python
    # --jq .id): a fork has no key, and a rename must not skip every run.
    assert job["if"] == "github.repository_id == '1393883838'"
    # The key is a secret of this environment, whose deployment branches are
    # main alone (docs/em-drift-check.md): no PR, branch or other workflow.
    assert job["environment"] == "em-drift"
    assert job["runs-on"] == "ubuntu-latest"  # $RUNNER_TEMP emptied after the job


def test_the_key_reaches_the_clone_step_alone():
    assert re.findall(r"secrets\.\w+", _workflow_text()) == ["secrets.EM_DEPLOY_KEY"]
    steps = _steps()
    assert steps[CLONE_STEP]["env"]["EM_DEPLOY_KEY"] == "${{ secrets.EM_DEPLOY_KEY }}"
    for name, step in steps.items():
        # An expression in `run` is spliced into the script before it runs.
        assert "${{" not in step.get("run", ""), name


def test_nothing_of_execution_market_leaves_the_runner():
    """ci.yml's two pinned actions and nothing else: no actions/checkout of
    EM (it prints the commit it checks out and, with the fetch-depth: 0 the
    check needs, every branch and tag), no cache (a fork's PR restores the
    default branch's), no artifact."""
    actions = [step for step in _drift_job()["steps"] if "uses" in step]
    ci = _yaml((WORKFLOW.parent / "ci.yml").read_text(encoding="utf-8"))
    ci_job = ci["jobs"]["ci"]
    assert [step["uses"] for step in actions] == [
        step["uses"] for step in ci_job["steps"] if "uses" in step
    ]
    assert [step["with"] for step in actions] == [
        {"persist-credentials": False},
        {"python-version": "3.11"},
    ]
    assert list(_steps())[2:] == [CLONE_STEP, CHECK_STEP]


def test_a_network_failure_skips_the_check_and_is_not_drift():
    """The clone step names a failure from vendor_em.py's two lists, access
    (red) then transport (a warning); a transport cause skips the check step,
    which would only fail for want of a clone, and the check step turns
    vendor_em.py's NETWORK exit into a warning."""
    steps = _steps()
    loops = [
        shlex.split(line.strip()[len("for known in ") : -len("; do")])
        for line in steps[CLONE_STEP]["run"].splitlines()
        if line.strip().startswith("for known in ")
    ]
    assert loops == [list(vendor.ACCESS_CAUSES), list(vendor.TRANSPORT_CAUSES)]
    assert f'if ! grep -qF "{vendor.SERVER_ANSWERED}" ' in steps[CLONE_STEP]["run"]
    assert steps[CLONE_STEP]["env"]["EM_REMOTE"] == GITHUB_EM  # a typo: NETWORK
    for name in (CLONE_STEP, CHECK_STEP):  # the causes are English words
        assert steps[name]["env"]["LC_ALL"] == "C", name
    assert steps[CLONE_STEP]["id"] == "clone"
    assert steps[CHECK_STEP]["if"] == "steps.clone.outputs.network != 'true'"
    assert (
        f'if [ "$status" -eq {vendor.EXIT_NETWORK} ]; then'
        in (steps[CHECK_STEP]["run"])
    )


bash_steps = pytest.mark.skipif(
    sys.platform == "win32", reason="the steps are bash, for ubuntu-latest"
)


def _run_step(name: str, cwd: Path, temp: Path, **env: str):
    """A step's script as the runner runs it (``bash -e``), with ``python``
    this interpreter and the step's env; what the runner fills in
    (``${{ ... }}``) comes from ``env``. The step summary and the step's
    outputs go to ``summary.md`` and ``output`` next to ``temp``."""
    step = _steps()[name]
    script = temp.parent / f"step-{len(name)}.sh"
    script.write_text(
        f'python() {{ {shlex.quote(sys.executable)} "$@"; }}\n' + step["run"],
        encoding="utf-8",
    )
    step_env = {
        key: str(value)
        for key, value in step.get("env", {}).items()
        if "${{" not in str(value)
    }
    return subprocess.run(
        ["bash", "-e", str(script)],
        cwd=cwd,
        env={
            **_no_git_env(),
            **step_env,
            "RUNNER_TEMP": str(temp),
            "GITHUB_STEP_SUMMARY": str(temp.parent / "summary.md"),
            "GITHUB_OUTPUT": str(temp.parent / "output"),
            **env,
        },
        capture_output=True,
        text=True,
    )


@pytest.fixture
def em_remote(em_clone, tmp_path):
    """The fake EM as GitHub serves it: ``main``, plus a branch and a tag the
    run must not fetch, the branch being the remote's HEAD (so a clone that
    does not ask for main gets it), and ``--filter`` honoured (a local
    repository ignores it unless told). Returns (path, sha, URL, $RUNNER_TEMP)."""
    repo, sha = em_clone
    _git(repo, "branch", "-M", "main")
    _git(repo, "branch", "SECRETBRANCH")
    _git(repo, "symbolic-ref", "HEAD", "refs/heads/SECRETBRANCH")
    _git(repo, "tag", "SECRETTAG")
    _git(repo, "config", "uploadpack.allowFilter", "true")
    temp = tmp_path / "runner-temp"
    temp.mkdir()
    return repo, sha, repo.as_uri(), temp


@bash_steps
def test_the_weekly_run_does_not_run_without_its_key(em_remote):
    repo, _, remote, temp = em_remote

    result = _run_step(CLONE_STEP, SDK_ROOT, temp, EM_DEPLOY_KEY="", EM_REMOTE=remote)

    assert result.returncode == 1
    assert result.stdout == (
        "::error::Secret EM_DEPLOY_KEY of environment em-drift is not set, so the"
        " check did not run (docs/em-drift-check.md)\n"
    )
    assert list(temp.iterdir()) == []  # no key file, no clone


@bash_steps
def test_the_weekly_run_clones_main_alone_quietly_and_checks_it(
    em_remote, sdk_tree, tmp_path
):
    repo, pinned, remote, temp = em_remote
    summary = tmp_path / "summary.md"

    clone = _run_step(
        CLONE_STEP, sdk_tree, temp, EM_DEPLOY_KEY="not a key", EM_REMOTE=remote
    )

    assert clone.returncode == 0, clone.stderr
    assert clone.stdout == clone.stderr == ""
    assert (temp / "clone.err").read_text(encoding="utf-8") == ""  # --quiet
    assert not (tmp_path / "output").exists()  # the check step runs
    em = temp / "em"
    assert _git(em, "for-each-ref", "--format=%(refname)").splitlines() == [
        "refs/heads/main",
        "refs/remotes/origin/main",
    ]
    objects = _git(em, "rev-list", "--objects", "--missing=print", "--all")
    assert any(line.startswith("?") for line in objects.splitlines())  # no blobs
    assert (temp / "em_key").read_text(encoding="utf-8") == "not a key\n"
    assert stat.S_IMODE((temp / "em_key").stat().st_mode) == 0o600
    assert (temp / "known_hosts").read_text(encoding="utf-8") == (
        f"github.com {GITHUB_HOST_KEY}\n"
    )
    assert _git(em, "config", "core.sshCommand") == (
        f"ssh -i '{temp}/em_key' -o IdentitiesOnly=yes -o BatchMode=yes"
        f" -o StrictHostKeyChecking=yes -o UserKnownHostsFile='{temp}/known_hosts'"
        # A connection that stalls is NETWORK ("not responding"), not a job
        # killed at its timeout.
        " -o ConnectTimeout=30 -o ServerAliveInterval=15 -o ServerAliveCountMax=4"
    )

    check = _run_step(CHECK_STEP, sdk_tree, temp, GITHUB_STEP_SUMMARY=str(summary))

    assert check.returncode == 0, check.stdout + check.stderr
    assert _public(check, pinned) == [
        f"OK — vendor/em/ is exactly what SOURCE's commit ({pinned[:12]}) yields",
        "OK — origin/main: same vendored bytes, nothing to re-vendor",
    ]
    assert summary.read_text(encoding="utf-8") == f"```\n{check.stdout}```\n"


@bash_steps
def test_the_weekly_run_is_red_on_drift_and_publishes_none_of_it(
    em_remote, sdk_tree, tmp_path
):
    repo, pinned, remote, temp = em_remote
    _git(repo, "checkout", "-q", "main")
    registry = repo / REGISTRY
    registry.write_bytes(registry.read_bytes().replace(b'"0xA"', b'"0xPRIVATEADDRESS"'))
    head = _commit(repo, tmp_path, "the USDC address changes upstream")
    summary = tmp_path / "summary.md"

    clone = _run_step(
        CLONE_STEP, sdk_tree, temp, EM_DEPLOY_KEY="not a key", EM_REMOTE=remote
    )
    check = _run_step(CHECK_STEP, sdk_tree, temp, GITHUB_STEP_SUMMARY=str(summary))

    assert clone.returncode == 0, clone.stderr
    assert check.returncode == 1, check.stdout + check.stderr
    assert _public(check, pinned)[1] == (
        "UPSTREAM DRIFT — origin/main: a re-vendor would change ['networks.json']"
    )
    published = clone.stdout + clone.stderr + check.stdout + summary.read_text()
    assert "PRIVATEADDRESS" not in published and head[:7] not in published


#: What git and OpenSSH print, and the cause each one is named by. Literal
#: on purpose: a cause added to, or dropped from, vendor_em.py's lists (and
#: the workflow's) changes this table too.
_ACCESS = [
    ("git@github.com: Permission denied (publickey).", "Permission denied (publickey)"),
    ("ERROR: Repository not found.", "Repository not found"),
    ("Host key verification failed.", "Host key verification failed"),
]
_TRANSPORT = [
    (
        "ssh: Could not resolve hostname github.com: Temporary failure in name"
        " resolution",
        "Could not resolve hostname",
    ),
    (
        "ssh: connect to host github.com port 22: Connection timed out",
        "Connection timed out",
    ),
    (
        "ssh: connect to host github.com port 22: Operation timed out",
        "Operation timed out",
    ),
    (
        "ssh: connect to host github.com port 22: Connection refused",
        "Connection refused",
    ),
    ("kex_exchange_identification: read: Connection reset by peer", "Connection reset"),
    ("Connection closed by 140.82.112.3 port 22", "Connection closed"),
    ("Connection to github.com closed by remote host.", "closed by remote host"),
    (
        "ssh: connect to host github.com port 22: Network is unreachable",
        "Network is unreachable",
    ),
    ("ssh: connect to host github.com port 22: No route to host", "No route to host"),
    ("Timeout, server github.com not responding.", "not responding"),
    ("client_loop: send disconnect: Broken pipe", "Broken pipe"),
    ("fatal: early EOF", "early EOF"),
    (
        "fatal: the remote end hung up unexpectedly",
        "the remote end hung up unexpectedly",
    ),
]


def test_each_cause_is_named_by_a_real_message_and_only_one():
    assert [cause for _, cause in _ACCESS] == list(vendor.ACCESS_CAUSES)
    assert [cause for _, cause in _TRANSPORT] == list(vendor.TRANSPORT_CAUSES)
    causes = (*vendor.ACCESS_CAUSES, *vendor.TRANSPORT_CAUSES)
    for said, cause in _ACCESS + _TRANSPORT:
        assert [c for c in causes if c in said] == [cause], said


@bash_steps
@pytest.mark.parametrize(
    "said, red, named",
    [((said,), True, named) for said, named in _ACCESS]
    + [((said,), False, cause) for said, cause in _TRANSPORT]
    + [
        # An access cause wins: a refused key is red even if git then says
        # the remote hung up.
        (
            (_ACCESS[0][0], "fatal: the remote end hung up unexpectedly"),
            True,
            "Permission denied (publickey)",
        ),
        # A server that answered was reached: red, whatever git adds.
        (
            (
                f"fatal: remote error: upload-pack: not our ref {'0' * 40}",
                "fatal: the remote end hung up unexpectedly",
            ),
            True,
            "unknown cause",
        ),
        (("fatal: something else",), True, "unknown cause"),
    ],
)
def test_a_failed_clone_is_named_not_quoted(em_remote, tmp_path, said, red, named):
    """git's and ssh's words do not reach the log (a server message can carry
    a repository name): a known cause is named, the rest is "unknown". An
    access cause or an unknown one is red; a transport cause is a warning, a
    NETWORK line in the summary and network=true, which skips the check."""
    _, _, remote, temp = em_remote
    fake = tmp_path / "bin"
    fake.mkdir()
    lines = "".join(f"echo {shlex.quote(line)} >&2\n" for line in said)
    (fake / "git").write_text(
        f"#!/bin/sh\n{lines}echo 'remote: PRIVATE_CANARY' >&2\nexit 128\n",
        encoding="utf-8",
    )
    (fake / "git").chmod(0o755)

    result = _run_step(
        CLONE_STEP,
        SDK_ROOT,
        temp,
        EM_DEPLOY_KEY="not a key",
        EM_REMOTE=remote,
        PATH=f"{fake}{os.pathsep}{os.environ['PATH']}",
    )

    assert result.stderr == ""
    summary, output = tmp_path / "summary.md", tmp_path / "output"
    if red:
        assert result.returncode == 1
        assert result.stdout == (
            f"::error::The clone of Execution Market's main failed ({named}), so the"
            " check did not run (docs/em-drift-check.md)\n"
        )
        assert not summary.exists() and not output.exists()
    else:
        line = (
            "NETWORK — the check did not run: the clone of Execution Market's main"
            f" failed ({named}); not drift (docs/em-drift-check.md)"
        )
        assert result.returncode == 0
        assert result.stdout == f"::warning::{line}\n"
        assert summary.read_text(encoding="utf-8") == f"{line}\n"
        assert output.read_text(encoding="utf-8") == "network=true\n"


@bash_steps
def test_a_clone_that_cannot_reach_github_is_a_warning(em_remote, tmp_path):
    """The same with git itself, against the workflow's own remote, and an
    ssh that stands in for a network that is down (GIT_SSH_COMMAND wins over
    the step's core.sshCommand)."""
    _, _, _, temp = em_remote
    ssh = _fake_ssh(
        tmp_path, "ssh: connect to host github.com port 22: Connection timed out"
    )

    result = _run_step(
        CLONE_STEP, SDK_ROOT, temp, EM_DEPLOY_KEY="not a key", GIT_SSH_COMMAND=ssh
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout == (
        "::warning::NETWORK — the check did not run: the clone of Execution"
        " Market's main failed (Connection timed out); not drift"
        " (docs/em-drift-check.md)\n"
    )
    assert "PRIVATE_CANARY" not in result.stdout + result.stderr
    assert (tmp_path / "output").read_text(encoding="utf-8") == "network=true\n"


@bash_steps
def test_the_check_step_warns_when_em_cannot_be_reached_mid_check(
    em_remote, sdk_tree, tmp_path
):
    """The clone worked, then git show cannot fetch what it reads: NETWORK
    from vendor_em.py (75) becomes a warning and a green step, not drift."""
    _, pinned, remote, temp = em_remote
    clone = _run_step(
        CLONE_STEP, sdk_tree, temp, EM_DEPLOY_KEY="not a key", EM_REMOTE=remote
    )
    assert clone.returncode == 0, clone.stderr
    _git(temp / "em", "remote", "set-url", "origin", GITHUB_EM)

    check = _run_step(
        CHECK_STEP,
        sdk_tree,
        temp,
        GIT_SSH_COMMAND=_fake_ssh(tmp_path, "Connection reset by peer"),
    )

    network = (
        "NETWORK — the check did not finish: Execution Market could not be reached"
        " (Connection reset); run it again"
    )
    assert check.returncode == 0, check.stdout + check.stderr
    assert check.stdout == (
        f"{network}\n::warning::NETWORK — the check did not finish: Execution"
        " Market could not be reached; not drift (docs/em-drift-check.md)\n"
    )
    assert check.stderr == "" and "PRIVATE_CANARY" not in check.stdout
    assert (tmp_path / "summary.md").read_text(encoding="utf-8") == (
        f"```\n{network}\n```\n"
    )


@bash_steps
def test_a_real_failed_clone_is_not_quoted(em_remote, tmp_path):
    """The same with git itself: its message names the remote, kept out."""
    _, _, _, temp = em_remote
    missing = (tmp_path / "PRIVATE_CANARY").as_uri()

    result = _run_step(
        CLONE_STEP, SDK_ROOT, temp, EM_DEPLOY_KEY="not a key", EM_REMOTE=missing
    )

    assert result.returncode == 1
    assert "PRIVATE_CANARY" not in result.stdout + result.stderr
    assert "(unknown cause)" in result.stdout
