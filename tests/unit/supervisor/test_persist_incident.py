"""_persist_incident must call SupervisorRepository.open_incident with its real signature."""

from __future__ import annotations

import logging
from unittest.mock import MagicMock

from src.brokers.base import BrokerInterface
from src.supervisor.supervisor import (
    InvariantResult,
    InvariantSeverity,
    Supervisor,
    SupervisorState,
)


class _RealSignatureRepo:
    """Same signature as SupervisorRepository.open_incident, no **kwargs."""

    def __init__(self) -> None:
        self.calls: list[dict[str, str]] = []

    async def open_incident(
        self,
        dedup_key: str,
        invariant_id: str,
        severity: str,
        message: str,
        remediation_hint: str = "",
    ) -> int:
        self.calls.append(
            dict(
                dedup_key=dedup_key,
                invariant_id=invariant_id,
                severity=severity,
                message=message,
                remediation_hint=remediation_hint,
            )
        )
        return 1


class _RaisingRepo:
    async def open_incident(self, *a: object, **k: object) -> int:
        raise RuntimeError("db down")


def _sup(repo: object) -> Supervisor:
    state = SupervisorState(
        current_equity=200_000.0,
        starting_capital=200_000.0,
        daily_loss_so_far=0.0,
        max_daily_loss=2_000.0,
        open_position_count=0,
        max_open_positions=5,
        broker_session_valid=True,
    )
    sup = Supervisor(broker=MagicMock(spec=BrokerInterface), state=state)
    sup._sv_repo = repo
    return sup


async def test_persist_incident_passes_repo_signature() -> None:
    repo = _RealSignatureRepo()
    sup = _sup(repo)
    result = InvariantResult(
        "INV_C2", InvariantSeverity.CRITICAL, "Floor breached", remediation_hint="halt"
    )
    await sup._persist_incident(result)
    assert repo.calls == [
        dict(
            dedup_key="INV_C2",
            invariant_id="INV_C2",
            severity="CRITICAL",
            message="Floor breached",
            remediation_hint="halt",
        )
    ]


async def test_persist_incident_empty_hint_defaults_to_empty_string() -> None:
    repo = _RealSignatureRepo()
    sup = _sup(repo)
    await sup._persist_incident(InvariantResult("INV_C2", InvariantSeverity.CRITICAL, "m"))
    assert repo.calls[0]["remediation_hint"] == ""


async def test_persist_incident_failure_logs_warning_not_debug(caplog) -> None:
    sup = _sup(_RaisingRepo())
    with caplog.at_level(logging.DEBUG, logger="src.supervisor"):
        await sup._persist_incident(InvariantResult("INV_C2", InvariantSeverity.CRITICAL, "m"))
    recs = [r for r in caplog.records if "persist_incident_failed" in r.getMessage()]
    assert recs and all(r.levelno == logging.WARNING for r in recs)
