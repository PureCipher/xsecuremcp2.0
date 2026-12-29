"""Context Broker for SecureMCP.

Manages contract negotiation sessions between agents and servers.
Handles the full lifecycle: initiate → propose → counter → accept/reject.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any

from fastmcp.server.security.contracts.agent_registry import AgentKeyRegistry
from fastmcp.server.security.contracts.crypto import (
    ContractCryptoHandler,
    SignatureInfo,
    compute_digest,
)
from fastmcp.server.security.contracts.exchange_log import (
    ExchangeEventType,
    ExchangeLog,
)
from fastmcp.server.security.contracts.schema import (
    Contract,
    ContractNegotiationRequest,
    ContractNegotiationResponse,
    ContractStatus,
    ContractTerm,
    NegotiationStatus,
)
from fastmcp.server.security.storage.backend import (
    StorageBackend,
    shared_backend,
)

logger = logging.getLogger(__name__)

_PendingEvent = tuple[ExchangeEventType, str, dict[str, Any]]
"""An exchange log event, ``(type, actor, data)``, held until its round commits."""

_MAX_NEGOTIATION_ATTEMPTS = 5


@dataclass
class NegotiationSession:
    """State of an ongoing negotiation session.

    Attributes:
        session_id: Unique session identifier.
        agent_id: The agent negotiating.
        server_id: The server identity.
        current_terms: The latest set of terms under negotiation.
        round_count: How many negotiation rounds have occurred.
        created_at: When the session started.
        last_activity: When the last action occurred.
        status: Current session status.
        contract: The resulting contract (once accepted).
    """

    session_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    agent_id: str = ""
    server_id: str = ""
    current_terms: list[ContractTerm] = field(default_factory=list)
    round_count: int = 0
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    last_activity: datetime = field(default_factory=lambda: datetime.now(UTC))
    status: NegotiationStatus = NegotiationStatus.PENDING
    contract: Contract | None = None


def _session_to_dict(session: NegotiationSession) -> dict[str, Any]:
    from fastmcp.server.security.storage.serialization import (
        contract_term_to_dict,
        contract_to_dict,
    )

    return {
        "session_id": session.session_id,
        "agent_id": session.agent_id,
        "server_id": session.server_id,
        "current_terms": [contract_term_to_dict(t) for t in session.current_terms],
        "round_count": session.round_count,
        "created_at": session.created_at.isoformat(),
        "last_activity": session.last_activity.isoformat(),
        "status": session.status.value,
        "contract": contract_to_dict(session.contract) if session.contract else None,
    }


def _session_from_dict(data: dict[str, Any]) -> NegotiationSession:
    from fastmcp.server.security.storage.serialization import (
        contract_from_dict,
        contract_term_from_dict,
    )

    return NegotiationSession(
        session_id=data["session_id"],
        agent_id=data["agent_id"],
        server_id=data["server_id"],
        current_terms=[contract_term_from_dict(t) for t in data["current_terms"]],
        round_count=data["round_count"],
        created_at=datetime.fromisoformat(data["created_at"]),
        last_activity=datetime.fromisoformat(data["last_activity"]),
        status=NegotiationStatus(data["status"]),
        contract=contract_from_dict(data["contract"]) if data["contract"] else None,
    )


class _NegotiationConflictError(Exception):
    """Another server process advanced the session first."""


class ContextBroker:
    """Manages contract negotiation between agents and servers.

    The broker coordinates the negotiation protocol:
    1. Agent sends a ``ContractNegotiationRequest`` with proposed terms
    2. Server evaluates terms against its policy (via ``term_evaluator``)
    3. Server accepts, rejects, or counter-proposes
    4. On acceptance, contract is created and optionally signed

    Example::

        from fastmcp.server.security.contracts import (
            ContractNegotiationRequest,
            ContractTerm,
        )
        from fastmcp.server.security.contracts.broker import ContextBroker

        broker = ContextBroker(server_id="my-server")

        request = ContractNegotiationRequest(
            agent_id="agent-1",
            proposed_terms=[
                ContractTerm(description="Read-only access", constraint={"read_only": True}),
            ],
        )
        response = await broker.negotiate(request)

    Args:
        server_id: Identity of this server.
        crypto_handler: Optional handler for contract signing.
        exchange_log: Optional log for non-repudiation recording.
        term_evaluator: Async callable that evaluates proposed terms.
            Receives (terms, context) and returns (accepted_terms, rejected_reasons).
            If None, all terms are accepted by default.
        default_terms: Server-mandated terms added to every contract.
        max_rounds: Maximum negotiation rounds before auto-reject.
        session_timeout: How long sessions remain active.
        contract_duration: Default contract validity duration.
    """

    def __init__(
        self,
        server_id: str = "securemcp-server",
        *,
        crypto_handler: ContractCryptoHandler | None = None,
        exchange_log: ExchangeLog | None = None,
        term_evaluator: Any = None,
        default_terms: list[ContractTerm] | None = None,
        max_rounds: int = 5,
        session_timeout: timedelta = timedelta(minutes=30),
        contract_duration: timedelta = timedelta(hours=1),
        broker_id: str = "default",
        backend: StorageBackend | None = None,
        agent_registry: AgentKeyRegistry | None = None,
    ) -> None:
        self.server_id = server_id
        self.broker_id = broker_id
        self._backend = backend
        self._shared = shared_backend(backend)
        self.crypto_handler = crypto_handler
        self.agent_registry = agent_registry
        self.exchange_log = exchange_log or ExchangeLog()
        self._term_evaluator = term_evaluator
        self.default_terms = default_terms or []
        self.max_rounds = max_rounds
        self.session_timeout = session_timeout
        self.contract_duration = contract_duration

        self._sessions: dict[str, NegotiationSession] = {}
        self._active_contracts: dict[str, Contract] = {}
        self._lock = asyncio.Lock()

        # Load persisted contracts
        if self._backend is not None:
            self._load_from_backend()

    def _load_from_backend(self) -> None:
        """Load active contracts from backend."""
        if self._backend is None:
            return
        from fastmcp.server.security.storage.serialization import contract_from_dict

        raw_contracts = self._backend.load_contracts(self.broker_id)
        for contract_id, data in raw_contracts.items():
            contract = contract_from_dict(data)
            self._active_contracts[contract_id] = contract

    async def negotiate(
        self, request: ContractNegotiationRequest
    ) -> ContractNegotiationResponse:
        """Process a negotiation request.

        If the request has an existing session_id, continues that session.
        Otherwise, starts a new session.

        Args:
            request: The negotiation request from an agent.

        Returns:
            ContractNegotiationResponse with the outcome.
        """
        async with self._lock:
            for _ in range(_MAX_NEGOTIATION_ATTEMPTS):
                version = self._refresh_session(request.session_id)
                try:
                    if request.session_id and request.session_id in self._sessions:
                        return await self._continue_negotiation(request, version)
                    return await self._start_negotiation(request)
                except _NegotiationConflictError:
                    # Nothing was logged or stored; redo the round from the
                    # state the other process committed.
                    continue
        raise RuntimeError(
            f"Negotiation session {request.session_id} is being changed concurrently"
        )

    def _refresh_session(self, session_id: str | None) -> int:
        """Load a session's committed state and return its version."""
        if self._shared is None or not session_id:
            return 0
        state = self._shared.load_shared_state(self._session_namespace, session_id)
        if state is None:
            self._sessions.pop(session_id, None)
            return 0
        version, data = state
        self._sessions[session_id] = _session_from_dict(data)
        return version

    @property
    def _session_namespace(self) -> str:
        return f"negotiation:{self.broker_id}"

    def _commit(
        self,
        session: NegotiationSession,
        version: int,
        events: list[_PendingEvent],
    ) -> None:
        """Commit a round, then publish its log events and contract.

        The session write is the commit point: if another process got there
        first it raises before anything else becomes visible.
        """
        if self._shared is not None and not self._shared.save_shared_state(
            self._session_namespace,
            session.session_id,
            _session_to_dict(session),
            expected_version=version,
        ):
            raise _NegotiationConflictError
        self._sessions[session.session_id] = session
        if session.contract is not None:
            self._store_contract(session.contract)
        for event_type, actor_id, data in events:
            self.exchange_log.record(
                session_id=session.session_id,
                event_type=event_type,
                actor_id=actor_id,
                data=data,
            )

    def _store_contract(self, contract: Contract) -> None:
        """Hold a contract in memory and persist it."""
        self._active_contracts[contract.contract_id] = contract
        if self._backend is not None:
            from fastmcp.server.security.storage.serialization import contract_to_dict

            self._backend.save_contract(
                self.broker_id, contract.contract_id, contract_to_dict(contract)
            )

    async def _start_negotiation(
        self, request: ContractNegotiationRequest
    ) -> ContractNegotiationResponse:
        """Start a new negotiation session."""
        session = NegotiationSession(
            agent_id=request.agent_id,
            server_id=self.server_id,
        )
        events: list[_PendingEvent] = []

        # Log session start
        events.append(
            (
                ExchangeEventType.SESSION_STARTED,
                self.server_id,
                {"agent_id": request.agent_id},
            )
        )

        # Log received proposal
        events.append(
            (
                ExchangeEventType.PROPOSAL_RECEIVED,
                request.agent_id,
                {
                    "term_count": len(request.proposed_terms),
                    "request_id": request.request_id,
                },
            )
        )

        # Server defaults are mandatory and win any term-id collision with an
        # agent proposal.
        all_terms = self._terms_for_round(request.proposed_terms)

        # Evaluate terms
        accepted_terms, rejected_reasons = await self._evaluate_terms(
            all_terms, request.context
        )

        if rejected_reasons:
            # Counter-propose with only accepted terms
            session.current_terms = accepted_terms
            session.round_count += 1
            session.status = NegotiationStatus.COUNTER

            events.append(
                (
                    ExchangeEventType.COUNTER_SENT,
                    self.server_id,
                    {"reasons": rejected_reasons},
                )
            )
            self._commit(session, 0, events)

            return ContractNegotiationResponse(
                request_id=request.request_id,
                session_id=session.session_id,
                status=NegotiationStatus.COUNTER,
                counter_terms=accepted_terms,
                reason="; ".join(rejected_reasons),
            )

        # All terms accepted — create contract
        contract = self._create_contract(session, accepted_terms, events)
        session.current_terms = accepted_terms
        session.contract = contract
        session.status = NegotiationStatus.ACCEPTED

        events.append(
            (
                ExchangeEventType.ACCEPTED,
                self.server_id,
                {"contract_id": contract.contract_id},
            )
        )
        self._commit(session, 0, events)

        return ContractNegotiationResponse(
            request_id=request.request_id,
            session_id=session.session_id,
            status=NegotiationStatus.ACCEPTED,
            contract=contract,
        )

    async def _continue_negotiation(
        self, request: ContractNegotiationRequest, version: int
    ) -> ContractNegotiationResponse:
        """Continue an existing negotiation session."""
        session = replace(self._sessions[request.session_id])
        events: list[_PendingEvent] = []

        if request.agent_id != session.agent_id:
            return ContractNegotiationResponse(
                request_id=request.request_id,
                session_id=session.session_id,
                status=NegotiationStatus.REJECTED,
                reason="Negotiation session belongs to a different agent",
            )

        # Acceptance is terminal for a negotiation session. Retrying the
        # request is idempotent and returns the original contract instead of
        # creating a weaker replacement contract from a new proposal.
        if session.status == NegotiationStatus.ACCEPTED:
            if session.contract is None:
                return ContractNegotiationResponse(
                    request_id=request.request_id,
                    session_id=session.session_id,
                    status=NegotiationStatus.REJECTED,
                    reason="Accepted negotiation session has no contract",
                )
            contract = self.get_contract(session.contract.contract_id)
            if contract is None:
                # The process that accepted stopped before storing it.
                contract = session.contract
                self._store_contract(contract)
            return ContractNegotiationResponse(
                request_id=request.request_id,
                session_id=session.session_id,
                status=NegotiationStatus.ACCEPTED,
                contract=contract,
            )

        if session.status == NegotiationStatus.REJECTED:
            return ContractNegotiationResponse(
                request_id=request.request_id,
                session_id=session.session_id,
                status=NegotiationStatus.REJECTED,
                reason="Negotiation session is already rejected",
            )

        # Check session timeout
        elapsed = datetime.now(UTC) - session.last_activity
        if elapsed > self.session_timeout:
            session.status = NegotiationStatus.REJECTED
            self._commit(session, version, events)
            return ContractNegotiationResponse(
                request_id=request.request_id,
                session_id=session.session_id,
                status=NegotiationStatus.REJECTED,
                reason="Negotiation session timed out",
            )

        # Check max rounds
        if session.round_count >= self.max_rounds:
            session.status = NegotiationStatus.REJECTED

            events.append(
                (
                    ExchangeEventType.REJECTED,
                    self.server_id,
                    {"reason": "max_rounds_exceeded"},
                )
            )
            self._commit(session, version, events)

            return ContractNegotiationResponse(
                request_id=request.request_id,
                session_id=session.session_id,
                status=NegotiationStatus.REJECTED,
                reason=f"Maximum negotiation rounds ({self.max_rounds}) exceeded",
            )

        session.last_activity = datetime.now(UTC)
        session.round_count += 1

        # Log the counter-proposal received
        events.append(
            (
                ExchangeEventType.COUNTER_RECEIVED,
                request.agent_id,
                {"round": session.round_count},
            )
        )

        # Re-apply server defaults on every round and retain any required term
        # already accepted into the session's current counter-proposal.
        all_terms = self._terms_for_round(
            request.proposed_terms,
            prior_terms=session.current_terms,
        )

        # Evaluate the new proposal
        accepted_terms, rejected_reasons = await self._evaluate_terms(
            all_terms, request.context
        )

        if rejected_reasons:
            session.current_terms = accepted_terms
            session.status = NegotiationStatus.COUNTER

            events.append(
                (
                    ExchangeEventType.COUNTER_SENT,
                    self.server_id,
                    {"reasons": rejected_reasons, "round": session.round_count},
                )
            )
            self._commit(session, version, events)

            return ContractNegotiationResponse(
                request_id=request.request_id,
                session_id=session.session_id,
                status=NegotiationStatus.COUNTER,
                counter_terms=accepted_terms,
                reason="; ".join(rejected_reasons),
            )

        # All accepted
        contract = self._create_contract(session, accepted_terms, events)
        session.current_terms = accepted_terms
        session.contract = contract
        session.status = NegotiationStatus.ACCEPTED

        events.append(
            (
                ExchangeEventType.ACCEPTED,
                self.server_id,
                {"contract_id": contract.contract_id},
            )
        )
        self._commit(session, version, events)

        return ContractNegotiationResponse(
            request_id=request.request_id,
            session_id=session.session_id,
            status=NegotiationStatus.ACCEPTED,
            contract=contract,
        )

    def _terms_for_round(
        self,
        proposed_terms: list[ContractTerm],
        *,
        prior_terms: list[ContractTerm] | None = None,
    ) -> list[ContractTerm]:
        """Build one round's terms with server and required terms preserved.

        Terms are de-duplicated by ``term_id``. Server defaults take priority,
        then required terms from the previous counter-proposal, then the
        agent's current proposal. This prevents a caller from replacing or
        dropping a mandatory term by reusing its identifier.
        """
        merged: list[ContractTerm] = []
        seen: set[str] = set()

        def append(term: ContractTerm) -> None:
            if term.term_id not in seen:
                seen.add(term.term_id)
                merged.append(term)

        for term in self.default_terms:
            append(term)
        for term in prior_terms or []:
            if term.required:
                append(term)
        for term in proposed_terms:
            append(term)
        return merged

    async def _evaluate_terms(
        self,
        terms: list[ContractTerm],
        context: dict[str, Any],
    ) -> tuple[list[ContractTerm], list[str]]:
        """Evaluate proposed terms using the configured evaluator.

        Returns (accepted_terms, rejection_reasons).
        If no evaluator is configured, all terms are accepted.
        """
        if self._term_evaluator is None:
            return terms, []

        try:
            result = self._term_evaluator(terms, context)
            if asyncio.iscoroutine(result):
                result = await result
            return result
        except Exception:
            logger.warning("Term evaluator failed", exc_info=True)
            return terms, []

    def _create_contract(
        self,
        session: NegotiationSession,
        terms: list[ContractTerm],
        events: list[_PendingEvent],
    ) -> Contract:
        """Create and optionally sign a contract.

        When an ``agent_registry`` is configured, the contract enters
        ``PENDING_COUNTERSIGN`` after the server signs — the agent must
        call :meth:`agent_sign_contract` to complete mutual authentication.
        Without an agent registry, the contract goes straight to ``ACTIVE``
        (backward-compatible behaviour).
        """
        # Determine initial status based on whether mutual signing is required
        needs_countersign = (
            self.crypto_handler is not None and self.agent_registry is not None
        )
        initial_status = (
            ContractStatus.PENDING_COUNTERSIGN
            if needs_countersign
            else ContractStatus.ACTIVE
        )

        contract = Contract(
            session_id=session.session_id,
            server_id=self.server_id,
            agent_id=session.agent_id,
            terms=terms,
            status=initial_status,
        )
        contract.set_default_expiry(self.contract_duration)

        # Sign if crypto handler available
        if self.crypto_handler is not None:
            contract_data = contract.to_dict()
            sig = self.crypto_handler.sign(contract_data, signer_id=self.server_id)
            contract.signatures[self.server_id] = sig.signature

            events.append(
                (
                    ExchangeEventType.CONTRACT_SIGNED,
                    self.server_id,
                    {
                        "contract_id": contract.contract_id,
                        "digest": compute_digest(contract_data),
                    },
                )
            )

        return contract

    async def agent_sign_contract(
        self,
        contract_id: str,
        agent_signature: SignatureInfo,
    ) -> tuple[bool, str]:
        """Accept an agent's countersignature on a pending contract.

        This completes the mutual authentication handshake.  The agent
        signs the same contract data that the server signed, and the
        broker verifies the signature using the agent's registered key.

        Args:
            contract_id: The contract to countersign.
            agent_signature: The agent's ``SignatureInfo``.

        Returns:
            ``(True, "")`` on success, ``(False, reason)`` on failure.
        """
        contract = self.get_contract(contract_id)
        if contract is None:
            return False, "Contract not found"

        if contract.status != ContractStatus.PENDING_COUNTERSIGN:
            return (
                False,
                f"Contract is not awaiting countersignature (status={contract.status.value})",
            )

        if self.agent_registry is None:
            return False, "Agent registry not configured"

        if self.crypto_handler is None:
            return False, "Crypto handler not configured"

        agent_id = contract.agent_id
        agent_key_entry = self.agent_registry.get_agent_key(agent_id)
        if agent_key_entry is None:
            return False, f"No registered key for agent {agent_id}"

        key_material, _algorithm = agent_key_entry

        # Verify the agent's signature against the contract data
        contract_data = contract.to_dict()
        valid = self.crypto_handler.verify_with_external_key(
            contract_data, agent_signature, key_material
        )
        if not valid:
            self.exchange_log.record(
                session_id=contract.session_id,
                event_type=ExchangeEventType.VERIFICATION_FAILED,
                actor_id=agent_id,
                data={
                    "contract_id": contract_id,
                    "reason": "Invalid agent signature",
                },
            )
            return False, "Invalid agent signature"

        # Store the agent's signature and activate the contract
        contract.signatures[agent_id] = agent_signature.signature
        contract.status = ContractStatus.ACTIVE

        if self._shared is not None:
            from fastmcp.server.security.storage.serialization import contract_to_dict

            # Conditional, so a revocation made meanwhile by another server
            # process is not overwritten with an active contract.
            if not self._shared.update_contract_if_status(
                self.broker_id,
                contract_id,
                ContractStatus.PENDING_COUNTERSIGN.value,
                contract_to_dict(contract),
            ):
                self.get_contract(contract_id)
                return False, "Contract is no longer awaiting countersignature"
        else:
            self._store_contract(contract)

        self.exchange_log.record(
            session_id=contract.session_id,
            event_type=ExchangeEventType.AGENT_SIGNED,
            actor_id=agent_id,
            data={
                "contract_id": contract_id,
                "digest": compute_digest(contract_data),
            },
        )

        logger.info(
            "Contract %s mutually signed by server %s and agent %s",
            contract_id,
            self.server_id,
            agent_id,
        )
        return True, ""

    def get_contract(self, contract_id: str) -> Contract | None:
        """Look up an active contract by ID."""
        if self._shared is not None:
            from fastmcp.server.security.storage.serialization import contract_from_dict

            data = self._shared.load_contract(self.broker_id, contract_id)
            if data is None:
                self._active_contracts.pop(contract_id, None)
            else:
                self._active_contracts[contract_id] = contract_from_dict(data)
        return self._active_contracts.get(contract_id)

    def get_session(self, session_id: str) -> NegotiationSession | None:
        """Look up a negotiation session."""
        self._refresh_session(session_id)
        return self._sessions.get(session_id)

    def get_active_contracts_for_agent(self, agent_id: str) -> list[Contract]:
        """Get all active (valid) contracts for a specific agent."""
        if self._shared is not None:
            from fastmcp.server.security.storage.serialization import contract_from_dict

            stored = self._shared.load_agent_contracts(self.broker_id, agent_id)
            for contract_id, contract in list(self._active_contracts.items()):
                if contract.agent_id == agent_id and contract_id not in stored:
                    del self._active_contracts[contract_id]
            for contract_id, data in stored.items():
                self._active_contracts[contract_id] = contract_from_dict(data)
        return [
            c
            for c in self._active_contracts.values()
            if c.agent_id == agent_id and c.is_valid()
        ]

    async def revoke_contract(self, contract_id: str, reason: str = "") -> bool:
        """Revoke an active contract.

        Returns True if revoked, False if contract not found.
        """
        contract = self.get_contract(contract_id)
        if contract is None:
            return False

        contract.status = ContractStatus.REVOKED

        self.exchange_log.record(
            session_id=contract.session_id,
            event_type=ExchangeEventType.CONTRACT_REVOKED,
            actor_id=self.server_id,
            data={"contract_id": contract_id, "reason": reason},
        )

        # Update persisted state
        if self._backend is not None:
            from fastmcp.server.security.storage.serialization import contract_to_dict

            self._backend.save_contract(
                self.broker_id, contract_id, contract_to_dict(contract)
            )

        return True

    @property
    def active_contract_count(self) -> int:
        """Number of currently valid contracts."""
        return sum(1 for c in self._active_contracts.values() if c.is_valid())

    @property
    def session_count(self) -> int:
        """Number of negotiation sessions."""
        return len(self._sessions)
