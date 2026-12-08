from __future__ import annotations

from django.contrib.auth.mixins import UserPassesTestMixin
from django.core.exceptions import PermissionDenied
from django.shortcuts import redirect
from django.contrib import messages

from .models import Permission, Role, User


class PermissionCode:
    ADMIN_PERMISSION_MANAGE = "admin.permission_manage"
    SALES_VIEW = "sales.view"
    SALES_VIEW_ALL = "sales.view_all"
    SALES_PROCESS = "sales.process"
    SALES_APPROVE = "sales.approve"
    BOM_VIEW = "bom.view"
    BOM_PROCESS = "bom.process"
    PURCHASE_VIEW = "purchase.view"
    PURCHASE_PROCESS = "purchase.process"
    PURCHASE_APPROVE = "purchase.approve"
    INVENTORY_VIEW = "inventory.view"
    INVENTORY_PROCESS = "inventory.process"
    PRODUCTION_VIEW = "production.view"
    PRODUCTION_PROCESS = "production.process"
    FINANCE_VIEW_AMOUNT = "finance.view_amount"
    FINANCE_PAYMENT_PROCESS = "finance.payment_process"
    MASTERDATA_VIEW_CUSTOMER_CONTACT = "masterdata.view_customer_contact"
    MASTERDATA_VIEW_SUPPLIER_CONTACT = "masterdata.view_supplier_contact"
    ATTACHMENT_VIEW_SENSITIVE = "files.attachment_sensitive_view"
    ATTACHMENT_DELETE = "files.attachment_delete"


DEFAULT_PERMISSIONS = [
    (PermissionCode.ADMIN_PERMISSION_MANAGE, "权限与审批规则管理", Permission.PermissionType.ACTION),
    (PermissionCode.SALES_VIEW, "查看本人销售数据", Permission.PermissionType.MODULE),
    (PermissionCode.SALES_VIEW_ALL, "查看全部销售数据", Permission.PermissionType.DATA_SCOPE),
    (PermissionCode.SALES_PROCESS, "处理销售单据", Permission.PermissionType.ACTION),
    (PermissionCode.SALES_APPROVE, "审核销售订单", Permission.PermissionType.ACTION),
    (PermissionCode.BOM_VIEW, "查看 BOM", Permission.PermissionType.MODULE),
    (PermissionCode.BOM_PROCESS, "维护和启停 BOM", Permission.PermissionType.ACTION),
    (PermissionCode.PURCHASE_VIEW, "查看采购数据", Permission.PermissionType.MODULE),
    (PermissionCode.PURCHASE_PROCESS, "处理采购单据", Permission.PermissionType.ACTION),
    (PermissionCode.PURCHASE_APPROVE, "审核采购单", Permission.PermissionType.ACTION),
    (PermissionCode.INVENTORY_VIEW, "查看库存数据", Permission.PermissionType.MODULE),
    (PermissionCode.INVENTORY_PROCESS, "处理库存单据", Permission.PermissionType.ACTION),
    (PermissionCode.PRODUCTION_VIEW, "查看生产数据", Permission.PermissionType.MODULE),
    (PermissionCode.PRODUCTION_PROCESS, "处理生产单据", Permission.PermissionType.ACTION),
    (PermissionCode.FINANCE_VIEW_AMOUNT, "查看财务金额", Permission.PermissionType.FIELD),
    (PermissionCode.FINANCE_PAYMENT_PROCESS, "处理收付款和余额", Permission.PermissionType.ACTION),
    (PermissionCode.MASTERDATA_VIEW_CUSTOMER_CONTACT, "查看客户联系信息", Permission.PermissionType.FIELD),
    (PermissionCode.MASTERDATA_VIEW_SUPPLIER_CONTACT, "查看供应商联系信息", Permission.PermissionType.FIELD),
    (PermissionCode.ATTACHMENT_VIEW_SENSITIVE, "查看敏感附件", Permission.PermissionType.FIELD),
    (PermissionCode.ATTACHMENT_DELETE, "删除附件", Permission.PermissionType.ACTION),
]


def ensure_default_permissions() -> None:
    for code, name, permission_type in DEFAULT_PERMISSIONS:
        Permission.objects.get_or_create(
            permission_code=code,
            defaults={"permission_name": name, "permission_type": permission_type},
        )


def user_has_permission(user: User, permission_code: str) -> bool:
    if not getattr(user, "is_authenticated", False):
        return False
    if user.is_superuser:
        return True
    if not user.is_active or user.is_deleted or user.status != User.AccountStatus.ACTIVE:
        return False
    return Role.objects.filter(
        users=user,
        status=Role.RoleStatus.ACTIVE,
        permissions__permission_code=permission_code,
    ).exists()


def user_has_any_permission(user: User, permission_codes) -> bool:
    if isinstance(permission_codes, str):
        permission_codes = (permission_codes,)
    return any(user_has_permission(user, permission_code) for permission_code in permission_codes)


def can_view_amount(user: User) -> bool:
    return user_has_permission(user, PermissionCode.FINANCE_VIEW_AMOUNT)


def can_view_customer_contact(user: User, customer=None) -> bool:
    if not user_has_permission(user, PermissionCode.MASTERDATA_VIEW_CUSTOMER_CONTACT):
        return False
    if customer is None or user.is_superuser:
        return True
    return customer.created_by_id == user.id or (customer.created_by_id is None and customer.sales_owner_id == user.id)


def can_view_supplier_contact(user: User) -> bool:
    return user_has_permission(user, PermissionCode.MASTERDATA_VIEW_SUPPLIER_CONTACT)


def require_erp_permission(user: User, permission_code: str, message: str = "无权限执行此操作") -> None:
    if not user_has_permission(user, permission_code):
        raise PermissionDenied(message)


def require_any_erp_permission(user: User, permission_codes, message: str = "无权限访问此页面") -> None:
    if not user_has_any_permission(user, permission_codes):
        raise PermissionDenied(message)


class ErpPermissionRequiredMixin(UserPassesTestMixin):
    permission_required = ""
    permission_denied_message = "无权限执行此操作"

    def test_func(self):
        return user_has_any_permission(self.request.user, self.permission_required)

    def handle_no_permission(self):
        if not self.request.user.is_authenticated:
            return redirect("login")
        messages.error(self.request, self.permission_denied_message)
        raise PermissionDenied(self.permission_denied_message)
