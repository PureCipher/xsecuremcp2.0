"""Storage backend protocol for SecureMCP.

Defines the interface that all storage backends must implement.
Data flows as JSON-safe dicts — serialization is handled by the
calling components using the serialization module.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Literal, Protocol, runtime_checkable

LinkedStream = Literal["provenance", "exchange"]
"""Hash-chained, append-only streams that need atomic head-and-append."""


@runtime_checkable
class StorageBackend(Protocol):
    """Sync storage backend for SecureMCP security layers.

    All methods accept and return JSON-safe dicts. The calling
    component is responsible for serialization/deserialization
    via the ``storage.serialization`` module.

    Append-only methods (``append_*``) are used for ledgers and logs
    where data is never modified after creation. Save/remove methods
    are used for mutable state.
    """

    # ── Provenance Ledger ─────────────────────────────────────────

    def append_provenance_record(
        self, ledger_id: str, record_data: dict[str, Any]
    ) -> None:
        """Persist a single provenance record (append-only)."""
        ...

    def load_provenance_records(self, ledger_id: str) -> list[dict[str, Any]]:
        """Load all provenance records for a ledger, in order."""
        ...

    # ── Exchange Log ──────────────────────────────────────────────

    def append_exchange_entry(self, log_id: str, entry_data: dict[str, Any]) -> None:
        """Persist a single exchange log entry (append-only)."""
        ...

    def load_exchange_entries(self, log_id: str) -> list[dict[str, Any]]:
        """Load all exchange log entries for a log, in order."""
        ...

    # ── Contracts ─────────────────────────────────────────────────

    def save_contract(
        self, broker_id: str, contract_id: str, data: dict[str, Any]
    ) -> None:
        """Persist or update an active contract."""
        ...

    def remove_contract(self, broker_id: str, contract_id: str) -> None:
        """Remove a contract (e.g., after revocation)."""
        ...

    def load_contracts(self, broker_id: str) -> dict[str, dict[str, Any]]:
        """Load all contracts for a broker. Returns {contract_id: data}."""
        ...

    # ── Behavioral Baselines ──────────────────────────────────────

    def save_baseline(
        self,
        analyzer_id: str,
        actor_id: str,
        metric_name: str,
        data: dict[str, Any],
    ) -> None:
        """Persist or update a behavioral baseline."""
        ...

    def remove_baseline(
        self, analyzer_id: str, actor_id: str, metric_name: str | None = None
    ) -> None:
        """Remove baselines for an actor. If metric_name is None, remove all."""
        ...

    def load_baselines(self, analyzer_id: str) -> dict[str, dict[str, dict[str, Any]]]:
        """Load all baselines. Returns {actor_id: {metric_name: data}}."""
        ...

    # ── Drift History ─────────────────────────────────────────────

    def append_drift_event(self, analyzer_id: str, event_data: dict[str, Any]) -> None:
        """Persist a drift event (append-only)."""
        ...

    def load_drift_history(self, analyzer_id: str) -> list[dict[str, Any]]:
        """Load all drift events for an analyzer, in order."""
        ...

    # ── Escalation History ────────────────────────────────────────

    def append_escalation(self, engine_id: str, data: dict[str, Any]) -> None:
        """Persist an escalation record (append-only)."""
        ...

    def load_escalations(self, engine_id: str) -> list[dict[str, Any]]:
        """Load all escalation records for an engine, in order."""
        ...

    # ── Consent Graph ─────────────────────────────────────────────

    def save_consent_node(
        self, graph_id: str, node_id: str, data: dict[str, Any]
    ) -> None:
        """Persist or update a consent node."""
        ...

    def remove_consent_node(self, graph_id: str, node_id: str) -> None:
        """Remove a consent node."""
        ...

    def save_consent_edge(
        self, graph_id: str, edge_id: str, data: dict[str, Any]
    ) -> None:
        """Persist or update a consent edge."""
        ...

    def remove_consent_edge(self, graph_id: str, edge_id: str) -> None:
        """Remove a consent edge."""
        ...

    def save_consent_group(
        self, graph_id: str, group_id: str, members: list[str]
    ) -> None:
        """Persist or update a consent group's membership."""
        ...

    def remove_consent_group(self, graph_id: str, group_id: str) -> None:
        """Remove a consent group."""
        ...

    def append_consent_audit(self, graph_id: str, entry: dict[str, Any]) -> None:
        """Persist a consent audit log entry (append-only)."""
        ...

    def load_consent_graph(self, graph_id: str) -> dict[str, Any]:
        """Load consent graph state.

        Returns::

            {
                "nodes": {node_id: data, ...},
                "edges": {edge_id: data, ...},
                "groups": {group_id: [member_id, ...], ...},
                "audit_log": [entry, ...],
            }
        """
        ...

    # ── Marketplace ───────────────────────────────────────────────

    def save_server_registration(
        self, mp_id: str, server_id: str, data: dict[str, Any]
    ) -> None:
        """Persist or update a server registration."""
        ...

    def remove_server_registration(self, mp_id: str, server_id: str) -> None:
        """Remove a server registration."""
        ...

    def append_marketplace_audit(self, mp_id: str, entry: dict[str, Any]) -> None:
        """Persist a marketplace audit log entry (append-only)."""
        ...

    def load_marketplace(self, mp_id: str) -> dict[str, Any]:
        """Load marketplace state.

        Returns::

            {
                "servers": {server_id: data, ...},
                "audit_log": [entry, ...],
            }
        """
        ...

    # ── Policy Versioning ────────────────────────────────────────

    def save_policy_version(self, policy_set_id: str, data: dict[str, Any]) -> None:
        """Persist the full version history for a policy set."""
        ...

    def load_policy_versions(self, policy_set_id: str) -> dict[str, Any] | None:
        """Load version history for a policy set. Returns None if not found."""
        ...

    def save_policy_workbench_state(
        self,
        policy_set_id: str,
        data: dict[str, Any],
    ) -> None:
        """Persist policy workbench state for a policy set."""
        ...

    def load_policy_workbench_state(
        self,
        policy_set_id: str,
    ) -> dict[str, Any] | None:
        """Load policy workbench state for a policy set, if any."""
        ...

    # ── Policy Proposals ────────────────────────────────────────

    def save_policy_proposal(
        self, governor_id: str, proposal_id: str, data: dict[str, Any]
    ) -> None:
        """Persist or update a policy proposal."""
        ...

    def remove_policy_proposal(self, governor_id: str, proposal_id: str) -> None:
        """Remove a policy proposal (after deployment/rejection/withdrawal)."""
        ...

    def load_policy_proposals(self, governor_id: str) -> dict[str, dict[str, Any]]:
        """Load all proposals for a governor. Returns {proposal_id: data}."""
        ...

    # ── Tool Marketplace ──────────────────────────────────────────

    def save_tool_listing(
        self, mp_id: str, listing_id: str, data: dict[str, Any]
    ) -> None:
        """Persist or update a tool listing."""
        ...

    def remove_tool_listing(self, mp_id: str, listing_id: str) -> None:
        """Remove a tool listing."""
        ...

    def append_tool_install(
        self, mp_id: str, listing_id: str, data: dict[str, Any]
    ) -> None:
        """Persist a tool install record (append-only)."""
        ...

    def append_tool_review(
        self, mp_id: str, listing_id: str, data: dict[str, Any]
    ) -> None:
        """Persist a tool review (append-only)."""
        ...

    def load_tool_marketplace(self, mp_id: str) -> dict[str, Any]:
        """Load tool marketplace state.

        Returns::

            {
                "listings": {listing_id: data, ...},
                "installs": {listing_id: [record, ...], ...},
            }
        """
        ...


@runtime_checkable
class SharedStateBackend(StorageBackend, Protocol):
    """A backend that several server processes can enforce from at once.

    MCP 2026-07-28 has no protocol session, so consecutive requests from one
    client may land on different replicas. These operations let the security
    layers make each decision from shared state instead of process memory.

    It is a separate protocol so custom ``StorageBackend`` implementations keep
    working; layers given one of those retain per-process behaviour.
    """

    # ── Versioned documents and counters ──────────────────────────

    def load_shared_state(
        self, namespace: str, key: str
    ) -> tuple[int, dict[str, Any]] | None:
        """Return ``(version, data)``, or None if the document is absent."""
        ...

    def save_shared_state(
        self, namespace: str, key: str, data: dict[str, Any], *, expected_version: int
    ) -> bool:
        """Write only if the stored version matches (0 means "absent").

        Returns False, changing nothing, when another writer got there first.
        """
        ...

    def delete_shared_state(self, namespace: str, key: str) -> bool:
        """Delete a document. Returns True if it existed."""
        ...

    def touch_shared_state(self, namespace: str, key: str) -> int:
        """Atomically increment a document's version and return it.

        Creates the document at version 1. Usable as a counter or as a
        change marker for cached data.
        """
        ...

    def record_shared_event(
        self, namespace: str, key: str, window_seconds: float
    ) -> int:
        """Record an event now and return the count within the trailing window."""
        ...

    # ── Hash-chained streams ──────────────────────────────────────

    def append_linked(
        self,
        stream: LinkedStream,
        namespace: str,
        after: int,
        build: Callable[[list[tuple[int, dict[str, Any]]]], dict[str, Any]],
    ) -> int:
        """Append one entry that links to the current head, atomically.

        ``build`` receives the ``(position, data)`` entries stored after
        position ``after``, and returns the entry to append. No other
        ``append_linked`` on the same stream and namespace can interleave.
        Returns the new entry's position.
        """
        ...

    def load_linked_since(
        self, stream: LinkedStream, namespace: str, after: int
    ) -> list[tuple[int, dict[str, Any]]]:
        """Return ``(position, data)`` entries stored after ``after``, in order."""
        ...

    # ── Targeted reads of mutable state ───────────────────────────

    def load_contract(self, broker_id: str, contract_id: str) -> dict[str, Any] | None:
        """Load one contract."""
        ...

    def load_agent_contracts(
        self, broker_id: str, agent_id: str
    ) -> dict[str, dict[str, Any]]:
        """Load one agent's contracts. Returns {contract_id: data}."""
        ...

    def update_contract_if_status(
        self,
        broker_id: str,
        contract_id: str,
        expected_status: str,
        data: dict[str, Any],
    ) -> bool:
        """Replace a contract only while its stored status is as expected."""
        ...

    def load_baseline(
        self, analyzer_id: str, actor_id: str, metric_name: str
    ) -> dict[str, Any] | None:
        """Load one behavioral baseline."""
        ...


def shared_backend(backend: StorageBackend | None) -> SharedStateBackend | None:
    """Return the backend if it supports cross-process enforcement, else None."""
    return backend if isinstance(backend, SharedStateBackend) else None
