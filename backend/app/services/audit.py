from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.audit_log import AuditActorType, AuditLog, AuditOutcome
from app.models.organization_member import OrganizationMember


def record_member_action(
    db: AsyncSession,
    membership: OrganizationMember,
    action: str,
    details: dict[str, Any] | None = None,
    outcome: AuditOutcome = AuditOutcome.SUCCESS,
) -> None:
    """Add an audit log entry for an action by an organization member; committed with the caller's transaction."""
    db.add(
        AuditLog(
            organization_id=membership.organization_id,
            actor_type=AuditActorType.USER,
            actor_user_id=membership.user_id,
            action=action,
            details=details,
            outcome=outcome,
        )
    )
