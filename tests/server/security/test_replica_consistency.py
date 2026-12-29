"""Security decisions must not depend on which server process gets a request.

MCP 2026-07-28 has no protocol session, so consecutive requests from one client
can land on different replicas. Each test builds two sets of components over one
store, as two processes would.
"""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from fastmcp import Client
from fastmcp.exceptions import MCPError
from fastmcp.server.security.config import ReflexiveConfig, SecurityConfig
from fastmcp.server.security.consent.graph import ConsentGraph
from fastmcp.server.security.consent.models import ConsentNode, ConsentQuery, NodeType
from fastmcp.server.security.contracts.broker import ContextBroker
from fastmcp.server.security.contracts.crypto import (
    ContractCryptoHandler,
    SigningAlgorithm,
)
from fastmcp.server.security.contracts.schema import (
    ContractNegotiationRequest,
    ContractStatus,
    ContractTerm,
    NegotiationStatus,
)
from fastmcp.server.security.http.api import SecurityAPI
from fastmcp.server.security.provenance.ledger import ProvenanceLedger
from fastmcp.server.security.provenance.records import ProvenanceAction
from fastmcp.server.security.reflexive.analyzer import (
    BehavioralAnalyzer,
    EscalationEngine,
)
from fastmcp.server.security.reflexive.models import (
    DriftEvent,
    DriftSeverity,
    DriftType,
    EscalationAction,
    EscalationRule,
)
from fastmcp.server.security.reflexive.profiles import ActorProfileManager
from fastmcp.server.security.storage import (
    MemoryBackend,
    PostgresBackend,
    SharedStateBackend,
    SQLiteBackend,
)
from securemcp import SecureMCP


@pytest.fixture(params=["memory", "sqlite", "postgres"])
def replicas(request, tmp_path):
    """Two backend handles over the same store."""
    if request.param == "memory":
        backend = MemoryBackend()
        yield backend, backend
    elif request.param == "sqlite":
        path = str(tmp_path / "shared.db")
        backends = SQLiteBackend(path), SQLiteBackend(path)
        yield backends
        for backend in backends:
            backend.close()
    else:
        dsn = request.getfixturevalue("registry_dsn")
        yield PostgresBackend(dsn), PostgresBackend(dsn)


def drift(actor_id: str = "agent") -> DriftEvent:
    return DriftEvent(
        drift_type=DriftType.FREQUENCY_SPIKE,
        severity=DriftSeverity.CRITICAL,
        actor_id=actor_id,
        description="spike",
        observed_value=50,
        baseline_value=5,
        deviation=9,
    )


# ── Storage primitives ──────────────────────────────────────────────


def test_builtin_backends_support_shared_state(replicas):
    assert isinstance(replicas[0], SharedStateBackend)


def test_shared_state_rejects_stale_writes(replicas):
    a, b = replicas
    assert a.load_shared_state("ns", "k") is None
    assert a.save_shared_state("ns", "k", {"by": "a"}, expected_version=0)
    assert not b.save_shared_state("ns", "k", {"by": "b"}, expected_version=0)
    assert b.save_shared_state("ns", "k", {"by": "b"}, expected_version=1)
    assert not a.save_shared_state("ns", "k", {"by": "a"}, expected_version=1)
    assert a.load_shared_state("ns", "k") == (2, {"by": "b"})
    assert a.delete_shared_state("ns", "k")
    assert not b.delete_shared_state("ns", "k")


def test_touch_counts_every_concurrent_increment(replicas):
    with ThreadPoolExecutor(8) as pool:
        versions = list(
            pool.map(lambda i: replicas[i % 2].touch_shared_state("ns", "k"), range(40))
        )
    assert sorted(versions) == list(range(1, 41))


def test_shared_events_leave_the_window(replicas):
    a, b = replicas
    assert a.record_shared_event("ns", "k", 60) == 1
    assert b.record_shared_event("ns", "k", 60) == 2
    assert a.record_shared_event("ns", "other", 60) == 1
    time.sleep(0.1)
    assert b.record_shared_event("ns", "k", 0.05) == 1


def test_failed_link_appends_nothing(replicas):
    a, b = replicas

    def fail(missing):
        raise RuntimeError("no")

    with pytest.raises(RuntimeError):
        a.append_linked("provenance", "ledger", 0, fail)
    assert b.load_linked_since("provenance", "ledger", 0) == []
    a.append_linked("provenance", "ledger", 0, lambda missing: {"record_id": "r"})
    assert [d for _, d in b.load_linked_since("provenance", "ledger", 0)] == [
        {"record_id": "r"}
    ]


def test_postgres_replicas_can_start_together(registry_dsn):
    with ThreadPoolExecutor(6) as pool:
        backends = list(pool.map(PostgresBackend, [registry_dsn] * 6))
    assert backends[0].touch_shared_state("ns", "k") == 1


# ── Hash-chained logs ───────────────────────────────────────────────


def test_ledger_replicas_extend_one_chain(replicas):
    a, b = (ProvenanceLedger(backend=backend) for backend in replicas)
    first = a.record(ProvenanceAction.TOOL_CALLED, "agent", "one")
    second = b.record(ProvenanceAction.TOOL_CALLED, "agent", "two")
    a.record(ProvenanceAction.TOOL_CALLED, "agent", "three")

    assert second.previous_hash == first.compute_hash()
    restarted = ProvenanceLedger(backend=replicas[0])
    for ledger in (a, b, restarted):
        assert [r.resource_id for r in ledger.all_records] == ["one", "two", "three"]
        assert ledger.verify_chain()
        assert ledger.verify_tree()
    assert a.root_hash == b.root_hash == restarted.root_hash


def test_ledger_chain_survives_concurrent_writers(replicas):
    def write(index):
        ledger = ProvenanceLedger(backend=replicas[index % 2])
        for _ in range(5):
            ledger.record(ProvenanceAction.TOOL_CALLED, f"agent-{index}")

    with ThreadPoolExecutor(4) as pool:
        list(pool.map(write, range(4)))

    ledger = ProvenanceLedger(backend=replicas[0])
    assert ledger.record_count == 20
    assert ledger.verify_chain()


# ── Contracts ───────────────────────────────────────────────────────


def reject_unless_agreed(terms, context):
    return terms, [] if context.get("agreed") else ["not yet"]


def broker(backend, **kwargs) -> ContextBroker:
    from fastmcp.server.security.contracts.exchange_log import ExchangeLog

    return ContextBroker(
        backend=backend,
        exchange_log=ExchangeLog(backend=backend),
        term_evaluator=reject_unless_agreed,
        **kwargs,
    )


def proposal(session_id=None, *, agreed=False, agent_id="agent"):
    extra = {"session_id": session_id} if session_id else {}
    return ContractNegotiationRequest(
        agent_id=agent_id,
        proposed_terms=[ContractTerm(term_id="t", description="d")],
        context={"agreed": agreed},
        **extra,
    )


async def test_negotiation_continues_on_another_replica(replicas):
    a, b = (broker(backend) for backend in replicas)
    opened = await a.negotiate(proposal())
    assert opened.status == NegotiationStatus.COUNTER

    accepted = await b.negotiate(proposal(opened.session_id, agreed=True))

    assert accepted.status == NegotiationStatus.ACCEPTED
    assert accepted.session_id == opened.session_id
    assert accepted.contract is not None
    contract_id = accepted.contract.contract_id
    assert [c.contract_id for c in a.get_active_contracts_for_agent("agent")] == [
        contract_id
    ]
    retried = await a.negotiate(proposal(opened.session_id, agreed=True))
    assert retried.contract is not None
    assert retried.contract.contract_id == contract_id
    for replica in (a, b):
        assert replica.exchange_log.verify_chain(opened.session_id)
        assert (
            replica.exchange_log.get_session_summary(opened.session_id)["entry_count"]
            == 5
        )


async def test_negotiation_session_stays_bound_to_its_agent(replicas):
    a, b = (broker(backend) for backend in replicas)
    opened = await a.negotiate(proposal())
    stolen = await b.negotiate(
        proposal(opened.session_id, agreed=True, agent_id="intruder")
    )
    assert stolen.status == NegotiationStatus.REJECTED


async def test_round_limit_counts_rounds_on_every_replica(replicas):
    brokers = [broker(backend, max_rounds=3) for backend in replicas]
    session_id = (await brokers[0].negotiate(proposal())).session_id
    statuses = [
        (await brokers[i % 2].negotiate(proposal(session_id))).status for i in range(3)
    ]
    assert statuses == [
        NegotiationStatus.COUNTER,
        NegotiationStatus.COUNTER,
        NegotiationStatus.REJECTED,
    ]


async def test_concurrent_acceptance_creates_one_contract(replicas):
    a, b = (broker(backend) for backend in replicas)
    opened = await a.negotiate(proposal())
    raced = []

    async def race(terms, context):
        # The other replica accepts while this one is still evaluating.
        if not raced:
            raced.append(await b.negotiate(proposal(opened.session_id, agreed=True)))
        return terms, []

    a._term_evaluator = race
    late = await a.negotiate(proposal(opened.session_id, agreed=True))

    assert late.contract is not None
    assert late.contract.contract_id == raced[0].contract.contract_id
    assert len(a.get_active_contracts_for_agent("agent")) == 1
    assert a.exchange_log.verify_chain(opened.session_id)


async def test_revocation_applies_on_every_replica(replicas):
    a, b = (broker(backend) for backend in replicas)
    accepted = await a.negotiate(proposal(agreed=True))
    assert accepted.contract is not None
    assert b.get_active_contracts_for_agent("agent")

    assert await b.revoke_contract(accepted.contract.contract_id)

    assert a.get_active_contracts_for_agent("agent") == []


async def test_countersignature_cannot_undo_a_revocation(replicas):
    from fastmcp.server.security.contracts.agent_registry import AgentKeyRegistry

    key = b"agent-secret-key-for-tests-32-bytes!"
    registry = AgentKeyRegistry()
    registry.register_agent_key("agent", key, SigningAlgorithm.HMAC_SHA256)
    server_crypto = ContractCryptoHandler(
        algorithm=SigningAlgorithm.HMAC_SHA256, secret_key=b"server-secret" * 4
    )
    agent_crypto = ContractCryptoHandler(
        algorithm=SigningAlgorithm.HMAC_SHA256, secret_key=key
    )
    a, b = (
        broker(backend, crypto_handler=server_crypto, agent_registry=registry)
        for backend in replicas
    )
    pending = (await a.negotiate(proposal(agreed=True))).contract
    assert pending is not None
    signature = agent_crypto.sign(pending.to_dict(), signer_id="agent")

    # Revoke between b's read of the contract and its write.
    verify = server_crypto.verify_with_external_key
    stored = replicas[0].load_contract(a.broker_id, pending.contract_id)
    assert stored is not None

    def revoke_then_verify(*args):
        replicas[0].save_contract(
            a.broker_id,
            pending.contract_id,
            {**stored, "status": ContractStatus.REVOKED.value},
        )
        return verify(*args)

    server_crypto.verify_with_external_key = revoke_then_verify  # ty: ignore[invalid-assignment]
    signed, _ = await b.agent_sign_contract(pending.contract_id, signature)

    assert not signed
    assert a.get_active_contracts_for_agent("agent") == []


# ── Consent ─────────────────────────────────────────────────────────


def test_consent_changes_apply_on_every_replica(replicas):
    a, b = (ConsentGraph(backend=backend) for backend in replicas)
    query = ConsentQuery(source_id="owner", target_id="agent", scope="read")
    assert not b.evaluate(query).granted

    edge = a.grant("owner", "agent", {"read"})
    assert b.evaluate(query).granted

    assert b.revoke(edge.edge_id)
    assert not a.evaluate(query).granted


def test_removed_consent_node_does_not_come_back(replicas):
    a, b = (ConsentGraph(backend=backend) for backend in replicas)
    a.add_node(ConsentNode("agent", NodeType.AGENT, "Agent"))
    a.grant("owner", "agent", {"read"})
    a.grant("agent", "agent", {"read"})
    assert b.edge_count == 2

    assert a.remove_node("agent")

    restarted = ConsentGraph(backend=replicas[0])
    for graph in (a, b, restarted):
        assert graph.edge_count == 0
        assert graph.node_count == 0


# ── Behavioral enforcement ──────────────────────────────────────────


def engine(backend, threshold_count=1) -> EscalationEngine:
    return EscalationEngine(
        rules=[
            EscalationRule(
                rule_id="suspend",
                min_severity=DriftSeverity.HIGH,
                action=EscalationAction.SUSPEND_AGENT,
                threshold_count=threshold_count,
                cooldown_seconds=0,
            )
        ],
        backend=backend,
    )


def test_trigger_threshold_counts_every_replica(replicas):
    a, b = (engine(backend, threshold_count=3) for backend in replicas)
    assert not a.evaluate(drift())
    assert not b.evaluate(drift())
    assert a.evaluate(drift())


def test_threat_score_accumulates_across_replicas(replicas):
    a, b = (ActorProfileManager(backend=backend) for backend in replicas)
    a.record_drift("agent", drift())
    b.record_drift("agent", drift())
    assert a.threat_score("agent") == pytest.approx(30, abs=0.5)
    assert b.threat_score("agent") == pytest.approx(30, abs=0.5)


def test_baseline_learns_from_every_replica(replicas):
    a, b = (BehavioralAnalyzer(backend=backend) for backend in replicas)
    a.observe("agent", "calls", 1)
    b.observe("agent", "calls", 3)
    a.observe("agent", "calls", 2)
    baseline = a.get_baseline("agent", "calls")
    assert baseline is not None
    assert (baseline.sample_count, baseline.mean) == (3, pytest.approx(2))

    b.reset_baseline("agent")
    a.observe("agent", "calls", 7)
    baseline = a.get_baseline("agent", "calls")
    assert baseline is not None
    assert baseline.sample_count == 1


async def test_suspension_blocks_every_replica_until_reinstated(replicas):
    servers = []
    for backend in replicas:
        server = SecureMCP(
            "replica",
            security=SecurityConfig(reflexive=ReflexiveConfig(), backend=backend),
        )

        @server.tool
        def ping() -> str:
            return "pong"

        servers.append(server)
    context = servers[1].security_context
    assert context is not None and context.escalation_engine is not None

    async def call(server):
        async with Client(server, mode="2026-07-28") as client:
            return (await client.call_tool("ping")).data

    assert await call(servers[1]) == "pong"
    engine(replicas[0]).suspend("anonymous", reason="drift")
    for server in servers:
        with pytest.raises(MCPError):
            await call(server)

    api = SecurityAPI.from_context(context)
    assert api.reinstate_actor("anonymous")["reinstated"] is True
    assert api.reinstate_actor("anonymous")["reinstated"] is False
    for server in servers:
        assert await call(server) == "pong"


async def test_call_rate_counts_every_replica(replicas):
    servers = []
    for backend in replicas:
        server = SecureMCP(
            "replica",
            security=SecurityConfig(reflexive=ReflexiveConfig(), backend=backend),
        )

        @server.tool
        def ping() -> str:
            return "pong"

        servers.append(server)

    for index in range(4):
        async with Client(servers[index % 2]) as client:
            await client.call_tool("ping")

    stored = replicas[0].load_baseline("default", "anonymous", "calls_per_minute")
    assert stored is not None
    assert stored["max_value"] == 4
