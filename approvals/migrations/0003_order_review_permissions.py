from django.db import migrations


def seed_permissions(apps, schema_editor):
    Permission = apps.get_model("accounts", "Permission")
    Role = apps.get_model("accounts", "Role")
    using = schema_editor.connection.alias
    for code, name, role_code, role_name, aliases in (
        ("sales.approve", "审核销售订单", "sales-manager", "销售经理", ("销售主管", "销售经理", "sales_manager", "sales-manager")),
        ("purchase.approve", "审核采购单", "purchase-manager", "采购经理", ("采购主管", "采购经理", "purchase_manager", "purchase-manager")),
    ):
        permission, _ = Permission.objects.using(using).get_or_create(
            permission_code=code, defaults={"permission_name": name, "permission_type": "action"},
        )
        role, _ = Role.objects.using(using).get_or_create(role_code=role_code, defaults={"role_name": role_name})
        role.permissions.add(permission)
        view_codes = ("sales.view", "sales.view_all") if code == "sales.approve" else ("purchase.view",)
        for view_code in view_codes:
            view = Permission.objects.using(using).filter(permission_code=view_code).first()
            if view:
                role.permissions.add(view)
        for existing in Role.objects.using(using).all():
            if existing.role_name in aliases or existing.role_code in aliases:
                existing.permissions.add(permission)


class Migration(migrations.Migration):
    dependencies = [("accounts", "0011_seed_module_view_permissions"), ("approvals", "0002_approval_return_to_approver")]
    operations = [migrations.RunPython(seed_permissions, migrations.RunPython.noop)]
