"""Tests for the static network/token registry."""

from uvd_em_sdk.networks import (
    NETWORKS,
    get_network,
    get_enabled_networks,
    get_supported_tokens,
    is_valid_pair,
    get_chain_id,
    get_escrow_networks,
    has_escrow_support,
    DEFAULT_NETWORK,
    DEFAULT_TOKEN,
)


class TestNetworkRegistry:
    def test_all_11_enabled_networks(self):
        # 10 EVM (arc since EM-2a) + Solana — a hand copy of the backend's
        # EM_ENABLED_NETWORKS code default. Not vendored (no file of
        # vendor/em/ carries it), so nothing here catches it if EM moves it.
        enabled = get_enabled_networks()
        names = {n.name for n in enabled}
        assert "base" in names
        assert "ethereum" in names
        assert "arc" in names
        assert "solana" in names
        assert len(enabled) == 11

    def test_base_has_usdc_and_eurc(self):
        net = get_network("base")
        assert net is not None
        assert "USDC" in net.token_symbols
        assert "EURC" in net.token_symbols

    def test_solana_is_svm(self):
        net = get_network("solana")
        assert net is not None
        assert net.network_type == "svm"
        assert net.chain_id is None
        assert not net.has_escrow

    def test_get_chain_id(self):
        assert get_chain_id("base") == 8453
        assert get_chain_id("ethereum") == 1
        assert get_chain_id("polygon") == 137
        assert get_chain_id("nonexistent") is None

    def test_is_valid_pair(self):
        assert is_valid_pair("base", "USDC") is True
        assert is_valid_pair("base", "EURC") is True
        assert is_valid_pair("base", "PYUSD") is False
        assert is_valid_pair("ethereum", "PYUSD") is True
        assert is_valid_pair("nonexistent", "USDC") is False

    def test_get_supported_tokens(self):
        tokens = get_supported_tokens("ethereum")
        assert "USDC" in tokens
        assert "EURC" in tokens
        assert "PYUSD" in tokens
        assert "AUSD" in tokens
        assert get_supported_tokens("nonexistent") == []
        assert get_supported_tokens("arc") == ["USDC", "EURC"]  # EURC: 0.13.0

    def test_escrow_networks(self):
        escrow = get_escrow_networks()
        assert "base" in escrow
        assert "ethereum" in escrow
        assert "solana" not in escrow

    def test_21_networks_total(self):
        """SDK-37: full registry — 14 EVM mainnets + solana + near + 5 testnets.

        Arc made it 13 EVM mainnets (R5 of the Arc plan, 2026-09-23). EM-1
        gave it the generation-D escrow singleton and EM-2a EM's operator, so
        it runs the full escrow lifecycle. 0.13.0 vendors EM's resolved
        registry (EM#803): near, robinhood (the 14th EVM mainnet, with
        production's escrow and operator) and robinhood-testnet, which EM's
        module builds by a call and the ast reading could not see.
        """
        assert len(NETWORKS) == 21
        for name in ("hyperevm", "unichain", "scroll", "near"):
            assert name in NETWORKS
            assert not NETWORKS[name].has_escrow
        assert NETWORKS["arc"].has_escrow is True
        assert NETWORKS["arc"].has_operator is True
        assert has_escrow_support("arc") is True
        assert NETWORKS["near"].network_type == "near"
        assert NETWORKS["near"].chain_id is None
        assert get_chain_id("robinhood") == 4663
        assert has_escrow_support("robinhood") is True
        assert get_chain_id("robinhood-testnet") == 46630
        assert has_escrow_support("robinhood-testnet") is False

    def test_testnet_flags(self):
        testnets = {n for n, net in NETWORKS.items() if net.is_testnet}
        assert testnets == {
            "robinhood-testnet",
            "base-sepolia",
            "ethereum-sepolia",
            "polygon-amoy",
            "arbitrum-sepolia",
        }

    def test_escrow_support_requires_escrow_and_operator(self):
        """SDK-37: has_escrow_support = escrow AND operator (backend rule).
        base-sepolia carries the escrow singleton but no operator — it can
        NOT run the full Fase 2 lifecycle."""
        sepolia = NETWORKS["base-sepolia"]
        assert sepolia.has_escrow is True
        assert sepolia.has_operator is False
        assert has_escrow_support("base-sepolia") is False
        assert has_escrow_support("base") is True
        assert has_escrow_support("solana") is False
        assert has_escrow_support("nonexistent") is False
        # 13 networks carry the escrow singleton (arc since EM-1, robinhood
        # since 0.13.0); only the 11 mainnets with a deployed operator (arc
        # since EM-2a) support the full lifecycle.
        assert sum(1 for n in NETWORKS.values() if n.has_escrow) == 13
        assert len(get_escrow_networks()) == 11
        assert "arc" in get_escrow_networks()
        assert "robinhood" in get_escrow_networks()
        assert set(get_escrow_networks()) == {
            n for n in NETWORKS if has_escrow_support(n)
        }

    def test_defaults(self):
        assert DEFAULT_NETWORK == "base"
        assert DEFAULT_TOKEN == "USDC"

    def test_operator_flag(self):
        net = get_network("base")
        assert net is not None
        assert net.has_operator is True
        sol = get_network("solana")
        assert sol is not None
        assert sol.has_operator is False

    def test_token_address_format(self):
        """EVM tokens start with 0x, Solana tokens are base58."""
        base_usdc = get_network("base").get_token("USDC")
        assert base_usdc.address.startswith("0x")
        sol_usdc = get_network("solana").get_token("USDC")
        assert not sol_usdc.address.startswith("0x")
