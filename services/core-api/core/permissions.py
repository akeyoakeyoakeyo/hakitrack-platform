from rest_framework.permissions import BasePermission

from .models import StaffRole


def role_of(user) -> str | None:
    profile = getattr(user, "staff_profile", None)
    return profile.role if profile else None


def has_role(*roles: str):
    """DRF permission factory. Superusers pass (SC-16 needs them); everyone else needs a listed role."""

    class _HasRole(BasePermission):
        message = f"Requires one of: {', '.join(roles)}."

        def has_permission(self, request, view):
            user = request.user
            return bool(user and user.is_authenticated and (user.is_superuser or role_of(user) in roles))

    _HasRole.__name__ = "HasRole_" + "_".join(roles)
    return _HasRole


IsClerk = has_role(StaffRole.CLERK, StaffRole.ADMIN)
IsCounsel = has_role(StaffRole.STATE_COUNSEL, StaffRole.HEAD_OF_SECTION)
IsAnalyst = has_role(StaffRole.ADMIN, StaffRole.HEAD_OF_SECTION)
IsStaffAny = has_role(*StaffRole.values)
