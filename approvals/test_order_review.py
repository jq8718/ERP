from decimal import Decimal
from tempfile import TemporaryDirectory

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import Permission, Role
from accounts.permissions import PermissionCode, ensure_default_permissions
from inventory.models import Inventory, InventoryBatch, WarehouseLocation
from masterdata.models import Customer, Material, Supplier
from notifications.models import SystemMessage
from purchase.models import PurchaseOrder, PurchaseOrderItem, PurchaseReceipt, PurchaseRequest, PurchaseRequestItem
from purchase.services import approve_purchase_order, confirm_purchase_receipt, create_purchase_order_from_request
from sales.models import SalesOrder, SalesOrderItem, SalesShipment
from sales.services import confirm_sales_order


class OrderReviewWorkflowTests(TestCase):
    def setUp(self):
        ensure_default_permissions()
        self.seller = self.user("seller", PermissionCode.SALES_PROCESS, PermissionCode.SALES_VIEW)
        self.buyer = self.user("buyer", PermissionCode.PURCHASE_PROCESS)
        self.sales_manager = self.user("sales-manager-test", PermissionCode.SALES_APPROVE)
        self.purchase_manager = self.user("purchase-manager-test", PermissionCode.PURCHASE_APPROVE)
        self.admin = self.user("permission-admin-test", PermissionCode.ADMIN_PERMISSION_MANAGE)
        self.customer = Customer.objects.create(customer_no="REVIEW-C", customer_name="审核客户", sales_owner=self.seller)
        self.supplier = Supplier.objects.create(supplier_no="REVIEW-S", supplier_name="审核供应商")
        self.finished = Material.objects.create(material_code="REVIEW-FG", material_name="审核成品", material_type="finished", sourcing_type="resale", base_unit="pcs")

    def user(self, username, *permissions):
        user = get_user_model().objects.create_user(username=username, password="test-password")
        self.grant(user, *permissions)
        return user

    def grant(self, user, *permissions):
        role, _ = Role.objects.get_or_create(role_code=f"test-{user.username}", defaults={"role_name": user.username})
        role.permissions.add(*Permission.objects.filter(permission_code__in=permissions))
        user.roles.add(role)

    def sales_order(self, **kwargs):
        order = SalesOrder.objects.create(
            sales_order_no=f"SO-REVIEW-{SalesOrder.objects.count() + 1}", customer=self.customer,
            order_date=timezone.localdate(), status=kwargs.pop("status", "pending_approval"),
            created_by=kwargs.pop("created_by", self.seller), submitted_by=kwargs.pop("submitted_by", self.seller), **kwargs,
        )
        SalesOrderItem.objects.create(sales_order=order, line_no=1, finished_material=self.finished, order_qty=2, unit_price=10, line_amount=20, line_status="pending_approval")
        return order

    def purchase_order(self, **kwargs):
        order = PurchaseOrder.objects.create(
            purchase_order_no=f"PO-REVIEW-{PurchaseOrder.objects.count() + 1}", supplier=self.supplier,
            order_date=timezone.localdate(), status=kwargs.pop("status", "pending_approval"),
            created_by=kwargs.pop("created_by", self.buyer), submitted_by=kwargs.pop("submitted_by", self.buyer), **kwargs,
        )
        PurchaseOrderItem.objects.create(purchase_order=order, line_no=1, material=self.finished, order_qty=2, unit_price=10, line_amount=20)
        return order

    def edit_payload(self, order, kind, action="submit"):
        item = order.items.get()
        data = {"order_date": timezone.localdate().isoformat(), "remark": "已按经理意见修改", "action": action,
                "items-TOTAL_FORMS": "1", "items-INITIAL_FORMS": "1", "items-MIN_NUM_FORMS": "0", "items-MAX_NUM_FORMS": "1000",
                "items-0-id": item.id, "items-0-order_qty": "3", "items-0-unit_price": "10"}
        if kind == "sales":
            data.update({"customer": self.customer.id, "items-0-sales_order": order.id, "items-0-finished_material": self.finished.id})
        else:
            data.update({"supplier": self.supplier.id, "items-0-purchase_order": order.id, "items-0-material": self.finished.id})
        return data

    def test_sales_reject_edit_resubmit_approve(self):
        order = self.sales_order()
        self.client.force_login(self.sales_manager)
        queue = self.client.get(reverse("approvals:order_review_list"))
        self.assertContains(queue, order.sales_order_no)
        self.assertContains(queue, "驳回")
        response = self.client.post(reverse("sales:sales_order_return_for_revision", args=[order.pk]), {"return_reason": "数量有误"})
        self.assertEqual(response.status_code, 302)
        order.refresh_from_db()
        self.assertEqual(order.status, "rejected")
        self.assertEqual(order.items.get().line_status, "draft")
        self.assertTrue(SystemMessage.objects.filter(receiver=self.seller, content__contains="数量有误").exists())
        self.client.force_login(self.seller)
        detail = self.client.get(reverse("sales:sales_order_detail", args=[order.pk]))
        self.assertContains(detail, "数量有误")
        self.assertTrue(detail.context["can_edit"])
        response = self.client.post(reverse("sales:sales_order_edit", args=[order.pk]), self.edit_payload(order, "sales"))
        self.assertEqual(response.status_code, 302, response.content.decode())
        order.refresh_from_db()
        self.assertEqual(order.status, "pending_approval")
        self.assertEqual(order.items.get().order_qty, Decimal("3"))
        self.assertEqual(order.items.get().line_status, "pending_approval")
        self.assertEqual(order.submitted_by, self.seller)
        self.client.force_login(self.admin)
        response = self.client.post(reverse("sales:sales_order_confirm", args=[order.pk]), {"current_password": "test-password"})
        self.assertEqual(response.status_code, 302)
        order.refresh_from_db()
        self.assertEqual(order.status, "confirmed")
        self.assertEqual(order.approved_by, self.admin)

    def test_purchase_reject_edit_resubmit_approve(self):
        order = self.purchase_order()
        self.client.force_login(self.purchase_manager)
        self.assertContains(self.client.get(reverse("approvals:order_review_list")), order.purchase_order_no)
        self.client.post(reverse("purchase:purchase_order_reject", args=[order.pk]), {"reject_reason": "规格需确认"})
        order.refresh_from_db()
        self.assertEqual(order.status, "rejected")
        self.client.force_login(self.buyer)
        self.assertContains(self.client.get(reverse("purchase:purchase_order_detail", args=[order.pk])), "规格需确认")
        response = self.client.post(reverse("purchase:purchase_order_edit", args=[order.pk]), self.edit_payload(order, "purchase"))
        self.assertEqual(response.status_code, 302, response.content.decode())
        order.refresh_from_db()
        self.assertEqual(order.status, "pending_approval")
        self.assertEqual(order.items.get().order_qty, Decimal("3"))
        self.client.force_login(self.admin)
        self.client.post(reverse("purchase:purchase_order_approve", args=[order.pk]), {"current_password": "test-password"})
        order.refresh_from_db()
        self.assertEqual(order.status, "approved")
        self.assertEqual(order.approved_by, self.admin)
        self.assertIsNotNone(order.approved_at)

    def test_process_permission_does_not_allow_review(self):
        sales = self.sales_order()
        purchase = self.purchase_order()
        for user, route, pk, data in (
            (self.seller, "sales:sales_order_confirm", sales.pk, {"current_password": "test-password"}),
            (self.seller, "sales:sales_order_return_for_revision", sales.pk, {"return_reason": "不能自审"}),
            (self.buyer, "purchase:purchase_order_approve", purchase.pk, {"current_password": "test-password"}),
            (self.buyer, "purchase:purchase_order_reject", purchase.pk, {"reject_reason": "不能自审"}),
        ):
            with self.subTest(route=route):
                self.client.force_login(user)
                self.assertEqual(self.client.post(reverse(route, args=[pk]), data).status_code, 403)
        self.assertFalse(confirm_sales_order(sales.pk, self.seller.pk).success)

    def test_admin_and_manager_cannot_review_their_own_orders(self):
        for user in (self.admin, self.sales_manager):
            with self.subTest(user=user.username):
                order = self.sales_order(created_by=user)
                self.assertFalse(confirm_sales_order(order.pk, user.pk).success)
                self.client.force_login(user)
                self.assertNotContains(self.client.get(reverse("approvals:order_review_list")), order.sales_order_no)
        self.client.force_login(self.admin)
        for kwargs in ({"created_by": self.admin}, {"submitted_by": self.admin}, {"purchase_owner": self.admin}):
            with self.subTest(kwargs=kwargs):
                order = self.purchase_order(**kwargs)
                response = self.client.post(reverse("purchase:purchase_order_approve", args=[order.pk]), {"current_password": "test-password"})
                self.assertEqual(response.status_code, 403)
                response = self.client.post(reverse("purchase:purchase_order_reject", args=[order.pk]), {"reject_reason": "不能自审"})
                self.assertEqual(response.status_code, 403)
                order.refresh_from_db()
                self.assertEqual(order.status, "pending_approval")

    def test_sales_submitter_cannot_review_another_creators_order(self):
        order = self.sales_order(submitted_by=self.admin)
        self.assertFalse(confirm_sales_order(order.pk, self.admin.pk).success)

    def test_review_queue_and_actions_respect_department(self):
        sales = self.sales_order()
        purchase = self.purchase_order()
        self.client.force_login(self.sales_manager)
        response = self.client.get(reverse("approvals:order_review_list"))
        self.assertContains(response, sales.sales_order_no)
        self.assertNotContains(response, purchase.purchase_order_no)
        self.assertEqual(self.client.post(reverse("purchase:purchase_order_reject", args=[purchase.pk]), {"reject_reason": "跨部门"}).status_code, 403)
        self.client.force_login(self.purchase_manager)
        response = self.client.get(reverse("approvals:order_review_list"))
        self.assertNotContains(response, sales.sales_order_no)
        self.assertContains(response, purchase.purchase_order_no)
        self.assertEqual(self.client.post(reverse("sales:sales_order_return_for_revision", args=[sales.pk]), {"return_reason": "跨部门"}).status_code, 403)

    def test_pending_documents_cannot_be_changed_directly(self):
        for user, order, kind in ((self.seller, self.sales_order(), "sales"), (self.buyer, self.purchase_order(), "purchase")):
            with self.subTest(kind=kind):
                self.client.force_login(user)
                self.client.post(reverse(f"{kind}:{'sales_order' if kind == 'sales' else 'purchase_order'}_edit", args=[order.pk]), self.edit_payload(order, kind))
                self.assertEqual(order.items.get().order_qty, Decimal("2"))

    def test_rejection_requires_a_reason(self):
        sales, purchase = self.sales_order(), self.purchase_order()
        self.client.force_login(self.admin)
        self.client.post(reverse("sales:sales_order_return_for_revision", args=[sales.pk]), {"return_reason": "  "})
        self.client.post(reverse("purchase:purchase_order_reject", args=[purchase.pk]), {"reject_reason": ""})
        for order in (sales, purchase):
            order.refresh_from_db()
            self.assertEqual(order.status, "pending_approval")

    def test_saved_draft_and_rejected_documents_can_be_submitted(self):
        for status in ("draft", "rejected"):
            for user, order, route in (
                (self.seller, self.sales_order(status=status), "sales:sales_order_submit"),
                (self.buyer, self.purchase_order(status=status), "purchase:purchase_order_submit"),
            ):
                with self.subTest(status=status, route=route):
                    self.client.force_login(user)
                    self.client.post(reverse(route, args=[order.pk]))
                    order.refresh_from_db()
                    self.assertEqual(order.status, "pending_approval")
                    self.assertEqual(order.submitted_by, user)

    def test_approved_purchase_can_be_returned_until_receipt_exists(self):
        self.client.force_login(self.admin)
        order = self.purchase_order(status="approved")
        self.client.post(reverse("purchase:purchase_order_reject", args=[order.pk]), {"reject_reason": "重新核价"})
        order.refresh_from_db()
        self.assertEqual(order.status, "rejected")
        order = self.purchase_order(status="approved")
        PurchaseReceipt.objects.create(purchase_receipt_no="REVIEW-R", purchase_order=order, supplier=self.supplier, receipt_date=timezone.localdate(), status="pending_receive")
        self.client.post(reverse("purchase:purchase_order_reject", args=[order.pk]), {"reject_reason": "已生成进货"})
        order.refresh_from_db()
        self.assertEqual(order.status, "approved")

    def test_purchase_from_request_requires_independent_review(self):
        request = PurchaseRequest.objects.create(purchase_request_no="REVIEW-REQ", requested_by=self.buyer)
        PurchaseRequestItem.objects.create(purchase_request=request, line_no=1, material=self.finished, request_qty=2)
        result = create_purchase_order_from_request(request.pk, self.supplier.pk, self.buyer.pk)
        self.assertTrue(result.success, result.message)
        order = PurchaseOrder.objects.get(pk=result.data["purchase_order_id"])
        self.assertEqual(order.status, "pending_approval")
        self.assertEqual(order.submitted_by, self.buyer)
        self.assertFalse(approve_purchase_order(order.pk, self.buyer.pk).success)
        self.assertTrue(approve_purchase_order(order.pk, self.purchase_manager.pk).success)

    def test_receipt_cannot_bypass_pending_purchase_review(self):
        order = self.purchase_order()
        receipt = PurchaseReceipt.objects.create(purchase_receipt_no="PENDING-RECEIPT", purchase_order=order, supplier=self.supplier, receipt_date=timezone.localdate(), status="pending_receive")
        result = confirm_purchase_receipt(receipt.pk, self.buyer.pk, "pending-purchase")
        self.assertFalse(result.success)
        self.assertEqual(InventoryBatch.objects.count(), 0)

    def test_delivery_note_has_company_heading(self):
        order = self.sales_order(status="confirmed")
        shipment = SalesShipment.objects.create(shipment_no="REVIEW-SHIP", sales_order=order, customer=self.customer, shipment_date=timezone.localdate())
        self.client.force_login(self.seller)
        self.assertContains(self.client.get(reverse("sales:sales_shipment_print", args=[shipment.pk])), "江苏华合瑞信息科技有限公司")


class FinishedInventoryAccessTests(TestCase):
    def setUp(self):
        ensure_default_permissions()
        self.user = get_user_model().objects.create_user(username="finished-stock-sales")
        role = Role.objects.create(role_code="finished-stock-sales", role_name="销售")
        role.permissions.add(Permission.objects.get(permission_code=PermissionCode.SALES_VIEW))
        self.user.roles.add(role)
        self.location = WarehouseLocation.objects.create(location_code="FG-LOC", location_name="成品区")
        self.finished = Material.objects.create(material_code="FG-ONLY", material_name="可见成品", material_type="finished", base_unit="pcs")
        for inventory_type in InventoryBatch.InventoryType.values:
            Inventory.objects.create(material=self.finished, location=self.location, inventory_type=inventory_type, qty=5)
        self.raw = Material.objects.create(material_code="RAW-SECRET", material_name="不可见原料", material_type="raw", base_unit="pcs")
        self.raw_stock = Inventory.objects.create(material=self.raw, location=self.location, inventory_type="available", qty=10)
        self.client.force_login(self.user)

    def test_sales_can_see_all_finished_stock_categories(self):
        response = self.client.get(reverse("inventory:finished_inventory_list"))
        self.assertContains(response, "FG-ONLY")
        self.assertNotContains(response, "RAW-SECRET")
        self.assertEqual(len(response.context["object_list"]), 4)
        self.assertNotContains(response, reverse("inventory:inventory_detail", args=[self.raw_stock.pk]))
        for inventory_type in InventoryBatch.InventoryType.values:
            filtered = self.client.get(reverse("inventory:finished_inventory_list"), {"inventory_type": inventory_type})
            self.assertEqual(len(filtered.context["object_list"]), 1)

    def test_sales_cannot_access_full_stock_or_raw_details(self):
        for route, args in (("inventory:inventory_list", []), ("inventory:inventory_export", []), ("inventory:inventory_detail", [self.raw_stock.pk]), ("inventory:inventory_batch_list", []), ("inventory:inventory_transaction_list", [])):
            with self.subTest(route=route):
                self.assertEqual(self.client.get(reverse(route, args=args)).status_code, 403)

    def test_finished_export_cannot_be_expanded_by_filters(self):
        with TemporaryDirectory() as media, override_settings(MEDIA_ROOT=media):
            response = self.client.get(reverse("inventory:finished_inventory_export"), {"material_type": "raw"})
            self.assertEqual(response.status_code, 200)
            content = b"".join(response.streaming_content).decode("utf-8-sig")
            response.close()
            self.assertIn("FG-ONLY", content)
            self.assertNotIn("RAW-SECRET", content)
            response = self.client.get(reverse("inventory:finished_inventory_export"), {"q": "RAW-SECRET"})
            content = b"".join(response.streaming_content).decode("utf-8-sig")
            response.close()
            self.assertNotIn("RAW-SECRET", content)
