from django.db import models
from rest_framework.permissions import BasePermission, SAFE_METHODS

# laundry model imports
from .models import GroupDetail


class GroupOrgBranchAssignMixin:
    """
    Handles automatic assignment of organization/branches
    for Group -> GroupDetail during create & update,
    including created_by and updated_by.
    """

    def assign_org_branch_on_create(self, group, validated_data):
        request = self.context.get("request")
        user = getattr(request, "user", None)

        # Get or create the GroupDetail for this group
        detail_data = validated_data.pop("detail", {})
        detail, created = GroupDetail.objects.get_or_create(group=group)

        # If request body does not already specify org/branches
        if not detail_data.get("organization") and not detail_data.get("branches"):
            if user and user.organization:
                detail.organization = user.organization
                detail.branches.clear()
            elif user and user.branches.exists():
                detail.organization = None
                detail.branches.set([user.branches.first()])
            else:
                detail.organization = None
                detail.branches.clear()
        else:
            # Respect request data
            if "organization" in detail_data:
                detail.organization = detail_data["organization"]
            if "branches" in detail_data:
                detail.branches.set(detail_data["branches"])

        for field, value in detail_data.items():
            if field not in ["organization", "branches"]:  # already handled above
                setattr(detail, field, value)

        # Audit fields
        if created or not detail.created_by:
            detail.created_by = user

        detail.updated_by = user

        detail.save()
        return group

    def assign_org_branch_on_update(self, group, validated_data):
        request = self.context.get("request")
        user = getattr(request, "user", None)

        detail_data = validated_data.pop("detail", {})
        detail, _ = GroupDetail.objects.get_or_create(group=group)

        if "organization" in detail_data:
            detail.organization = detail_data["organization"]
        elif not detail.organization and user and user.organization:
            detail.organization = user.organization

        if "branches" in detail_data:
            detail.branches.set(detail_data["branches"])
        elif not detail.branches.exists() and user and user.branches.exists():
            detail.branches.set([user.branches.first()])

        for field, value in detail_data.items():
            if field not in ["organization", "branches"]:  # already handled above
                setattr(detail, field, value)

        # Audit fields
        if not detail.created_by:
            detail.created_by = user  # fallback if missing
        detail.updated_by = user

        detail.save()
        return group


from django.db.models import Q


class GroupOrgBranchQuerysetMixin:
    """
    Restricts Group queryset based on user's organization/branches.

    Organization users:
        - Organization-level groups
        - Groups linked to the organization's branches

    Branch users:
        - Groups linked to their branches
        - Groups belonging to their parent organization

    Other users:
        - No groups
    """

    def get_queryset(self):
        user = self.request.user
        qs = super().get_queryset().select_related("detail")

        # Organization user
        if user.organization:
            return qs.filter(
                Q(detail__organization=user.organization)
                | Q(detail__branches__parent=user.organization)
            ).distinct()

        # Branch user
        branches = user.branches.all()

        if branches.exists():
            organization_ids = (
                branches.exclude(parent__isnull=True)
                .values_list("parent_id", flat=True)
            )

            return qs.filter(
                Q(detail__branches__in=branches)
                | Q(detail__organization_id__in=organization_ids)
            ).distinct()

        return qs.none()

class OrganizationGroupsReadOnlyForBranchUsers(BasePermission):
    """
    Branch users can view organization-level groups,
    but cannot modify or delete them.
    """

    message = "You cannot modify organization-level roles."

    def has_object_permission(self, request, view, obj):
        user = request.user

        # Organization users retain their existing permissions.
        if user.organization:
            return True

        # Only apply this restriction to branch users.
        if not user.branches.exists():
            return True

        # Viewing is allowed.
        if request.method in SAFE_METHODS:
            return True

        detail = getattr(obj, "detail", None)

        # Organization-level groups are read-only for branch users.
        if detail and detail.organization_id:
            return False

        # Branch-level groups retain their existing permissions.
        return True