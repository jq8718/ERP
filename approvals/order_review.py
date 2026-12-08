from django.urls import reverse

from notifications.services import create_system_message
from system.models import AuditLog


def order_review_history(doc_type, order_id):
    labels = {
        "sales_order_confirm": "审核通过",
        "sales_order_return_for_revision": "驳回 / 退回修改",
        "purchase_order_approve": "审核通过",
        "purchase_order_reject": "驳回 / 退回修改",
    }
    logs = AuditLog.objects.filter(
        source_doc_type=doc_type, source_doc_id=order_id, action__in=labels
    ).select_related("operator").order_by("-created_at", "-pk")
    return [
        {"action": labels[log.action], "operator": log.operator, "created_at": log.created_at,
         "reason": log.after_snapshot.get("operation_reason", "审核通过")}
        for log in logs
    ]


def notify_order_rejected(order, doc_type, reason):
    number = order.sales_order_no if doc_type == "sales_order" else order.purchase_order_no
    route = "sales:sales_order_edit" if doc_type == "sales_order" else "purchase:purchase_order_edit"
    for receiver_id in {order.created_by_id, order.submitted_by_id, getattr(order, "purchase_owner_id", None)} - {None}:
        create_system_message(
            receiver_id=receiver_id, title=f"单据已驳回：{number}",
            content=f"驳回原因：{reason}。请修改单据后重新提交审核。",
            source_doc_type=doc_type, source_doc_id=order.pk, source_doc_no=number,
            action_url=reverse(route, args=[order.pk]), suggested_action="修改后重新提交审核",
        )
