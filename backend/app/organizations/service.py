import secrets
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.audit_usage.models import AuditLog
from app.core.config import Settings, get_settings
from app.core.scoping import OrganizationScope
from app.entitlements import service as entitlement_guards
from app.identity.models import User
from app.organizations.models import (
    Membership,
    MembershipInvitation,
    MembershipRole,
    Organization,
    PlatformStaff,
)
from app.spaces import enrollment
from app.spaces.models import SPACE_ROLE_MANAGER, Space, SpaceMember


class MembershipAlreadyExists(ValueError):
    pass


class InvitationNotAllowed(PermissionError):
    pass


class InvitationInvalid(ValueError):
    pass


class SelfHostGateClosed(PermissionError):
    """Self-host (ADR-0024) is invitation-only: no Organization/Membership outside an accepted invitation or staff."""


def require_self_host_gate(session: Session, user: User, settings: Settings, *, allow_pending_invitation: bool = True) -> None:
    """Service-level gate shared by every path that creates an Organization/Membership outside ``accept_invitation``.
    Cloud: no-op. Self-host: only an active platform admin, an account with an active membership, or an account
    with a current pending invitation (not accepted, revoked or expired) for its canonical e-mail may pass. An
    accepted invitation alone is not a standing grant: a removed member cannot create an organization.
    ``allow_pending_invitation=False`` (founding a new organization) ignores the pending invitation: it grants
    joining that organization, not creating another one."""
    if settings.deployment_mode != "self_host":
        return
    is_admin = session.scalar(select(PlatformStaff.id).where(
        PlatformStaff.user_id == user.id, PlatformStaff.is_active.is_(True), PlatformStaff.role == "admin").limit(1))
    if is_admin is not None:
        return
    is_member = session.scalar(select(Membership.id).where(
        Membership.user_id == user.id, Membership.is_active.is_(True)).limit(1))
    if is_member is not None:
        return
    if not allow_pending_invitation:
        raise SelfHostGateClosed("self-host instance is invitation-only")
    pending = session.scalar(select(MembershipInvitation.id).where(
        MembershipInvitation.email == _canonical_email(user.email), MembershipInvitation.accepted_at.is_(None),
        MembershipInvitation.revoked_at.is_(None), MembershipInvitation.expires_at > datetime.now(UTC)).limit(1))
    if pending is None:
        raise SelfHostGateClosed("self-host instance is invitation-only")


def _canonical_email(email: str) -> str:
    return email.strip().lower()


def _hash_token(token: str) -> str:
    return sha256(token.encode("utf-8")).hexdigest()


class OrganizationService:
    def __init__(self, session: Session):
        self.session = session

    def create_organization(
        self, *, name: str, owner_email: str, owner_user_id: UUID | None = None, account_type: str | None = None,
        settings: Settings | None = None,
    ) -> tuple[Organization, User, Membership]:
        """``account_type=None`` keeps the legacy shape (internal seeds); the API always passes an explicit type
        and gets a local trial of that type."""
        user = self.session.get(User, owner_user_id) if owner_user_id else self.session.scalar(
            select(User).where(User.email == owner_email)
        )
        if user is None:
            user = User(email=owner_email)
            self.session.add(user)
            self.session.flush()
        require_self_host_gate(self.session, user, settings or get_settings(), allow_pending_invitation=False)

        if account_type is not None:
            entitlement_guards.require_org_creation_quota(self.session, user.id, account_type)
        organization = Organization(name=name)
        if account_type is not None:
            organization.account_type = account_type
        self.session.add(organization)
        self.session.flush()
        if account_type is not None:
            entitlement_guards.start_trial(self.session, organization, user.id, settings or get_settings())
        geral = Space(
            organization_id=organization.id, name="Geral", name_key="geral", is_default=True,
            description="Espaço inicial — todos os membros e todas as pastas", created_by_user_id=user.id,
        )
        self.session.add(geral)
        self.session.flush()
        membership = Membership(
            organization_id=organization.id, user_id=user.id, role=MembershipRole.OWNER, is_active=True
        )
        self.session.add(membership)
        self.session.flush()
        self.session.add(SpaceMember(
            organization_id=organization.id, space_id=geral.id, user_id=user.id, role=SPACE_ROLE_MANAGER,
            added_by_user_id=user.id,
        ))
        self.session.flush()
        self._record_membership_audit(
            organization_id=organization.id,
            actor_user_id=user.id,
            membership=membership,
            action="membership.created",
        )
        return organization, user, membership

    def add_membership(
        self, *, scope: OrganizationScope, user_id: UUID, role: MembershipRole, actor_user_id: UUID | None = None,
        settings: Settings | None = None,
    ) -> Membership:
        gate_settings = settings or get_settings()
        if gate_settings.deployment_mode == "self_host":
            target = self.session.get(User, user_id)
            if target is None:
                raise SelfHostGateClosed("self-host instance is invitation-only")
            require_self_host_gate(self.session, target, gate_settings)
        entitlement_guards.require_seat_available(self.session, scope.organization_id, user_id=user_id)
        membership = Membership(organization_id=scope.organization_id, user_id=user_id, role=role, is_active=True)
        self.session.add(membership)
        try:
            self.session.flush()
        except IntegrityError as error:
            self.session.rollback()
            raise MembershipAlreadyExists("active membership already exists for this organization") from error
        enrollment.enroll_member(
            self.session, scope.organization_id, user_id, added_by_user_id=actor_user_id
        )
        self._record_membership_audit(
            organization_id=scope.organization_id,
            actor_user_id=actor_user_id or user_id,
            membership=membership,
            action="membership.created",
        )
        return membership

    def get_membership(self, *, scope: OrganizationScope, membership_id: UUID) -> Membership | None:
        return self.session.scalar(
            select(Membership).where(
                Membership.id == membership_id,
                Membership.organization_id == scope.organization_id,
            )
        )

    def organizations_for_user(self, *, user_id: UUID) -> list[tuple[Organization, Membership]]:
        return list(
            self.session.execute(
                select(Organization, Membership)
                .join(Membership, Membership.organization_id == Organization.id)
                .where(Membership.user_id == user_id, Membership.is_active.is_(True))
                .order_by(Organization.name)
            )
        )

    def members(self, *, scope: OrganizationScope, actor_user_id: UUID) -> list[tuple[Membership, User]]:
        self._require_owner(scope=scope, actor_user_id=actor_user_id)
        return list(
            self.session.execute(
                select(Membership, User)
                .join(User, User.id == Membership.user_id)
                .where(Membership.organization_id == scope.organization_id, Membership.is_active.is_(True))
                .order_by(User.email)
            )
        )

    def people(self, *, scope: OrganizationScope, actor_user_id: UUID) -> list[tuple[UUID, str]]:
        """Minimal (user_id, email) list for owner/admin or a manager of at least one live Space."""
        role = self.session.scalar(select(Membership.role).where(
            Membership.organization_id == scope.organization_id, Membership.user_id == actor_user_id,
            Membership.is_active.is_(True)))
        if role is None:
            raise InvitationNotAllowed("not a member of this organization")
        if role not in (MembershipRole.OWNER, MembershipRole.ADMIN) and self.session.scalar(
            select(SpaceMember.id).join(Space, Space.id == SpaceMember.space_id).where(
                SpaceMember.organization_id == scope.organization_id, SpaceMember.user_id == actor_user_id,
                SpaceMember.role == SPACE_ROLE_MANAGER, SpaceMember.removed_at.is_(None),
                Space.archived_at.is_(None)).limit(1)
        ) is None:
            raise InvitationNotAllowed("owner, admin or space manager required")
        return [
            (user_id, email) for user_id, email in self.session.execute(
                select(User.id, User.email).join(Membership, Membership.user_id == User.id).where(
                    Membership.organization_id == scope.organization_id, Membership.is_active.is_(True)
                ).order_by(User.email))
        ]

    def change_membership_role(
        self, *, scope: OrganizationScope, actor_user_id: UUID, membership_id: UUID, role: MembershipRole
    ) -> Membership:
        self._require_owner(scope=scope, actor_user_id=actor_user_id)
        membership = self.get_membership(scope=scope, membership_id=membership_id)
        if membership is None or not membership.is_active or membership.role == MembershipRole.OWNER or role == MembershipRole.OWNER:
            raise InvitationInvalid("membership is invalid")
        membership.role = role
        self._record_membership_audit(
            organization_id=scope.organization_id,
            actor_user_id=actor_user_id,
            membership=membership,
            action="membership.role_changed",
        )
        return membership

    def create_invitation(
        self, *, scope: OrganizationScope, actor_user_id: UUID, email: str, role: MembershipRole,
        space_ids: Sequence[UUID] | None = None,
    ) -> tuple[MembershipInvitation, str]:
        if role not in {MembershipRole.ADMIN, MembershipRole.MEMBER}:
            raise InvitationInvalid("only admin or member invitations are allowed")
        owner = self.session.scalar(
            select(Membership).where(
                Membership.organization_id == scope.organization_id,
                Membership.user_id == actor_user_id,
                Membership.is_active.is_(True),
                Membership.role == MembershipRole.OWNER,
            )
        )
        if owner is None:
            raise InvitationNotAllowed("only an owner can manage invitations")
        space_ids = list(dict.fromkeys(space_ids)) if space_ids else None
        if space_ids is not None and len(enrollment.valid_space_ids(self.session, scope.organization_id, space_ids)) != len(space_ids):
            raise InvitationInvalid("space not found")
        normalized_email = _canonical_email(email)
        entitlement_guards.require_can_invite(self.session, scope.organization_id, except_email=normalized_email)
        pending = self.session.scalar(
            select(MembershipInvitation).where(
                MembershipInvitation.organization_id == scope.organization_id,
                MembershipInvitation.email == normalized_email,
                MembershipInvitation.accepted_at.is_(None),
                MembershipInvitation.revoked_at.is_(None),
            )
        )
        if pending is not None:
            pending.revoked_at = datetime.now(UTC)
            # Flush the replacement state before inserting. This keeps the
            # pending-invitation uniqueness invariant valid on PostgreSQL and
            # on dialects used by isolated service tests.
            self.session.flush()
        raw_token = secrets.token_urlsafe(32)
        invitation = MembershipInvitation(
            organization_id=scope.organization_id,
            email=normalized_email,
            role=role,
            token_hash=_hash_token(raw_token),
            invited_by_user_id=actor_user_id,
            expires_at=datetime.now(UTC) + timedelta(days=7),
            space_ids=[str(item) for item in space_ids] if space_ids else None,
        )
        self.session.add(invitation)
        self.session.flush()
        self._record_invitation_audit(
            organization_id=scope.organization_id,
            actor_user_id=actor_user_id,
            invitation=invitation,
            action="invitation.created",
        )
        return invitation, raw_token

    def accept_invitation(self, *, raw_token: str, user: User) -> Membership:
        invitation = self.session.scalar(
            select(MembershipInvitation).where(
                MembershipInvitation.token_hash == _hash_token(raw_token),
                MembershipInvitation.accepted_at.is_(None),
                MembershipInvitation.revoked_at.is_(None),
                MembershipInvitation.expires_at > datetime.now(UTC),
            )
        )
        if invitation is None or invitation.email != _canonical_email(user.email):
            raise InvitationInvalid("invitation is invalid")
        entitlement_guards.require_seat_available(self.session, invitation.organization_id, user_id=user.id)
        membership = Membership(
            organization_id=invitation.organization_id,
            user_id=user.id,
            role=invitation.role,
            is_active=True,
        )
        self.session.add(membership)
        try:
            self.session.flush()
        except IntegrityError as error:
            self.session.rollback()
            raise InvitationInvalid("invitation is invalid") from error
        invitation.accepted_at = datetime.now(UTC)
        joined = enrollment.enroll_member(
            self.session, invitation.organization_id, user.id,
            [UUID(item) for item in invitation.space_ids] if invitation.space_ids else None,
            added_by_user_id=invitation.invited_by_user_id,
        )
        if not joined and invitation.space_ids:
            # Every chosen Space was archived after the invitation: never leave the person with no Space.
            enrollment.enroll_member(
                self.session, invitation.organization_id, user.id, added_by_user_id=invitation.invited_by_user_id
            )
        self._record_invitation_audit(
            organization_id=invitation.organization_id,
            actor_user_id=user.id,
            invitation=invitation,
            action="invitation.accepted",
        )
        return membership

    def revoke_invitation(
        self, *, scope: OrganizationScope, actor_user_id: UUID, invitation_id: UUID
    ) -> str:
        self._require_owner(scope=scope, actor_user_id=actor_user_id)
        invitation = self.session.scalar(
            select(MembershipInvitation).where(
                MembershipInvitation.id == invitation_id,
                MembershipInvitation.organization_id == scope.organization_id,
                MembershipInvitation.accepted_at.is_(None),
                MembershipInvitation.revoked_at.is_(None),
            )
        )
        if invitation is None:
            raise InvitationInvalid("invitation is invalid")
        invitation.revoked_at = datetime.now(UTC)
        self._record_invitation_audit(
            organization_id=scope.organization_id,
            actor_user_id=actor_user_id,
            invitation=invitation,
            action="invitation.revoked",
        )
        return invitation.email

    def accounts_without_membership(self, *, email: str) -> list[UUID]:
        """Users with this canonical e-mail and no active Membership (their only reason to exist was an invitation)."""
        has_membership = select(Membership.id).where(Membership.user_id == User.id, Membership.is_active.is_(True)).exists()
        is_staff = select(PlatformStaff.id).where(PlatformStaff.user_id == User.id, PlatformStaff.is_active.is_(True)).exists()
        other_invite = self.session.scalar(select(MembershipInvitation.id).where(
            MembershipInvitation.email == _canonical_email(email), MembershipInvitation.accepted_at.is_(None),
            MembershipInvitation.revoked_at.is_(None), MembershipInvitation.expires_at > datetime.now(UTC)).limit(1))
        if other_invite is not None:  # another live invitation keeps the account's reason to exist
            return []
        return list(self.session.scalars(select(User.id).where(
            func.lower(func.trim(User.email)) == _canonical_email(email), ~has_membership, ~is_staff)))

    def deactivate_membership(
        self, *, scope: OrganizationScope, actor_user_id: UUID, membership_id: UUID
    ) -> Membership:
        self._require_owner(scope=scope, actor_user_id=actor_user_id)
        membership = self.session.scalar(
            select(Membership).where(
                Membership.id == membership_id,
                Membership.organization_id == scope.organization_id,
                Membership.is_active.is_(True),
            )
        )
        if membership is None or membership.role == MembershipRole.OWNER:
            raise InvitationInvalid("membership is invalid")
        membership.is_active = False
        membership.deactivated_at = datetime.now(UTC)
        enrollment.deactivate_member(self.session, scope.organization_id, membership.user_id, actor_user_id)
        self._record_membership_audit(
            organization_id=scope.organization_id,
            actor_user_id=actor_user_id,
            membership=membership,
            action="membership.deactivated",
        )
        return membership

    def _require_owner(self, *, scope: OrganizationScope, actor_user_id: UUID) -> None:
        owner = self.session.scalar(
            select(Membership).where(
                Membership.organization_id == scope.organization_id,
                Membership.user_id == actor_user_id,
                Membership.is_active.is_(True),
                Membership.role == MembershipRole.OWNER,
            )
        )
        if owner is None:
            raise InvitationNotAllowed("only an owner can manage invitations")

    def _record_membership_audit(
        self, *, organization_id: UUID, actor_user_id: UUID, membership: Membership, action: str
    ) -> AuditLog:
        audit_log = AuditLog(
            organization_id=organization_id,
            actor_user_id=actor_user_id,
            action=action,
            target_type="membership",
            target_id=membership.id,
        )
        self.session.add(audit_log)
        self.session.flush()
        return audit_log

    def _record_invitation_audit(
        self, *, organization_id: UUID, actor_user_id: UUID, invitation: MembershipInvitation, action: str
    ) -> AuditLog:
        audit_log = AuditLog(
            organization_id=organization_id,
            actor_user_id=actor_user_id,
            action=action,
            target_type="membership_invitation",
            target_id=invitation.id,
        )
        self.session.add(audit_log)
        self.session.flush()
        return audit_log
