from accounts.permissions import PermissionCode, user_has_any_permission


def can_review_order_type(user, doc_type):
    if not (
        getattr(user, "is_authenticated", False)
        and user.is_active
        and not user.is_deleted
        and user.status == user.AccountStatus.ACTIVE
    ):
        return False
    permission = {
        "sales_order": PermissionCode.SALES_APPROVE,
        "purchase_order": PermissionCode.PURCHASE_APPROVE,
    }.get(doc_type)
    return bool(permission) and user_has_any_permission(
        user, (permission, PermissionCode.ADMIN_PERMISSION_MANAGE)
    )


def can_review_order(user, order):
    doc_type = {"salesorder": "sales_order", "purchaseorder": "purchase_order"}.get(order._meta.model_name)
    return (
        can_review_order_type(user, doc_type)
        and order.created_by_id != user.id
        and getattr(order, "submitted_by_id", None) != user.id
        and getattr(order, "purchase_owner_id", None) != user.id
    )
