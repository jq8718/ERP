import csv
from decimal import Decimal
from io import StringIO

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import F, Q, Sum
from django.http import HttpResponse, JsonResponse
from django.utils import timezone
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views import View
from django.views.generic import DetailView, TemplateView
from django.views.generic.edit import CreateView

from accounts.permissions import PermissionCode, can_view_amount, can_view_customer_contact, require_any_erp_permission, require_erp_permission, user_has_permission
from approvals.order_permissions import can_review_order, can_review_order_type
from approvals.order_review import notify_order_rejected, order_review_history
from files.services import csv_upload_validation_error, export_queryset_to_csv, record_print_log, uploaded_csv_text_file
from files.view_helpers import build_attachment_panel, export_file_response
from inventory.models import InventoryBatch
from masterdata.models import Customer, CustomerAddress, Material, SettlementMethod
from system.date_utils import parse_user_date
from system.services import next_document_no, record_audit_log_from_request
from system.view_helpers import ErpListView, optional_post_reason, require_post_reason, require_second_verify

from .forms import (
    CustomerReturnForm,
    CustomerReturnItemFormSet,
    customer_return_sales_item_label,
    customer_returnable_qty,
    sample_loan_batch_label,
    SampleLoanForm,
    SampleLoanItemFormSet,
    SampleLoanReturnForm,
    SampleLoanReturnItemFormSet,
    SalesShipmentForm,
    SalesShipmentItemFormSet,
    SalesOrderForm,
    SalesOrderItemFormSet,
    recalculate_customer_return_total,
    recalculate_sales_order_total,
)
from .import_services import (
    CUSTOMER_RETURN_IMPORT_TEMPLATE_ROWS,
    SALES_ORDER_IMPORT_TEMPLATE_ROWS,
    SALES_SHIPMENT_IMPORT_TEMPLATE_ROWS,
    SAMPLE_LOAN_IMPORT_TEMPLATE_ROWS,
    import_customer_returns_from_csv,
    import_sample_loans_from_csv,
    import_sales_orders_from_csv,
    import_sales_shipments_from_csv,
)
from .models import (
    CustomerReturn,
    CustomerReturnItem,
    SalesOrder,
    SalesOrderItem,
    SalesShipment,
    SalesShipmentItem,
    SampleLoan,
    SampleLoanItem,
    SampleLoanReturn,
    SampleLoanReturnItem,
    ShortageAlert,
)
from .services import (
    confirm_customer_return_receipt,
    confirm_sales_order,
    confirm_sales_shipment,
    confirm_sample_loan_out,
    confirm_sample_return,
    convert_sample_loan_item_to_sales_order,
    recheck_sales_order_inventory,
)


class SalesOrderListView(ErpListView):
    model = SalesOrder
    page_title = "销售订单"
    view_permission_required = (PermissionCode.SALES_VIEW, PermissionCode.SALES_PROCESS, PermissionCode.SALES_VIEW_ALL, PermissionCode.SALES_APPROVE, PermissionCode.ADMIN_PERMISSION_MANAGE)
    permission_denied_message = "缺少销售数据查看权限"
    create_url_name = "sales:sales_order_create"
    create_permission_required = PermissionCode.SALES_PROCESS
    detail_url_name = "sales:sales_order_detail"
    columns = (
        ("订单号", "sales_order_no"),
        ("客户", "customer.customer_name"),
        ("订单日期", "order_date"),
        ("交期", "delivery_date"),
        ("状态", "get_status_display"),
        ("金额", "total_amount"),
    )
    sensitive_columns = ("total_amount",)
    ordering = ["-created_at"]
    page_actions = (
        ("导出CSV", "sales:sales_order_export", ""),
        ("下载导入模板", "sales:sales_order_import_template", ""),
        ("导入CSV", "sales:sales_order_import", "primary"),
    )
    page_action_permissions = {
        "sales:sales_order_import_template": PermissionCode.SALES_PROCESS,
        "sales:sales_order_import": PermissionCode.SALES_PROCESS,
    }
    search_fields = ("sales_order_no", "customer__customer_name")
    status_filter_field = "status"
    field_filters = (
        {"label": "订单号", "param": "sales_order_no", "field": "sales_order_no", "placeholder": "销售订单号"},
        {"label": "客户", "param": "customer_name", "field": "customer__customer_name", "placeholder": "客户名称"},
        {"label": "客户合同号", "param": "customer_contract_no", "field": "customer_contract_no", "placeholder": "客户合同号"},
        {
            "label": "结算方式",
            "param": "settlement_method",
            "field": "settlement_method",
            "lookup": "exact",
            "type": "select",
            "choices": SettlementMethod.choices,
        },
        {"label": "物料编码", "param": "material_code", "field": "items__finished_material__material_code", "placeholder": "成品物料编码", "distinct": True},
        {"label": "物料名称", "param": "material_name", "field": "items__finished_material__material_name", "placeholder": "成品物料名称", "distinct": True},
        {"label": "型号", "param": "material_spec", "field": "items__finished_material__spec", "placeholder": "成品型号", "distinct": True},
    )
    sortable_fields = {
        "sales_order_no": "sales_order_no",
        "customer.customer_name": "customer__customer_name",
        "order_date": "order_date",
        "delivery_date": "delivery_date",
        "get_status_display": "status",
        "total_amount": "total_amount",
    }

    def get_queryset(self):
        return _filter_sales_order_queryset_for_user(super().get_queryset(), self.request.user).select_related("customer")

    def get_scope_filter_options(self):
        can_process = _can_process_sales(self.request.user)
        if _can_view_all_sales(self.request.user) or can_view_amount(self.request.user):
            options = [
                {"value": "todo", "label": "待处理", "default": can_process},
                {"value": "all", "label": "全部", "default": not can_process},
                {"value": "mine", "label": "我的"},
                {"value": "unassigned", "label": "未分配"},
            ]
            return tuple(options)
        return (
            {"value": "todo", "label": "待处理", "default": can_process},
            {"value": "mine", "label": "我的", "default": not can_process},
        )

    def apply_scope_filter(self, queryset, scope_value: str):
        if scope_value == "todo":
            return queryset.filter(
                status__in=[
                    SalesOrder.Status.DRAFT,
                    SalesOrder.Status.PENDING_APPROVAL,
                    SalesOrder.Status.REJECTED,
                    SalesOrder.Status.PENDING_BOM,
                    SalesOrder.Status.CONFIRMED,
                    SalesOrder.Status.IN_PRODUCTION,
                ]
            )
        if scope_value == "mine":
            return queryset.filter(Q(customer__sales_owner=self.request.user) | Q(created_by=self.request.user)).distinct()
        if scope_value == "unassigned" and (_can_view_all_sales(self.request.user) or can_view_amount(self.request.user)):
            return queryset.filter(customer__sales_owner__isnull=True)
        return queryset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["mask_sensitive_columns"] = not can_view_amount(self.request.user)
        return context


class SalesCsvExportView(LoginRequiredMixin, View):
    module = ""
    list_view_class = None
    ordering = ()
    select_related = ()
    view_permission_required = (PermissionCode.SALES_VIEW, PermissionCode.SALES_PROCESS, PermissionCode.SALES_VIEW_ALL)
    permission_denied_message = "缺少销售数据查看权限"

    def dispatch(self, request, *args, **kwargs):
        required_permissions = getattr(self.list_view_class, "view_permission_required", self.view_permission_required)
        if request.user.is_authenticated:
            require_any_erp_permission(request.user, required_permissions, self.permission_denied_message)
        return super().dispatch(request, *args, **kwargs)

    def get_queryset(self):
        list_view = self.list_view_class()
        list_view.request = self.request
        queryset = self.list_view_class.model.objects.all()
        queryset = list_view.apply_search(queryset)
        queryset = list_view.apply_status_filter(queryset)
        queryset = list_view.apply_extra_filters(queryset)
        queryset = list_view.apply_field_filters(queryset)
        if self.select_related:
            queryset = queryset.select_related(*self.select_related)
        queryset = self.apply_scope(queryset)
        queryset = queryset.order_by(*self.get_ordering(list_view))
        return queryset

    def get_ordering(self, list_view):
        return list_view.current_ordering() or self.ordering

    def apply_scope(self, queryset):
        return queryset

    def get_mask_fields(self):
        if can_view_amount(self.request.user):
            return ()
        return self.list_view_class.sensitive_columns

    def get(self, request):
        result = export_queryset_to_csv(
            self.module,
            self.get_queryset(),
            self.list_view_class.columns,
            request.user.id,
            filter_json={"ordering": ",".join(self.get_ordering(self._list_view_for_request())), "query": request.GET.dict()},
            mask_fields=self.get_mask_fields(),
        )
        return export_file_response(result)

    def _list_view_for_request(self):
        list_view = self.list_view_class()
        list_view.request = self.request
        return list_view


class SalesOrderExportView(SalesCsvExportView):
    module = "sales_orders"
    list_view_class = SalesOrderListView
    ordering = ("-created_at",)
    select_related = ("customer",)

    def apply_scope(self, queryset):
        list_view = self.list_view_class()
        list_view.request = self.request
        queryset = list_view.apply_scope_filter(queryset, list_view.current_scope_filter_value())
        return _filter_sales_order_queryset_for_user(queryset, self.request.user)


class SalesOrderImportTemplateView(LoginRequiredMixin, View):
    def get(self, request):
        require_erp_permission(request.user, PermissionCode.SALES_PROCESS, "缺少销售单据处理权限")
        output = StringIO()
        writer = csv.writer(output)
        writer.writerows(SALES_ORDER_IMPORT_TEMPLATE_ROWS)
        response = HttpResponse("\ufeff" + output.getvalue(), content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = 'attachment; filename="sales_order_import_template.csv"'
        return response


class SalesOrderImportView(LoginRequiredMixin, TemplateView):
    template_name = "masterdata/csv_import.html"

    def dispatch(self, request, *args, **kwargs):
        require_erp_permission(request.user, PermissionCode.SALES_PROCESS, "缺少销售单据处理权限")
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["page_title"] = "导入销售订单"
        context["list_url_name"] = "sales:sales_order_list"
        context["template_url_name"] = "sales:sales_order_import_template"
        return context

    def post(self, request):
        upload = request.FILES.get("import_file")
        validation_error = csv_upload_validation_error(upload)
        if validation_error:
            messages.error(request, validation_error)
            return redirect("sales:sales_order_import")
        text_file = uploaded_csv_text_file(upload)
        result = import_sales_orders_from_csv(text_file, request.user.id, can_import_amount=can_view_amount(request.user))
        if result.success:
            messages.success(request, f"{result.message}，成功 {result.data['success_count']} 张")
            return redirect("sales:sales_order_list")
        return self.render_to_response(
            self.get_context_data(
                errors=result.data.get("errors", []),
                import_job_id=result.data.get("import_job_id"),
            )
        )


class CustomerAddressOptionsView(LoginRequiredMixin, View):
    def get(self, request):
        customer_id = request.GET.get("customer")
        if not customer_id:
            return JsonResponse({"addresses": []})
        customer = _filter_customer_queryset_for_user(Customer.objects.all(), request.user).filter(pk=customer_id).first()
        if not customer:
            return JsonResponse({"addresses": []})
        addresses = (
            CustomerAddress.objects.filter(
                customer_id=customer_id,
                customer__status="active",
                address_type=CustomerAddress.AddressType.SHIPPING,
                status=CustomerAddress.AddressStatus.ACTIVE,
            )
            .order_by("-is_default", "id")
        )
        show_contact = can_view_customer_contact(request.user, customer)
        return JsonResponse({"addresses": [_customer_address_payload(address, show_contact) for address in addresses]})


class SalesOrderCreateView(LoginRequiredMixin, CreateView):
    model = SalesOrder
    form_class = SalesOrderForm
    template_name = "sales/sales_order_form.html"

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated:
            require_erp_permission(request.user, PermissionCode.SALES_PROCESS, "缺少销售单据处理权限")
        return super().dispatch(request, *args, **kwargs)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["customer_queryset"] = _filter_customer_queryset_for_user(Customer.objects.all(), self.request.user)
        kwargs["contact_customer_queryset"] = _contact_customer_queryset_for_user(self.request.user)
        kwargs["show_customer_contact"] = can_view_customer_contact(self.request.user)
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["page_title"] = "新建销售订单"
        context["can_view_amount"] = can_view_amount(self.request.user)
        context["can_submit_for_approval"] = _can_process_sales(self.request.user)
        if self.request.POST:
            context["item_formset"] = SalesOrderItemFormSet(
                self.request.POST,
                instance=self.object,
                can_edit_amount=context["can_view_amount"],
            )
        else:
            context["item_formset"] = SalesOrderItemFormSet(instance=self.object, can_edit_amount=context["can_view_amount"])
        return context

    def form_valid(self, form):
        context = self.get_context_data(form=form)
        item_formset = context["item_formset"]
        submit_for_approval = self.request.POST.get("action") == "submit"
        if submit_for_approval:
            require_erp_permission(self.request.user, PermissionCode.SALES_PROCESS, "缺少销售单据处理权限")
        if not item_formset.is_valid():
            return self.form_invalid(form)

        with transaction.atomic():
            self.object = form.save(commit=False, user=self.request.user)
            self.object.status = SalesOrder.Status.PENDING_APPROVAL if submit_for_approval else SalesOrder.Status.DRAFT
            if submit_for_approval:
                self.object.submitted_by = self.request.user
            self.object.save()
            item_formset.instance = self.object
            item_formset.save()
            recalculate_sales_order_total(self.object)
            if submit_for_approval:
                self.object.items.update(line_status=SalesOrderItem.LineStatus.PENDING_APPROVAL)

        messages.success(self.request, "销售订单已保存")
        return redirect(self.get_success_url())

    def get_success_url(self):
        return reverse("sales:sales_order_detail", kwargs={"pk": self.object.pk})


class SalesOrderUpdateView(LoginRequiredMixin, View):
    editable_statuses = [SalesOrder.Status.DRAFT, SalesOrder.Status.REJECTED]

    def get(self, request, pk):
        require_erp_permission(request.user, PermissionCode.SALES_PROCESS, "缺少销售单据处理权限")
        order = self._get_order(request, pk)
        if not order:
            return redirect("sales:sales_order_list")
        if order.status not in self.editable_statuses:
            messages.error(request, "只有草稿或已驳回销售订单可以编辑")
            return redirect("sales:sales_order_detail", pk=pk)
        form = SalesOrderForm(
            instance=order, customer_queryset=_filter_customer_queryset_for_user(Customer.objects.all(), request.user),
            contact_customer_queryset=_contact_customer_queryset_for_user(request.user),
            show_customer_contact=can_view_customer_contact(request.user),
        )
        item_formset = SalesOrderItemFormSet(instance=order, can_edit_amount=can_view_amount(request.user))
        return self._render(request, order, form, item_formset)

    def post(self, request, pk):
        require_erp_permission(request.user, PermissionCode.SALES_PROCESS, "缺少销售单据处理权限")
        order = self._get_order(request, pk)
        if not order:
            return redirect("sales:sales_order_list")
        if order.status not in self.editable_statuses:
            messages.error(request, "只有草稿或已驳回销售订单可以编辑")
            return redirect("sales:sales_order_detail", pk=pk)
        before_snapshot = _sales_order_snapshot(order)
        form = SalesOrderForm(
            request.POST, instance=order, customer_queryset=_filter_customer_queryset_for_user(Customer.objects.all(), request.user),
            contact_customer_queryset=_contact_customer_queryset_for_user(request.user),
            show_customer_contact=can_view_customer_contact(request.user),
        )
        item_formset = SalesOrderItemFormSet(
            request.POST,
            instance=order,
            can_edit_amount=can_view_amount(request.user),
        )
        submit_for_approval = request.POST.get("action") == "submit"
        if not form.is_valid() or not item_formset.is_valid():
            return self._render(request, order, form, item_formset)

        with transaction.atomic():
            locked_order = SalesOrder.objects.select_for_update().get(pk=pk)
            if locked_order.status not in self.editable_statuses:
                messages.error(request, "只有草稿或已驳回销售订单可以编辑")
                return redirect("sales:sales_order_detail", pk=pk)
            order = form.save(commit=False, user=request.user)
            order.status = SalesOrder.Status.PENDING_APPROVAL if submit_for_approval else SalesOrder.Status.DRAFT
            if submit_for_approval:
                order.submitted_by = request.user
            order.version += 1
            order.save()
            item_formset.instance = order
            item_formset.save()
            recalculate_sales_order_total(order)
            order.items.update(line_status=SalesOrderItem.LineStatus.PENDING_APPROVAL if submit_for_approval else SalesOrderItem.LineStatus.DRAFT)
            operation_reason = optional_post_reason(request, default="页面编辑销售订单")
            after_snapshot = {**_sales_order_snapshot(order), "operation_reason": operation_reason}
            order.change_logs.create(
                changed_by=request.user,
                change_reason=operation_reason,
                before_snapshot=before_snapshot,
                after_snapshot=after_snapshot,
            )

        record_audit_log_from_request(
            request,
            "sales_order_update",
            "sales_order",
            order.id,
            order.sales_order_no,
            before_snapshot=before_snapshot,
            after_snapshot=after_snapshot,
        )
        messages.success(request, "销售订单已更新")
        return redirect("sales:sales_order_detail", pk=order.pk)

    def _get_order(self, request, pk, for_update=False):
        queryset = _filter_sales_order_queryset_for_user(SalesOrder.objects.all(), request.user).prefetch_related("items")
        if for_update:
            queryset = queryset.select_for_update()
        try:
            return queryset.get(pk=pk)
        except SalesOrder.DoesNotExist:
            messages.error(request, "销售订单不存在或无权限操作")
            return None

    def _render(self, request, order, form, item_formset):
        return render(
            request,
            "sales/sales_order_form.html",
            {
                "page_title": f"编辑销售订单 {order.sales_order_no}",
                "form": form,
                "item_formset": item_formset,
                "can_view_amount": can_view_amount(request.user),
                "can_submit_for_approval": _can_process_sales(request.user),
                "order": order,
                "is_edit": True,
            },
        )


class SalesOrderDetailView(LoginRequiredMixin, DetailView):
    model = SalesOrder
    template_name = "sales/sales_order_detail.html"
    context_object_name = "order"

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated:
            require_any_erp_permission(request.user, SalesOrderListView.view_permission_required, "缺少销售数据查看权限")
        return super().dispatch(request, *args, **kwargs)

    def get_queryset(self):
        return (
            _filter_sales_order_queryset_for_user(super().get_queryset(), self.request.user)
            .select_related("customer", "customer_address", "created_by", "approved_by")
            .prefetch_related("items__customer_product", "items__finished_material", "items__locked_bom", "shortage_alerts__material")
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        can_process_sales = _can_process_sales(self.request.user)
        context["page_title"] = f"销售订单 {self.object.sales_order_no}"
        context["can_view_amount"] = can_view_amount(self.request.user)
        context["can_submit"] = can_process_sales and self.object.status in [SalesOrder.Status.DRAFT, SalesOrder.Status.REJECTED]
        context["can_edit"] = can_process_sales and self.object.status in [SalesOrder.Status.DRAFT, SalesOrder.Status.REJECTED]
        context["can_return_for_revision"] = can_review_order(self.request.user, self.object) and _sales_order_can_return_for_revision(self.object)
        context["can_void"] = can_process_sales and self.object.status in [
            SalesOrder.Status.DRAFT,
            SalesOrder.Status.PENDING_APPROVAL,
            SalesOrder.Status.REJECTED,
        ]
        context["can_process_sales"] = can_process_sales
        context["can_confirm"] = can_review_order(self.request.user, self.object) and self.object.status == SalesOrder.Status.PENDING_APPROVAL
        context["review_history"] = order_review_history("sales_order", self.object.pk)
        context["can_recheck_inventory"] = can_process_sales and _sales_order_can_recheck_inventory(self.object)
        context["can_create_shipment"] = can_process_sales and _sales_order_has_shippable_items(self.object)
        context["invoice_summary"] = _sales_order_invoice_summary(self.object)
        context["attachment_panel"] = build_attachment_panel(
            self.request.user,
            "sales_order",
            self.object.id,
            self.object.sales_order_no,
        )
        return context


class SalesOrderPrintView(LoginRequiredMixin, DetailView):
    model = SalesOrder
    template_name = "sales/sales_order_print.html"
    context_object_name = "order"

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated:
            require_any_erp_permission(request.user, SalesOrderListView.view_permission_required, "缺少销售数据查看权限")
        return super().dispatch(request, *args, **kwargs)

    def get_queryset(self):
        return (
            _filter_sales_order_queryset_for_user(super().get_queryset(), self.request.user)
            .select_related("customer", "customer_address", "created_by", "approved_by")
            .prefetch_related("items__customer_product", "items__finished_material")
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["page_title"] = f"打印销售订单 {self.object.sales_order_no}"
        context["can_view_amount"] = can_view_amount(self.request.user)
        record_print_log(
            template_type="sales_order",
            source_doc_type="sales_order",
            source_doc_id=self.object.id,
            source_doc_no=self.object.sales_order_no,
            printed_by_id=self.request.user.id,
        )
        return context


class SalesOrderSubmitView(LoginRequiredMixin, View):
    def post(self, request, pk):
        require_erp_permission(request.user, PermissionCode.SALES_PROCESS, "缺少销售单据处理权限")
        try:
            with transaction.atomic():
                order = _filter_sales_order_queryset_for_user(SalesOrder.objects.select_for_update(), request.user).get(pk=pk)
                if order.status not in [SalesOrder.Status.DRAFT, SalesOrder.Status.REJECTED]:
                    messages.error(request, "只有草稿或已驳回销售订单可以提交审核")
                    return redirect("sales:sales_order_detail", pk=pk)
                if not order.items.exists():
                    messages.error(request, "销售订单没有明细，不能提交审核")
                    return redirect("sales:sales_order_detail", pk=pk)
                order.status = SalesOrder.Status.PENDING_APPROVAL
                order.submitted_by = request.user
                order.updated_by = request.user
                order.version += 1
                order.save(update_fields=["status", "submitted_by", "updated_by", "updated_at", "version"])
                order.items.update(line_status="pending_approval")
        except SalesOrder.DoesNotExist:
            messages.error(request, "销售订单不存在")
            return redirect("sales:sales_order_list")

        messages.success(request, "销售订单已提交审核")
        return redirect("sales:sales_order_detail", pk=pk)


class SalesOrderVoidView(LoginRequiredMixin, View):
    voidable_statuses = [SalesOrder.Status.DRAFT, SalesOrder.Status.PENDING_APPROVAL, SalesOrder.Status.REJECTED]

    def post(self, request, pk):
        require_erp_permission(request.user, PermissionCode.SALES_PROCESS, "缺少销售单据处理权限")
        verification_response = require_second_verify(request, "sales:sales_order_detail", pk)
        if verification_response:
            return verification_response
        reason, reason_response = require_post_reason(
            request,
            "sales:sales_order_detail",
            pk,
            field_names=("void_reason", "reason"),
            message="请填写销售订单作废原因",
        )
        if reason_response:
            return reason_response
        try:
            with transaction.atomic():
                order = _filter_sales_order_queryset_for_user(SalesOrder.objects.select_for_update(), request.user).get(pk=pk)
                if order.status not in self.voidable_statuses:
                    messages.error(request, "只有草稿、待审核或已驳回销售订单可以作废")
                    return redirect("sales:sales_order_detail", pk=pk)
                before_snapshot = _sales_order_snapshot(order)
                order.status = SalesOrder.Status.VOIDED
                order.updated_by = request.user
                order.version += 1
                order.save(update_fields=["status", "updated_by", "updated_at", "version"])
                after_snapshot = _sales_order_snapshot(order)
                order.change_logs.create(
                    changed_by=request.user,
                    change_reason=reason,
                    before_snapshot=before_snapshot,
                    after_snapshot=after_snapshot,
                )
        except SalesOrder.DoesNotExist:
            messages.error(request, "销售订单不存在或无权限操作")
            return redirect("sales:sales_order_list")

        record_audit_log_from_request(
            request,
            "sales_order_void",
            "sales_order",
            order.id,
            order.sales_order_no,
            before_snapshot=before_snapshot,
            after_snapshot={**after_snapshot, "operation_reason": reason},
        )
        messages.success(request, "销售订单已作废")
        return redirect("sales:sales_order_detail", pk=pk)


class SalesOrderConfirmView(LoginRequiredMixin, View):
    def post(self, request, pk):
        if not can_review_order_type(request.user, "sales_order"):
            raise PermissionDenied("缺少销售订单审核权限")
        verification_response = require_second_verify(request, "sales:sales_order_detail", pk)
        if verification_response:
            return verification_response
        if not _filter_sales_order_queryset_for_user(SalesOrder.objects.all(), request.user).filter(pk=pk).exists():
            messages.error(request, "销售订单不存在或无权限操作")
            return redirect("sales:sales_order_list")
        result = confirm_sales_order(pk, request.user.id)
        if result.success:
            record_audit_log_from_request(
                request,
                "sales_order_confirm",
                "sales_order",
                pk,
                after_snapshot=result.data,
            )
            messages.success(request, result.message)
        else:
            messages.error(request, result.message or result.error_code or "销售订单审核失败")
        return redirect("sales:sales_order_detail", pk=pk)


class SalesOrderReturnForRevisionView(LoginRequiredMixin, View):
    def post(self, request, pk):
        if not can_review_order_type(request.user, "sales_order"):
            raise PermissionDenied("缺少销售订单审核权限")
        reason, reason_response = require_post_reason(
            request,
            "sales:sales_order_detail",
            pk,
            field_names=("return_reason", "reason"),
            message="请填写退回修改原因",
        )
        if reason_response:
            return reason_response
        try:
            with transaction.atomic():
                order = (
                    _filter_sales_order_queryset_for_user(SalesOrder.objects.select_for_update(), request.user)
                    .prefetch_related("items", "shipments")
                    .get(pk=pk)
                )
                if not can_review_order(request.user, order):
                    raise PermissionDenied("制单人或提交人不能审核自己的销售订单")
                if not _sales_order_can_return_for_revision(order):
                    messages.error(request, "只有未出货且未进入生产的待审核、待 BOM 处理或已确认销售订单可以退回修改")
                    return redirect("sales:sales_order_detail", pk=pk)
                before_snapshot = _sales_order_snapshot(order)
                order.shortage_alerts.all().delete()
                order.items.update(
                    line_status=SalesOrderItem.LineStatus.DRAFT,
                    inventory_check_status=SalesOrderItem.InventoryCheckStatus.UNCHECKED,
                    locked_bom=None,
                    locked_bom_version="",
                )
                order.status = SalesOrder.Status.REJECTED
                order.approved_by = None
                order.approved_at = None
                order.updated_by = request.user
                order.version += 1
                order.save(update_fields=["status", "approved_by", "approved_at", "updated_by", "updated_at", "version"])
                after_snapshot = {**_sales_order_snapshot(order), "operation_reason": reason}
                order.change_logs.create(
                    changed_by=request.user,
                    change_reason=reason,
                    before_snapshot=before_snapshot,
                    after_snapshot=after_snapshot,
                )
                notify_order_rejected(order, "sales_order", reason)
        except SalesOrder.DoesNotExist:
            messages.error(request, "销售订单不存在或无权限操作")
            return redirect("sales:sales_order_list")

        record_audit_log_from_request(
            request,
            "sales_order_return_for_revision",
            "sales_order",
            order.id,
            order.sales_order_no,
            before_snapshot=before_snapshot,
            after_snapshot=after_snapshot,
        )
        messages.success(request, "销售订单已退回修改，编辑后可重新提交审核")
        return redirect("sales:sales_order_detail", pk=pk)


class SalesOrderRecheckShortageView(LoginRequiredMixin, View):
    def post(self, request, pk):
        require_erp_permission(request.user, PermissionCode.SALES_PROCESS, "缺少销售单据处理权限")
        try:
            order = (
                _filter_sales_order_queryset_for_user(SalesOrder.objects.prefetch_related("items"), request.user)
                .get(pk=pk)
            )
        except SalesOrder.DoesNotExist:
            messages.error(request, "销售订单不存在或无权限操作")
            return redirect("sales:sales_order_list")

        if not _sales_order_can_recheck_inventory(order):
            messages.error(request, "当前销售订单无需重新检查库存/BOM")
            return redirect("sales:sales_order_detail", pk=pk)

        item_ids = list(order.items.values_list("id", flat=True))
        result = recheck_sales_order_inventory(
            item_ids,
            trigger=f"manual-bom-recheck:{order.id}",
            operator_id=request.user.id,
        )
        if result.success:
            record_audit_log_from_request(
                request,
                "sales_order_recheck_shortage",
                "sales_order",
                order.id,
                order.sales_order_no,
                after_snapshot=result.data,
            )
            messages.success(request, result.message)
        else:
            messages.error(request, result.message or result.error_code or "欠料重新检查失败")
        return redirect("sales:sales_order_detail", pk=pk)


class SalesOrderCreateShipmentView(LoginRequiredMixin, View):
    def post(self, request, pk):
        require_erp_permission(request.user, PermissionCode.SALES_PROCESS, "缺少销售单据处理权限")
        if not _filter_sales_order_queryset_for_user(SalesOrder.objects.all(), request.user).filter(pk=pk).exists():
            messages.error(request, "销售订单不存在或无权限操作")
            return redirect("sales:sales_order_list")

        try:
            with transaction.atomic():
                order = (
                    SalesOrder.objects.select_for_update()
                    .select_related("customer")
                    .prefetch_related("items__finished_material")
                    .get(pk=pk)
                )
                shippable_items = [
                    item
                    for item in order.items.all()
                    if item.line_status == SalesOrderItem.LineStatus.CONFIRMED
                    and item.inventory_check_status == SalesOrderItem.InventoryCheckStatus.SUFFICIENT
                    and item.order_qty > item.shipped_qty
                ]
                if not shippable_items:
                    messages.error(request, "销售订单没有可生成出库单的明细")
                    return redirect("sales:sales_order_detail", pk=pk)

                shipment = SalesShipment.objects.create(
                    shipment_no=next_document_no("SS"),
                    sales_order=order,
                    customer=order.customer,
                    shipment_date=timezone.localdate(),
                    customer_contract_no=order.customer_contract_no,
                    customer_address_text=order.customer_address.address_encrypted if order.customer_address_id else "",
                    customer_contact_name=order.customer_address.receiver_name if order.customer_address_id else "",
                    customer_contact_phone=order.customer_address.receiver_phone_encrypted if order.customer_address_id else "",
                    settlement_method=order.settlement_method or order.customer.settlement_method,
                    status=SalesShipment.Status.PENDING_CONFIRM,
                    created_by=request.user,
                    remark=request.POST.get("remark", "").strip(),
                )
                for item in shippable_items:
                    remaining_qty = item.order_qty - item.shipped_qty
                    allocations = _allocate_fifo_batches(item.finished_material_id, remaining_qty)
                    if not allocations:
                        raise ValueError(f"{item.finished_material.material_code} 可用库存不足")
                    for batch, qty in allocations:
                        SalesShipmentItem.objects.create(
                            shipment=shipment,
                            sales_order_item=item,
                            material=item.finished_material,
                            shipment_qty=qty,
                            batch=batch,
                            location=batch.location,
                            cost_price=batch.cost_price,
                        )
        except ValueError as exc:
            messages.error(request, str(exc))
            return redirect("sales:sales_order_detail", pk=pk)

        messages.success(request, "销售出库单已生成")
        return redirect("sales:sales_shipment_detail", pk=shipment.pk)


class ShortageCreatePurchaseRequestView(LoginRequiredMixin, TemplateView):
    template_name = "sales/shortage_create_purchase_request.html"

    def dispatch(self, request, *args, **kwargs):
        require_erp_permission(request.user, PermissionCode.PURCHASE_PROCESS, "缺少采购单据处理权限")
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["page_title"] = "欠料生成采购需求"
        context["shortages"] = self._queryset()
        return context

    def post(self, request):
        from purchase.services import create_purchase_request_from_shortages

        shortage_ids = [int(value) for value in request.POST.getlist("shortage_ids") if value.isdigit()]
        merge_mode = request.POST.get("merge_mode", "by_material")
        result = create_purchase_request_from_shortages(
            shortage_ids,
            operator_id=request.user.id,
            merge_mode=merge_mode,
            idempotency_key=f"shortage-pr:{request.user.id}:{','.join(map(str, sorted(shortage_ids)))}:{merge_mode}",
        )
        if not result.success:
            messages.error(request, result.message or result.error_code or "采购需求生成失败")
            return redirect("sales:shortage_create_purchase_request")

        messages.success(request, result.message)
        return redirect("purchase:purchase_request_detail", pk=result.data["purchase_request_id"])

    def _queryset(self):
        return (
            _filter_shortage_queryset_for_user(ShortageAlert.objects, self.request.user)
            .select_related("sales_order", "sales_order_item", "material")
            .filter(status=ShortageAlert.Status.UNPROCESSED, shortage_qty__gt=0)
            .order_by("material__material_code", "sales_order__sales_order_no", "id")
        )


class ShortageAlertListView(ErpListView):
    model = ShortageAlert
    page_title = "欠料提醒"
    view_permission_required = (
        PermissionCode.SALES_VIEW,
        PermissionCode.SALES_PROCESS,
        PermissionCode.SALES_VIEW_ALL,
        PermissionCode.PURCHASE_VIEW,
        PermissionCode.PURCHASE_PROCESS,
    )
    permission_denied_message = "缺少欠料提醒查看权限"
    page_actions = (
        ("导出CSV", "sales:shortage_alert_export", ""),
        ("生成采购需求", "sales:shortage_create_purchase_request", "primary"),
    )
    page_action_permissions = {
        "sales:shortage_create_purchase_request": PermissionCode.PURCHASE_PROCESS,
    }
    columns = (
        ("欠料号", "shortage_no"),
        ("销售订单", "sales_order.sales_order_no"),
        ("物料", "material"),
        ("需求数量", "required_qty"),
        ("可用数量", "available_qty"),
        ("欠料数量", "shortage_qty"),
        ("状态", "get_status_display"),
    )
    ordering = ["-created_at"]
    search_fields = ("shortage_no", "sales_order__sales_order_no", "material__material_code", "material__material_name", "material__spec")
    status_filter_field = "status"
    field_filters = (
        {"label": "欠料号", "param": "shortage_no", "field": "shortage_no", "placeholder": "欠料号"},
        {"label": "销售订单", "param": "sales_order_no", "field": "sales_order__sales_order_no", "placeholder": "销售订单号"},
        {"label": "物料编码", "param": "material_code", "field": "material__material_code", "placeholder": "物料编码"},
        {"label": "物料名称", "param": "material_name", "field": "material__material_name", "placeholder": "物料名称"},
        {"label": "型号", "param": "material_spec", "field": "material__spec", "placeholder": "规格型号"},
    )
    sortable_fields = {
        "shortage_no": "shortage_no",
        "sales_order.sales_order_no": "sales_order__sales_order_no",
        "material": "material__material_code",
        "required_qty": "required_qty",
        "available_qty": "available_qty",
        "shortage_qty": "shortage_qty",
        "get_status_display": "status",
    }

    def get_queryset(self):
        return _filter_shortage_queryset_for_user(super().get_queryset(), self.request.user).select_related("sales_order", "material")

    def get_scope_filter_options(self):
        return (
            {"value": "todo", "label": "待处理", "default": True},
            {"value": "all", "label": "全部"},
            {"value": "partial", "label": "部分到货"},
        )

    def apply_scope_filter(self, queryset, scope_value: str):
        if scope_value == "todo":
            return queryset.filter(status=ShortageAlert.Status.UNPROCESSED)
        if scope_value == "partial":
            return queryset.filter(status=ShortageAlert.Status.PARTIAL_RECEIVED)
        return queryset


class ShortageAlertExportView(SalesCsvExportView):
    module = "shortage_alerts"
    list_view_class = ShortageAlertListView
    ordering = ("-created_at",)
    select_related = ("sales_order", "material")

    def apply_scope(self, queryset):
        return _filter_shortage_queryset_for_user(queryset, self.request.user)


class SalesShipmentListView(ErpListView):
    model = SalesShipment
    page_title = "销售出库"
    view_permission_required = (PermissionCode.SALES_VIEW, PermissionCode.SALES_PROCESS, PermissionCode.SALES_VIEW_ALL)
    permission_denied_message = "缺少销售数据查看权限"
    detail_url_name = "sales:sales_shipment_detail"
    columns = (
        ("出库单号", "shipment_no"),
        ("销售订单", "sales_order.sales_order_no"),
        ("客户", "customer.customer_name"),
        ("出库日期", "shipment_date"),
        ("状态", "get_status_display"),
    )
    ordering = ["-created_at"]
    page_actions = (
        ("销售出库工作台", "sales:sales_shipment_workbench", "primary"),
        ("导出CSV", "sales:sales_shipment_export", ""),
        ("下载导入模板", "sales:sales_shipment_import_template", ""),
        ("导入CSV", "sales:sales_shipment_import", "primary"),
    )
    page_action_permissions = {
        "sales:sales_shipment_import_template": PermissionCode.SALES_PROCESS,
        "sales:sales_shipment_import": PermissionCode.SALES_PROCESS,
    }
    search_fields = ("shipment_no", "sales_order__sales_order_no", "customer__customer_name")
    status_filter_field = "status"
    field_filters = (
        {"label": "出库单号", "param": "shipment_no", "field": "shipment_no", "placeholder": "出库单号"},
        {"label": "销售订单", "param": "sales_order_no", "field": "sales_order__sales_order_no", "placeholder": "销售订单号"},
        {"label": "客户", "param": "customer_name", "field": "customer__customer_name", "placeholder": "客户名称"},
        {"label": "客户合同号", "param": "customer_contract_no", "field": "customer_contract_no", "placeholder": "客户合同号"},
        {
            "label": "结算方式",
            "param": "settlement_method",
            "field": "settlement_method",
            "lookup": "exact",
            "type": "select",
            "choices": SettlementMethod.choices,
        },
        {"label": "物料编码", "param": "material_code", "field": "items__material__material_code", "placeholder": "物料编码", "distinct": True},
        {"label": "型号", "param": "material_spec", "field": "items__material__spec", "placeholder": "规格型号", "distinct": True},
    )
    sortable_fields = {
        "shipment_no": "shipment_no",
        "sales_order.sales_order_no": "sales_order__sales_order_no",
        "customer.customer_name": "customer__customer_name",
        "shipment_date": "shipment_date",
        "get_status_display": "status",
    }

    def get_queryset(self):
        return _filter_sales_shipment_queryset_for_user(super().get_queryset(), self.request.user).select_related("sales_order", "customer")

    def get_scope_filter_options(self):
        can_process = _can_process_sales(self.request.user)
        return (
            {"value": "todo", "label": "待确认", "default": can_process},
            {"value": "all", "label": "全部", "default": not can_process},
        )

    def apply_scope_filter(self, queryset, scope_value: str):
        if scope_value == "todo":
            return queryset.filter(status=SalesShipment.Status.PENDING_CONFIRM)
        return queryset


class SalesShipmentWorkbenchView(LoginRequiredMixin, TemplateView):
    template_name = "sales/sales_shipment_workbench.html"
    page_title = "销售出库"

    def dispatch(self, request, *args, **kwargs):
        require_any_erp_permission(request.user, SalesShipmentListView.view_permission_required, "缺少销售数据查看权限")
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        rows = self._rows()
        query_params = self.request.GET.copy()
        query_params.pop("page", None)
        context.update(
            {
                "page_title": self.page_title,
                "rows": rows,
                "can_process_sales": _can_process_sales(self.request.user),
                "filters": self._filter_values(),
                "is_filtered_list": bool(query_params.urlencode()),
                "shipment_status_choices": SalesShipment.Status.choices,
                "order_status_choices": (
                    (SalesOrder.Status.CONFIRMED, SalesOrder.Status.CONFIRMED.label),
                    (SalesOrder.Status.IN_PRODUCTION, SalesOrder.Status.IN_PRODUCTION.label),
                ),
            }
        )
        return context

    def _filter_values(self):
        return {
            "q": self.request.GET.get("q", "").strip(),
            "sales_order_no": self.request.GET.get("sales_order_no", "").strip(),
            "customer_name": self.request.GET.get("customer_name", "").strip(),
            "material_code": self.request.GET.get("material_code", "").strip(),
            "material_name": self.request.GET.get("material_name", "").strip(),
            "material_spec": self.request.GET.get("material_spec", "").strip(),
            "order_status": self.request.GET.get("order_status", "").strip(),
        }

    def _queryset(self):
        order_ids = _filter_sales_order_queryset_for_user(SalesOrder.objects.all(), self.request.user).values("id")
        queryset = (
            SalesOrderItem.objects.select_related("sales_order", "sales_order__customer", "finished_material")
            .filter(
                sales_order_id__in=order_ids,
                sales_order__status__in=[SalesOrder.Status.CONFIRMED, SalesOrder.Status.IN_PRODUCTION],
                line_status=SalesOrderItem.LineStatus.CONFIRMED,
                inventory_check_status=SalesOrderItem.InventoryCheckStatus.SUFFICIENT,
                order_qty__gt=F("shipped_qty"),
            )
            .order_by("sales_order__delivery_date", "sales_order__sales_order_no", "line_no", "id")
        )
        filters = self._filter_values()
        if filters["q"]:
            queryset = queryset.filter(
                Q(sales_order__sales_order_no__icontains=filters["q"])
                | Q(sales_order__customer__customer_name__icontains=filters["q"])
                | Q(finished_material__material_code__icontains=filters["q"])
                | Q(finished_material__material_name__icontains=filters["q"])
                | Q(finished_material__spec__icontains=filters["q"])
            )
        if filters["sales_order_no"]:
            queryset = queryset.filter(sales_order__sales_order_no__icontains=filters["sales_order_no"])
        if filters["customer_name"]:
            queryset = queryset.filter(sales_order__customer__customer_name__icontains=filters["customer_name"])
        if filters["material_code"]:
            queryset = queryset.filter(finished_material__material_code__icontains=filters["material_code"])
        if filters["material_name"]:
            queryset = queryset.filter(finished_material__material_name__icontains=filters["material_name"])
        if filters["material_spec"]:
            queryset = queryset.filter(finished_material__spec__icontains=filters["material_spec"])
        if filters["order_status"]:
            queryset = queryset.filter(sales_order__status=filters["order_status"])
        return queryset

    def _rows(self):
        items = list(self._queryset()[:200])
        material_ids = {item.finished_material_id for item in items}
        available_qty_by_material = {
            row["material_id"]: row["available_qty"] or Decimal("0")
            for row in InventoryBatch.objects.filter(
                material_id__in=material_ids,
                inventory_type=InventoryBatch.InventoryType.AVAILABLE,
                batch_status=InventoryBatch.BatchStatus.IN_STOCK,
                remaining_qty__gt=0,
            )
            .values("material_id")
            .annotate(available_qty=Sum("remaining_qty"))
        }
        batches_by_material = {}
        batches = (
            InventoryBatch.objects.select_related("location")
            .filter(
                material_id__in=material_ids,
                inventory_type=InventoryBatch.InventoryType.AVAILABLE,
                batch_status=InventoryBatch.BatchStatus.IN_STOCK,
                remaining_qty__gt=0,
            )
            .order_by("material_id", "received_at", "batch_no", "id")
        )
        for batch in batches:
            rows = batches_by_material.setdefault(batch.material_id, [])
            if len(rows) < 3:
                rows.append(batch)
        return [
            {
                "item": item,
                "remaining_qty": item.order_qty - item.shipped_qty,
                "available_qty": available_qty_by_material.get(item.finished_material_id, Decimal("0")),
                "batches": batches_by_material.get(item.finished_material_id, []),
            }
            for item in items
        ]


class SalesShipmentExportView(SalesCsvExportView):
    module = "sales_shipments"
    list_view_class = SalesShipmentListView
    ordering = ("-created_at",)
    select_related = ("sales_order", "customer")

    def apply_scope(self, queryset):
        return _filter_sales_shipment_queryset_for_user(queryset, self.request.user)


class SalesShipmentImportTemplateView(LoginRequiredMixin, View):
    def get(self, request):
        require_erp_permission(request.user, PermissionCode.SALES_PROCESS, "缺少销售单据处理权限")
        output = StringIO()
        writer = csv.writer(output)
        writer.writerows(SALES_SHIPMENT_IMPORT_TEMPLATE_ROWS)
        response = HttpResponse("\ufeff" + output.getvalue(), content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = 'attachment; filename="sales_shipment_import_template.csv"'
        return response


class SalesShipmentImportView(LoginRequiredMixin, TemplateView):
    template_name = "masterdata/csv_import.html"

    def dispatch(self, request, *args, **kwargs):
        require_erp_permission(request.user, PermissionCode.SALES_PROCESS, "缺少销售单据处理权限")
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["page_title"] = "导入销售出库"
        context["list_url_name"] = "sales:sales_shipment_list"
        context["template_url_name"] = "sales:sales_shipment_import_template"
        return context

    def post(self, request):
        upload = request.FILES.get("import_file")
        validation_error = csv_upload_validation_error(upload)
        if validation_error:
            messages.error(request, validation_error)
            return redirect("sales:sales_shipment_import")
        text_file = uploaded_csv_text_file(upload)
        result = import_sales_shipments_from_csv(
            text_file,
            request.user.id,
            can_view_all=user_has_permission(request.user, PermissionCode.SALES_VIEW_ALL),
        )
        if result.success:
            messages.success(request, f"{result.message}，成功 {result.data['success_count']} 张")
            return redirect("sales:sales_shipment_list")
        return self.render_to_response(
            self.get_context_data(
                errors=result.data.get("errors", []),
                import_job_id=result.data.get("import_job_id"),
            )
        )


class SalesShipmentDetailView(LoginRequiredMixin, DetailView):
    model = SalesShipment
    template_name = "sales/sales_shipment_detail.html"
    context_object_name = "shipment"

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated:
            require_any_erp_permission(request.user, SalesShipmentListView.view_permission_required, "缺少销售数据查看权限")
        return super().dispatch(request, *args, **kwargs)

    def get_queryset(self):
        return (
            _filter_sales_shipment_queryset_for_user(super().get_queryset(), self.request.user)
            .select_related("sales_order", "customer", "created_by")
            .prefetch_related("items__sales_order_item", "items__material", "items__batch", "items__location")
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["page_title"] = f"销售出库 {self.object.shipment_no}"
        context["can_view_amount"] = can_view_amount(self.request.user)
        context["can_process_sales"] = _can_process_sales(self.request.user)
        context["can_confirm"] = context["can_process_sales"] and self.object.status == SalesShipment.Status.PENDING_CONFIRM
        context["can_edit"] = context["can_process_sales"] and self.object.status == SalesShipment.Status.PENDING_CONFIRM
        context["can_void"] = context["can_process_sales"] and self.object.status == SalesShipment.Status.PENDING_CONFIRM
        context["attachment_panel"] = build_attachment_panel(
            self.request.user,
            "sales_shipment",
            self.object.id,
            self.object.shipment_no,
        )
        return context


class SalesShipmentUpdateView(LoginRequiredMixin, View):
    def get(self, request, pk):
        require_erp_permission(request.user, PermissionCode.SALES_PROCESS, "缺少销售单据处理权限")
        shipment = self._get_shipment(request, pk)
        if not shipment:
            return redirect("sales:sales_shipment_list")
        if shipment.status != SalesShipment.Status.PENDING_CONFIRM:
            messages.error(request, "只有待确认销售出库单可以编辑")
            return redirect("sales:sales_shipment_detail", pk=pk)
        form = SalesShipmentForm(instance=shipment)
        item_formset = SalesShipmentItemFormSet(instance=shipment)
        return self._render(request, shipment, form, item_formset)

    def post(self, request, pk):
        require_erp_permission(request.user, PermissionCode.SALES_PROCESS, "缺少销售单据处理权限")
        shipment = self._get_shipment(request, pk, for_update=True)
        if not shipment:
            return redirect("sales:sales_shipment_list")
        if shipment.status != SalesShipment.Status.PENDING_CONFIRM:
            messages.error(request, "只有待确认销售出库单可以编辑")
            return redirect("sales:sales_shipment_detail", pk=pk)
        before_snapshot = _sales_shipment_snapshot(shipment)
        form = SalesShipmentForm(request.POST, instance=shipment)
        item_formset = SalesShipmentItemFormSet(request.POST, instance=shipment)
        if not form.is_valid() or not item_formset.is_valid():
            return self._render(request, shipment, form, item_formset)

        with transaction.atomic():
            shipment = form.save()
            item_formset.instance = shipment
            item_formset.save()
            after_snapshot = {
                **_sales_shipment_snapshot(shipment),
                "operation_reason": optional_post_reason(request, default="页面编辑销售出库单"),
            }

        record_audit_log_from_request(
            request,
            "sales_shipment_update",
            "sales_shipment",
            shipment.id,
            shipment.shipment_no,
            before_snapshot=before_snapshot,
            after_snapshot=after_snapshot,
        )
        messages.success(request, "销售出库单已更新")
        return redirect("sales:sales_shipment_detail", pk=shipment.pk)

    def _get_shipment(self, request, pk, for_update=False):
        select_related = ("sales_order", "customer") if for_update else ("sales_order", "customer", "created_by")
        queryset = (
            _filter_sales_shipment_queryset_for_user(SalesShipment.objects.all(), request.user)
            .select_related(*select_related)
            .prefetch_related("items__sales_order_item", "items__material", "items__batch", "items__location")
        )
        if for_update:
            queryset = queryset.select_for_update()
        try:
            return queryset.get(pk=pk)
        except SalesShipment.DoesNotExist:
            messages.error(request, "销售出库单不存在或无权限操作")
            return None

    def _render(self, request, shipment, form, item_formset):
        return render(
            request,
            "sales/sales_shipment_form.html",
            {
                "page_title": f"编辑销售出库 {shipment.shipment_no}",
                "shipment": shipment,
                "form": form,
                "item_formset": item_formset,
            },
        )


class SalesShipmentVoidView(LoginRequiredMixin, View):
    def post(self, request, pk):
        require_erp_permission(request.user, PermissionCode.SALES_PROCESS, "缺少销售单据处理权限")
        verification_response = require_second_verify(request, "sales:sales_shipment_detail", pk)
        if verification_response:
            return verification_response
        reason, reason_response = require_post_reason(
            request,
            "sales:sales_shipment_detail",
            pk,
            field_names=("void_reason", "reason"),
            message="请填写销售出库单作废原因",
        )
        if reason_response:
            return reason_response
        try:
            with transaction.atomic():
                shipment = _filter_sales_shipment_queryset_for_user(
                    SalesShipment.objects.select_for_update().prefetch_related("items__sales_order_item", "items__material"),
                    request.user,
                ).get(pk=pk)
                if shipment.status != SalesShipment.Status.PENDING_CONFIRM:
                    messages.error(request, "只有待确认销售出库单可以作废")
                    return redirect("sales:sales_shipment_detail", pk=pk)
                before_snapshot = _sales_shipment_snapshot(shipment)
                shipment.status = SalesShipment.Status.VOIDED
                shipment.save(update_fields=["status"])
                after_snapshot = _sales_shipment_snapshot(shipment)
        except SalesShipment.DoesNotExist:
            messages.error(request, "销售出库单不存在或无权限操作")
            return redirect("sales:sales_shipment_list")

        record_audit_log_from_request(
            request,
            "sales_shipment_void",
            "sales_shipment",
            shipment.id,
            shipment.shipment_no,
            before_snapshot=before_snapshot,
            after_snapshot={**after_snapshot, "operation_reason": reason},
        )
        messages.success(request, "销售出库单已作废")
        return redirect("sales:sales_shipment_detail", pk=pk)


class SalesShipmentPrintView(LoginRequiredMixin, DetailView):
    model = SalesShipment
    template_name = "sales/sales_shipment_print.html"
    context_object_name = "shipment"

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated:
            require_any_erp_permission(request.user, SalesShipmentListView.view_permission_required, "缺少销售数据查看权限")
        return super().dispatch(request, *args, **kwargs)

    def get_queryset(self):
        return (
            _filter_sales_shipment_queryset_for_user(super().get_queryset(), self.request.user)
            .select_related("sales_order", "customer", "created_by")
            .prefetch_related("items__sales_order_item", "items__material", "items__batch", "items__location")
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["page_title"] = f"打印销售出库 {self.object.shipment_no}"
        context["company_info"] = {
            "name": settings.ERP_COMPANY_NAME,
            "address": settings.ERP_COMPANY_ADDRESS,
            "phone": settings.ERP_COMPANY_PHONE,
            "contact": settings.ERP_COMPANY_CONTACT,
        }
        return context

    def post(self, request, *args, **kwargs):
        shipment = self.get_object()
        record_print_log(
            template_type="sales_shipment",
            source_doc_type="sales_shipment",
            source_doc_id=shipment.id,
            source_doc_no=shipment.shipment_no,
            printed_by_id=request.user.id,
        )
        return JsonResponse({"ok": True})


class SalesShipmentConfirmView(LoginRequiredMixin, View):
    def post(self, request, pk):
        require_erp_permission(request.user, PermissionCode.SALES_PROCESS, "缺少销售单据处理权限")
        verification_response = require_second_verify(request, "sales:sales_shipment_detail", pk)
        if verification_response:
            return verification_response
        if not _filter_sales_shipment_queryset_for_user(SalesShipment.objects.all(), request.user).filter(pk=pk).exists():
            messages.error(request, "销售出库单不存在或无权限操作")
            return redirect("sales:sales_shipment_list")
        result = confirm_sales_shipment(pk, request.user.id, f"sales-shipment:{pk}")
        if result.success:
            record_audit_log_from_request(request, "sales_shipment_confirm", "sales_shipment", pk, after_snapshot=result.data)
            messages.success(request, result.message)
        else:
            messages.error(request, result.message or result.error_code or "销售出库确认失败")
        return redirect("sales:sales_shipment_detail", pk=pk)


class CustomerReturnListView(ErpListView):
    model = CustomerReturn
    page_title = "客户退货"
    view_permission_required = (PermissionCode.SALES_VIEW, PermissionCode.SALES_PROCESS, PermissionCode.SALES_VIEW_ALL)
    permission_denied_message = "缺少销售数据查看权限"
    create_url_name = "sales:customer_return_workbench"
    detail_url_name = "sales:customer_return_detail"
    columns = (
        ("退货单号", "return_no"),
        ("客户", "customer.customer_name"),
        ("退货日期", "return_date"),
        ("状态", "get_status_display"),
        ("金额", "return_amount"),
    )
    sensitive_columns = ("return_amount",)
    ordering = ["-return_date", "-id"]
    page_actions = (
        ("新建空白退货", "sales:customer_return_create", "primary"),
        ("导出CSV", "sales:customer_return_export", ""),
        ("下载导入模板", "sales:customer_return_import_template", ""),
        ("导入CSV", "sales:customer_return_import", "primary"),
    )
    page_action_permissions = {
        "sales:customer_return_create": PermissionCode.SALES_PROCESS,
        "sales:customer_return_import_template": PermissionCode.SALES_PROCESS,
        "sales:customer_return_import": PermissionCode.SALES_PROCESS,
    }
    search_fields = ("return_no", "customer__customer_name", "sales_order__sales_order_no")
    status_filter_field = "status"
    field_filters = (
        {"label": "退货单号", "param": "return_no", "field": "return_no", "placeholder": "退货单号"},
        {"label": "客户", "param": "customer_name", "field": "customer__customer_name", "placeholder": "客户名称"},
        {"label": "销售订单", "param": "sales_order_no", "field": "sales_order__sales_order_no", "placeholder": "销售订单号"},
        {"label": "物料编码", "param": "material_code", "field": "items__material__material_code", "placeholder": "退货物料编码", "distinct": True},
        {"label": "型号", "param": "material_spec", "field": "items__material__spec", "placeholder": "规格型号", "distinct": True},
    )

    def get_queryset(self):
        return _filter_customer_return_queryset_for_user(super().get_queryset(), self.request.user).select_related("customer", "sales_order")

    def get_scope_filter_options(self):
        can_process = _can_process_sales(self.request.user)
        return (
            {"value": "todo", "label": "待处理", "default": can_process},
            {"value": "all", "label": "全部", "default": not can_process},
        )

    def apply_scope_filter(self, queryset, scope_value: str):
        if scope_value == "todo":
            return queryset.filter(
                status__in=[
                    CustomerReturn.Status.DRAFT,
                    CustomerReturn.Status.PENDING_APPROVAL,
                    CustomerReturn.Status.REJECTED,
                    CustomerReturn.Status.CONFIRMED,
                ]
            )
        return queryset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["mask_sensitive_columns"] = not can_view_amount(self.request.user)
        return context


class CustomerReturnWorkbenchView(LoginRequiredMixin, TemplateView):
    template_name = "sales/customer_return_workbench.html"

    def dispatch(self, request, *args, **kwargs):
        require_any_erp_permission(
            request.user,
            CustomerReturnListView.view_permission_required,
            "缺少销售数据查看权限",
        )
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        query_params = self.request.GET.copy()
        query_params.pop("page", None)
        context.update(
            {
                "page_title": "客户退货",
                "rows": self._rows(),
                "filters": self._filter_values(),
                "order_status_choices": (
                    (SalesOrder.Status.SHIPPED, SalesOrder.Status.SHIPPED.label),
                    (SalesOrder.Status.COMPLETED, SalesOrder.Status.COMPLETED.label),
                ),
                "can_process_sales": _can_process_sales(self.request.user),
                "is_filtered_list": bool(query_params.urlencode()),
            }
        )
        return context

    def _filter_values(self):
        return {
            "q": self.request.GET.get("q", "").strip(),
            "sales_order_no": self.request.GET.get("sales_order_no", "").strip(),
            "customer_name": self.request.GET.get("customer_name", "").strip(),
            "material_code": self.request.GET.get("material_code", "").strip(),
            "material_name": self.request.GET.get("material_name", "").strip(),
            "material_spec": self.request.GET.get("material_spec", "").strip(),
            "order_status": self.request.GET.get("order_status", "").strip(),
        }

    def _queryset(self):
        order_ids = _customer_return_sales_order_queryset(self.request.user).values("id")
        queryset = (
            SalesOrderItem.objects.select_related("sales_order", "sales_order__customer", "finished_material")
            .filter(sales_order_id__in=order_ids, shipped_qty__gt=0)
            .order_by("-sales_order__order_date", "-sales_order_id", "line_no", "id")
        )
        filters = self._filter_values()
        if filters["q"]:
            queryset = queryset.filter(
                Q(sales_order__sales_order_no__icontains=filters["q"])
                | Q(sales_order__customer__customer_name__icontains=filters["q"])
                | Q(finished_material__material_code__icontains=filters["q"])
                | Q(finished_material__material_name__icontains=filters["q"])
                | Q(finished_material__spec__icontains=filters["q"])
                | Q(customer_model_remark__icontains=filters["q"])
            )
        if filters["sales_order_no"]:
            queryset = queryset.filter(sales_order__sales_order_no__icontains=filters["sales_order_no"])
        if filters["customer_name"]:
            queryset = queryset.filter(sales_order__customer__customer_name__icontains=filters["customer_name"])
        if filters["material_code"]:
            queryset = queryset.filter(finished_material__material_code__icontains=filters["material_code"])
        if filters["material_name"]:
            queryset = queryset.filter(finished_material__material_name__icontains=filters["material_name"])
        if filters["material_spec"]:
            queryset = queryset.filter(finished_material__spec__icontains=filters["material_spec"])
        if filters["order_status"]:
            queryset = queryset.filter(sales_order__status=filters["order_status"])
        return queryset

    def _rows(self):
        rows = []
        for item in self._queryset()[:300]:
            returnable_qty = customer_returnable_qty(item)
            if returnable_qty <= 0:
                continue
            rows.append({"item": item, "returnable_qty": returnable_qty})
            if len(rows) >= 200:
                break
        return rows


class CustomerReturnExportView(SalesCsvExportView):
    module = "customer_returns"
    list_view_class = CustomerReturnListView
    ordering = ("-return_date", "-id")
    select_related = ("customer", "sales_order")

    def apply_scope(self, queryset):
        return _filter_customer_return_queryset_for_user(queryset, self.request.user)


class CustomerReturnImportTemplateView(LoginRequiredMixin, View):
    def get(self, request):
        require_erp_permission(request.user, PermissionCode.SALES_PROCESS, "缺少销售单据处理权限")
        output = StringIO()
        writer = csv.writer(output)
        writer.writerows(CUSTOMER_RETURN_IMPORT_TEMPLATE_ROWS)
        response = HttpResponse("\ufeff" + output.getvalue(), content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = 'attachment; filename="customer_return_import_template.csv"'
        return response


class CustomerReturnImportView(LoginRequiredMixin, TemplateView):
    template_name = "masterdata/csv_import.html"

    def dispatch(self, request, *args, **kwargs):
        require_erp_permission(request.user, PermissionCode.SALES_PROCESS, "缺少销售单据处理权限")
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["page_title"] = "导入客户退货"
        context["list_url_name"] = "sales:customer_return_list"
        context["template_url_name"] = "sales:customer_return_import_template"
        return context

    def post(self, request):
        upload = request.FILES.get("import_file")
        validation_error = csv_upload_validation_error(upload)
        if validation_error:
            messages.error(request, validation_error)
            return redirect("sales:customer_return_import")
        text_file = uploaded_csv_text_file(upload)
        result = import_customer_returns_from_csv(
            text_file,
            request.user.id,
            can_import_amount=can_view_amount(request.user),
        )
        if result.success:
            messages.success(request, f"{result.message}，成功 {result.data['success_count']} 张")
            return redirect("sales:customer_return_list")
        return self.render_to_response(
            self.get_context_data(
                errors=result.data.get("errors", []),
                import_job_id=result.data.get("import_job_id"),
            )
        )


class CustomerReturnCreateView(LoginRequiredMixin, CreateView):
    model = CustomerReturn
    form_class = CustomerReturnForm
    template_name = "sales/customer_return_form.html"

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated:
            require_erp_permission(request.user, PermissionCode.SALES_PROCESS, "缺少销售单据处理权限")
        return super().dispatch(request, *args, **kwargs)

    def get_initial(self):
        initial = super().get_initial()
        sales_order = self._source_sales_order()
        if sales_order:
            initial["sales_order"] = sales_order
            initial["customer"] = sales_order.customer
        return initial

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["sales_order_queryset"] = _customer_return_sales_order_queryset(self.request.user)
        kwargs["customer_queryset"] = _filter_customer_queryset_for_user(Customer.objects.all(), self.request.user)
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["page_title"] = "新建客户退货"
        context["can_view_amount"] = can_view_amount(self.request.user)
        context["can_submit_for_approval"] = _can_process_sales(self.request.user)
        if "item_formset" in context:
            return context
        if self.request.POST:
            form = context.get("form")
            form_valid = form and form.is_valid()
            customer = form.cleaned_data.get("customer") if form_valid else None
            sales_order = form.cleaned_data.get("sales_order") if form_valid else None
            context["item_formset"] = CustomerReturnItemFormSet(
                self.request.POST,
                instance=self.object,
                customer=customer,
                sales_order=sales_order,
                require_ready=self.request.POST.get("action") == "submit",
                can_edit_amount=context["can_view_amount"],
            )
        else:
            source_item = self._source_sales_order_item()
            source_order = source_item.sales_order if source_item else self._source_sales_order()
            initial_items = []
            if source_item:
                initial_items.append(
                    {
                        "sales_order_item": source_item,
                        "material": source_item.finished_material,
                        "unit_price": source_item.unit_price,
                    }
                )
            context["item_formset"] = CustomerReturnItemFormSet(
                instance=self.object,
                customer=source_order.customer if source_order else None,
                sales_order=source_order,
                initial=initial_items,
                can_edit_amount=context["can_view_amount"],
            )
        return context

    def form_valid(self, form):
        submit_for_approval = self.request.POST.get("action") == "submit"
        if submit_for_approval:
            require_erp_permission(self.request.user, PermissionCode.SALES_PROCESS, "缺少销售单据处理权限")
        item_formset = CustomerReturnItemFormSet(
            self.request.POST,
            instance=self.object,
            customer=form.cleaned_data.get("customer"),
            sales_order=form.cleaned_data.get("sales_order"),
            require_ready=submit_for_approval,
            can_edit_amount=can_view_amount(self.request.user),
        )
        if not item_formset.is_valid():
            return self.render_to_response(
                self.get_context_data(form=form, item_formset=item_formset)
            )

        with transaction.atomic():
            self.object = form.save(commit=False)
            self.object.status = CustomerReturn.Status.PENDING_APPROVAL if submit_for_approval else CustomerReturn.Status.DRAFT
            self.object.save()
            item_formset.instance = self.object
            item_formset.save()
            recalculate_customer_return_total(self.object)

        messages.success(self.request, "客户退货单已保存")
        return redirect(self.get_success_url())

    def form_invalid(self, form):
        item_formset = CustomerReturnItemFormSet(
            self.request.POST,
            instance=self.object,
            can_edit_amount=can_view_amount(self.request.user),
        )
        return self.render_to_response(self.get_context_data(form=form, item_formset=item_formset))

    def get_success_url(self):
        return reverse("sales:customer_return_detail", kwargs={"pk": self.object.pk})

    def _source_sales_order(self):
        source_item = self._source_sales_order_item()
        if source_item:
            return source_item.sales_order
        sales_order_id = self.request.GET.get("sales_order")
        if not sales_order_id:
            return None
        return _customer_return_sales_order_queryset(self.request.user).filter(pk=sales_order_id).first()

    def _source_sales_order_item(self):
        source_item_id = self.request.GET.get("source_item") or self.request.GET.get("sales_order_item")
        if not source_item_id:
            return None
        allowed_order_ids = _customer_return_sales_order_queryset(self.request.user).values("id")
        item = (
            SalesOrderItem.objects.select_related("sales_order", "sales_order__customer", "finished_material")
            .filter(pk=source_item_id, sales_order_id__in=allowed_order_ids, shipped_qty__gt=0)
            .first()
        )
        if item and customer_returnable_qty(item) > 0:
            return item
        return None


class CustomerReturnDetailView(LoginRequiredMixin, DetailView):
    model = CustomerReturn
    template_name = "sales/customer_return_detail.html"
    context_object_name = "customer_return"

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated:
            require_any_erp_permission(request.user, CustomerReturnListView.view_permission_required, "缺少销售数据查看权限")
        return super().dispatch(request, *args, **kwargs)

    def get_queryset(self):
        return (
            _filter_customer_return_queryset_for_user(super().get_queryset(), self.request.user)
            .select_related("customer", "sales_order")
            .prefetch_related("items__material", "items__location", "items__sales_order_item")
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        can_process_sales = _can_process_sales(self.request.user)
        context["page_title"] = f"客户退货 {self.object.return_no}"
        context["can_view_amount"] = can_view_amount(self.request.user)
        context["can_edit"] = can_process_sales and self.object.status in [CustomerReturn.Status.DRAFT, CustomerReturn.Status.REJECTED]
        context["can_review"] = can_process_sales and self.object.status == CustomerReturn.Status.PENDING_APPROVAL
        context["can_void"] = can_process_sales and self.object.status in [
            CustomerReturn.Status.DRAFT,
            CustomerReturn.Status.PENDING_APPROVAL,
            CustomerReturn.Status.REJECTED,
        ]
        context["can_confirm_receipt"] = can_process_sales and self.object.status == CustomerReturn.Status.CONFIRMED
        context["attachment_panel"] = build_attachment_panel(
            self.request.user,
            "customer_return",
            self.object.id,
            self.object.return_no,
        )
        return context


class CustomerReturnSalesOrderItemsView(LoginRequiredMixin, View):
    def get(self, request):
        sales_order_id = request.GET.get("sales_order")
        if not sales_order_id:
            return JsonResponse({"items": []})
        sales_order = (
            _customer_return_sales_order_queryset(request.user)
            .filter(pk=sales_order_id)
            .select_related("customer")
            .first()
        )
        if not sales_order:
            return JsonResponse({"items": []})
        items = (
            SalesOrderItem.objects.select_related("finished_material")
            .filter(sales_order=sales_order, shipped_qty__gt=0)
            .order_by("line_no", "id")
        )
        return JsonResponse(
            {
                "customer": {
                    "id": sales_order.customer_id,
                    "name": sales_order.customer.customer_name,
                },
                "items": [_customer_return_sales_item_payload(item) for item in items],
            }
        )


class CustomerReturnPrintView(LoginRequiredMixin, DetailView):
    model = CustomerReturn
    template_name = "sales/customer_return_print.html"
    context_object_name = "customer_return"

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated:
            require_any_erp_permission(request.user, CustomerReturnListView.view_permission_required, "缺少销售数据查看权限")
        return super().dispatch(request, *args, **kwargs)

    def get_queryset(self):
        return (
            _filter_customer_return_queryset_for_user(super().get_queryset(), self.request.user)
            .select_related("customer", "sales_order")
            .prefetch_related("items__material", "items__location", "items__sales_order_item__sales_order")
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["page_title"] = f"打印客户退货 {self.object.return_no}"
        context["can_view_amount"] = can_view_amount(self.request.user)
        record_print_log(
            template_type="customer_return",
            source_doc_type="customer_return",
            source_doc_id=self.object.id,
            source_doc_no=self.object.return_no,
            printed_by_id=self.request.user.id,
        )
        return context


class CustomerReturnUpdateView(LoginRequiredMixin, View):
    editable_statuses = [CustomerReturn.Status.DRAFT, CustomerReturn.Status.REJECTED]

    def get(self, request, pk):
        require_erp_permission(request.user, PermissionCode.SALES_PROCESS, "缺少销售单据处理权限")
        customer_return = self._get_customer_return(request, pk)
        if not customer_return:
            return redirect("sales:customer_return_list")
        if customer_return.status not in self.editable_statuses:
            messages.error(request, "只有草稿或已驳回客户退货单可以编辑")
            return redirect("sales:customer_return_detail", pk=pk)
        form = CustomerReturnForm(
            instance=customer_return,
            sales_order_queryset=_customer_return_sales_order_queryset(request.user),
            customer_queryset=_filter_customer_queryset_for_user(Customer.objects.all(), request.user),
        )
        item_formset = CustomerReturnItemFormSet(
            instance=customer_return,
            customer=customer_return.customer,
            sales_order=customer_return.sales_order,
            can_edit_amount=can_view_amount(request.user),
        )
        return self._render(request, customer_return, form, item_formset)

    def post(self, request, pk):
        require_erp_permission(request.user, PermissionCode.SALES_PROCESS, "缺少销售单据处理权限")
        customer_return = self._get_customer_return(request, pk, for_update=True)
        if not customer_return:
            return redirect("sales:customer_return_list")
        if customer_return.status not in self.editable_statuses:
            messages.error(request, "只有草稿或已驳回客户退货单可以编辑")
            return redirect("sales:customer_return_detail", pk=pk)

        before_snapshot = _customer_return_snapshot(customer_return)
        form = CustomerReturnForm(
            request.POST,
            instance=customer_return,
            sales_order_queryset=_customer_return_sales_order_queryset(request.user),
            customer_queryset=_filter_customer_queryset_for_user(Customer.objects.all(), request.user),
        )
        submit_for_approval = request.POST.get("action") == "submit"
        if not form.is_valid():
            item_formset = CustomerReturnItemFormSet(
                request.POST,
                instance=customer_return,
                can_edit_amount=can_view_amount(request.user),
            )
            return self._render(request, customer_return, form, item_formset)
        item_formset = CustomerReturnItemFormSet(
            request.POST,
            instance=customer_return,
            customer=form.cleaned_data.get("customer"),
            sales_order=form.cleaned_data.get("sales_order"),
            require_ready=submit_for_approval,
            can_edit_amount=can_view_amount(request.user),
        )
        if not item_formset.is_valid():
            return self._render(request, customer_return, form, item_formset)

        with transaction.atomic():
            customer_return = form.save(commit=False)
            customer_return.status = CustomerReturn.Status.PENDING_APPROVAL if submit_for_approval else CustomerReturn.Status.DRAFT
            customer_return.save()
            item_formset.instance = customer_return
            item_formset.save()
            recalculate_customer_return_total(customer_return)
            after_snapshot = {
                **_customer_return_snapshot(customer_return),
                "operation_reason": optional_post_reason(request, default="页面编辑客户退货单"),
            }

        record_audit_log_from_request(
            request,
            "customer_return_update",
            "customer_return",
            customer_return.id,
            customer_return.return_no,
            before_snapshot=before_snapshot,
            after_snapshot=after_snapshot,
        )
        messages.success(request, "客户退货单已更新")
        return redirect("sales:customer_return_detail", pk=customer_return.pk)

    def _get_customer_return(self, request, pk, for_update=False):
        select_related = ("customer",) if for_update else ("customer", "sales_order")
        queryset = (
            _filter_customer_return_queryset_for_user(CustomerReturn.objects.all(), request.user)
            .select_related(*select_related)
            .prefetch_related("items__sales_order_item", "items__material", "items__location")
        )
        if for_update:
            queryset = queryset.select_for_update()
        try:
            return queryset.get(pk=pk)
        except CustomerReturn.DoesNotExist:
            messages.error(request, "客户退货单不存在或无权限操作")
            return None

    def _render(self, request, customer_return, form, item_formset):
        return render(
            request,
            "sales/customer_return_form.html",
            {
                "page_title": f"编辑客户退货 {customer_return.return_no}",
                "form": form,
                "item_formset": item_formset,
                "can_view_amount": can_view_amount(request.user),
                "can_submit_for_approval": _can_process_sales(request.user),
                "customer_return": customer_return,
                "is_edit": True,
            },
        )


class CustomerReturnApproveView(LoginRequiredMixin, View):
    def post(self, request, pk):
        require_erp_permission(request.user, PermissionCode.SALES_PROCESS, "缺少销售单据处理权限")
        verification_response = require_second_verify(request, "sales:customer_return_detail", pk)
        if verification_response:
            return verification_response
        try:
            with transaction.atomic():
                customer_return = _filter_customer_return_queryset_for_user(
                    CustomerReturn.objects.select_for_update(), request.user
                ).get(pk=pk)
                if customer_return.status != CustomerReturn.Status.PENDING_APPROVAL:
                    messages.error(request, "只有待审核客户退货单可以审核通过")
                    return redirect("sales:customer_return_detail", pk=pk)
                if not customer_return.items.exists():
                    messages.error(request, "客户退货单没有明细，不能审核通过")
                    return redirect("sales:customer_return_detail", pk=pk)
                before_snapshot = _customer_return_snapshot(customer_return)
                customer_return.status = CustomerReturn.Status.CONFIRMED
                customer_return.save(update_fields=["status"])
                after_snapshot = _customer_return_snapshot(customer_return)
        except CustomerReturn.DoesNotExist:
            messages.error(request, "客户退货单不存在或无权限操作")
            return redirect("sales:customer_return_list")
        record_audit_log_from_request(
            request, "customer_return_approve", "customer_return", pk, customer_return.return_no,
            before_snapshot=before_snapshot,
            after_snapshot={**after_snapshot, "operation_reason": "审核通过客户退货单"},
        )
        messages.success(request, "客户退货单已审核通过，可以确认退货入库")
        return redirect("sales:customer_return_detail", pk=pk)


class CustomerReturnRejectView(LoginRequiredMixin, View):
    def post(self, request, pk):
        require_erp_permission(request.user, PermissionCode.SALES_PROCESS, "缺少销售单据处理权限")
        reason, reason_response = require_post_reason(
            request, "sales:customer_return_detail", pk,
            field_names=("reject_reason", "reason"), message="请填写客户退货单驳回原因",
        )
        if reason_response:
            return reason_response
        try:
            with transaction.atomic():
                customer_return = _filter_customer_return_queryset_for_user(
                    CustomerReturn.objects.select_for_update(), request.user
                ).get(pk=pk)
                if customer_return.status != CustomerReturn.Status.PENDING_APPROVAL:
                    messages.error(request, "只有待审核客户退货单可以驳回")
                    return redirect("sales:customer_return_detail", pk=pk)
                before_snapshot = _customer_return_snapshot(customer_return)
                customer_return.status = CustomerReturn.Status.REJECTED
                customer_return.save(update_fields=["status"])
                after_snapshot = _customer_return_snapshot(customer_return)
        except CustomerReturn.DoesNotExist:
            messages.error(request, "客户退货单不存在或无权限操作")
            return redirect("sales:customer_return_list")
        record_audit_log_from_request(
            request, "customer_return_reject", "customer_return", pk, customer_return.return_no,
            before_snapshot=before_snapshot,
            after_snapshot={**after_snapshot, "operation_reason": reason},
        )
        messages.success(request, "客户退货单已驳回，可修改后重新提交审核")
        return redirect("sales:customer_return_detail", pk=pk)


class CustomerReturnVoidView(LoginRequiredMixin, View):
    voidable_statuses = [CustomerReturn.Status.DRAFT, CustomerReturn.Status.PENDING_APPROVAL, CustomerReturn.Status.REJECTED]

    def post(self, request, pk):
        require_erp_permission(request.user, PermissionCode.SALES_PROCESS, "缺少销售单据处理权限")
        verification_response = require_second_verify(request, "sales:customer_return_detail", pk)
        if verification_response:
            return verification_response
        reason, reason_response = require_post_reason(
            request,
            "sales:customer_return_detail",
            pk,
            field_names=("void_reason", "reason"),
            message="请填写客户退货单作废原因",
        )
        if reason_response:
            return reason_response
        try:
            with transaction.atomic():
                customer_return = (
                    _filter_customer_return_queryset_for_user(CustomerReturn.objects.select_for_update(), request.user)
                    .prefetch_related("items__material", "items__sales_order_item")
                    .get(pk=pk)
                )
                if customer_return.status not in self.voidable_statuses:
                    messages.error(request, "只有草稿、待审核或已驳回客户退货单可以作废")
                    return redirect("sales:customer_return_detail", pk=pk)
                before_snapshot = _customer_return_snapshot(customer_return)
                customer_return.status = CustomerReturn.Status.VOIDED
                customer_return.save(update_fields=["status"])
                after_snapshot = _customer_return_snapshot(customer_return)
        except CustomerReturn.DoesNotExist:
            messages.error(request, "客户退货单不存在或无权限操作")
            return redirect("sales:customer_return_list")

        record_audit_log_from_request(
            request,
            "customer_return_void",
            "customer_return",
            customer_return.id,
            customer_return.return_no,
            before_snapshot=before_snapshot,
            after_snapshot={**after_snapshot, "operation_reason": reason},
        )
        messages.success(request, "客户退货单已作废")
        return redirect("sales:customer_return_detail", pk=pk)


class CustomerReturnConfirmReceiptView(LoginRequiredMixin, View):
    def post(self, request, pk):
        require_erp_permission(request.user, PermissionCode.SALES_PROCESS, "缺少销售单据处理权限")
        verification_response = require_second_verify(request, "sales:customer_return_detail", pk)
        if verification_response:
            return verification_response
        if not _filter_customer_return_queryset_for_user(CustomerReturn.objects.all(), request.user).filter(pk=pk).exists():
            messages.error(request, "客户退货单不存在或无权限操作")
            return redirect("sales:customer_return_list")
        result = confirm_customer_return_receipt(pk, request.user.id, f"customer-return-in:{pk}")
        if result.success:
            record_audit_log_from_request(request, "customer_return_confirm_receipt", "customer_return", pk, after_snapshot=result.data)
            messages.success(request, result.message)
        else:
            messages.error(request, result.message or result.error_code or "客户退货入库确认失败")
        return redirect("sales:customer_return_detail", pk=pk)


class SampleLoanListView(ErpListView):
    model = SampleLoan
    page_title = "借样"
    view_permission_required = (PermissionCode.SALES_VIEW, PermissionCode.SALES_PROCESS, PermissionCode.SALES_VIEW_ALL)
    permission_denied_message = "缺少销售数据查看权限"
    create_url_name = "sales:sample_loan_create"
    create_permission_required = PermissionCode.SALES_PROCESS
    detail_url_name = "sales:sample_loan_detail"
    columns = (
        ("借样单号", "sample_loan_no"),
        ("客户", "customer.customer_name"),
        ("借出日期", "loan_date"),
        ("预计归还", "expected_return_date"),
        ("状态", "get_status_display"),
        ("逾期状态", "get_overdue_status_display"),
    )
    ordering = ["-loan_date", "-id"]
    page_actions = (
        ("导出CSV", "sales:sample_loan_export", ""),
        ("下载导入模板", "sales:sample_loan_import_template", ""),
        ("导入CSV", "sales:sample_loan_import", "primary"),
    )
    page_action_permissions = {
        "sales:sample_loan_import_template": PermissionCode.SALES_PROCESS,
        "sales:sample_loan_import": PermissionCode.SALES_PROCESS,
    }
    search_fields = ("sample_loan_no", "customer__customer_name")
    status_filter_field = "status"
    field_filters = (
        {"label": "借样单号", "param": "sample_loan_no", "field": "sample_loan_no", "placeholder": "借样单号"},
        {"label": "客户", "param": "customer_name", "field": "customer__customer_name", "placeholder": "客户名称"},
        {
            "label": "逾期状态",
            "param": "overdue_status",
            "field": "overdue_status",
            "lookup": "exact",
            "type": "select",
            "choices": SampleLoan.OverdueStatus.choices,
        },
        {"label": "物料编码", "param": "material_code", "field": "items__material__material_code", "placeholder": "借样物料编码", "distinct": True},
        {"label": "物料名称", "param": "material_name", "field": "items__material__material_name", "placeholder": "借样物料名称", "distinct": True},
        {"label": "型号", "param": "material_spec", "field": "items__material__spec", "placeholder": "规格型号", "distinct": True},
    )

    def get_queryset(self):
        return _filter_sample_loan_queryset_for_user(super().get_queryset(), self.request.user).select_related("customer")

    def get_scope_filter_options(self):
        can_process = _can_process_sales(self.request.user)
        return (
            {"value": "todo", "label": "待处理", "default": can_process},
            {"value": "all", "label": "全部", "default": not can_process},
            {"value": "overdue", "label": "已逾期"},
        )

    def apply_scope_filter(self, queryset, scope_value: str):
        if scope_value == "todo":
            return queryset.filter(
                status__in=[
                    SampleLoan.Status.PENDING_APPROVAL,
                    SampleLoan.Status.OUT,
                    SampleLoan.Status.PART_RETURNED,
                    SampleLoan.Status.PART_SOLD,
                ]
            )
        if scope_value == "overdue":
            return queryset.filter(overdue_status=SampleLoan.OverdueStatus.OVERDUE)
        return queryset


class SampleLoanExportView(SalesCsvExportView):
    module = "sample_loans"
    list_view_class = SampleLoanListView
    ordering = ("-loan_date", "-id")
    select_related = ("customer",)

    def apply_scope(self, queryset):
        return _filter_sample_loan_queryset_for_user(queryset, self.request.user)


class SampleLoanMaterialOptionsView(LoginRequiredMixin, View):
    def get(self, request):
        require_any_erp_permission(request.user, SampleLoanListView.view_permission_required, "缺少销售数据查看权限")
        keyword = request.GET.get("q", "").strip()
        if not keyword:
            return JsonResponse({"items": []})

        materials = (
            Material.objects.filter(
                status=Material.MaterialStatus.ACTIVE,
                material_type=Material.MaterialType.FINISHED,
            )
            .filter(
                Q(material_code__icontains=keyword)
                | Q(material_name__icontains=keyword)
                | Q(spec__icontains=keyword)
            )
            .order_by("material_code")[:20]
        )
        material_ids = [material.id for material in materials]
        batches = (
            InventoryBatch.objects.select_related("material", "location")
            .filter(
                material_id__in=material_ids,
                batch_status=InventoryBatch.BatchStatus.IN_STOCK,
                remaining_qty__gt=0,
            )
            .order_by("material_id", "location__location_code", "received_at", "batch_no")
        )
        batches_by_material = {}
        for batch in batches:
            batches_by_material.setdefault(batch.material_id, []).append(_sample_loan_batch_payload(batch))
        return JsonResponse({"items": [_sample_loan_material_payload(material, batches_by_material.get(material.id, [])) for material in materials]})


class SampleLoanImportTemplateView(LoginRequiredMixin, View):
    def get(self, request):
        require_erp_permission(request.user, PermissionCode.SALES_PROCESS, "缺少销售单据处理权限")
        output = StringIO()
        writer = csv.writer(output)
        writer.writerows(SAMPLE_LOAN_IMPORT_TEMPLATE_ROWS)
        response = HttpResponse("\ufeff" + output.getvalue(), content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = 'attachment; filename="sample_loan_import_template.csv"'
        return response


class SampleLoanImportView(LoginRequiredMixin, TemplateView):
    template_name = "masterdata/csv_import.html"

    def dispatch(self, request, *args, **kwargs):
        require_erp_permission(request.user, PermissionCode.SALES_PROCESS, "缺少销售单据处理权限")
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["page_title"] = "导入借样单"
        context["list_url_name"] = "sales:sample_loan_list"
        context["template_url_name"] = "sales:sample_loan_import_template"
        return context

    def post(self, request):
        upload = request.FILES.get("import_file")
        validation_error = csv_upload_validation_error(upload)
        if validation_error:
            messages.error(request, validation_error)
            return redirect("sales:sample_loan_import")
        text_file = uploaded_csv_text_file(upload)
        result = import_sample_loans_from_csv(text_file, request.user.id)
        if result.success:
            messages.success(request, f"{result.message}，成功 {result.data['success_count']} 张")
            return redirect("sales:sample_loan_list")
        return self.render_to_response(
            self.get_context_data(
                errors=result.data.get("errors", []),
                import_job_id=result.data.get("import_job_id"),
            )
        )


class SampleLoanReturnListView(ErpListView):
    model = SampleLoanReturn
    page_title = "借样归还"
    view_permission_required = (PermissionCode.SALES_VIEW, PermissionCode.SALES_PROCESS, PermissionCode.SALES_VIEW_ALL)
    permission_denied_message = "缺少销售数据查看权限"
    detail_url_name = "sales:sample_loan_return_detail"
    columns = (
        ("归还单号", "sample_return_no"),
        ("借样单号", "sample_loan.sample_loan_no"),
        ("客户", "customer.customer_name"),
        ("归还日期", "return_date"),
        ("状态", "get_status_display"),
    )
    ordering = ["-return_date", "-id"]
    page_actions = (
        ("导出CSV", "sales:sample_loan_return_export", ""),
        ("按客户登记归还", "sales:sample_loan_outstanding", "primary"),
    )
    page_action_permissions = {
        "sales:sample_loan_outstanding": PermissionCode.SALES_PROCESS,
    }
    search_fields = ("sample_return_no", "sample_loan__sample_loan_no", "customer__customer_name")
    status_filter_field = "status"
    field_filters = (
        {"label": "归还单号", "param": "sample_return_no", "field": "sample_return_no", "placeholder": "归还单号"},
        {"label": "借样单号", "param": "sample_loan_no", "field": "sample_loan__sample_loan_no", "placeholder": "借样单号"},
        {"label": "客户", "param": "customer_name", "field": "customer__customer_name", "placeholder": "客户名称"},
        {"label": "物料编码", "param": "material_code", "field": "items__material__material_code", "placeholder": "归还物料编码", "distinct": True},
        {"label": "型号", "param": "material_spec", "field": "items__material__spec", "placeholder": "规格型号", "distinct": True},
    )

    def get_queryset(self):
        return _filter_sample_return_queryset_for_user(super().get_queryset(), self.request.user).select_related("sample_loan", "customer")

    def get_scope_filter_options(self):
        can_process = _can_process_sales(self.request.user)
        return (
            {"value": "todo", "label": "待确认", "default": can_process},
            {"value": "all", "label": "全部", "default": not can_process},
        )

    def apply_scope_filter(self, queryset, scope_value: str):
        if scope_value == "todo":
            return queryset.filter(status=SampleLoanReturn.Status.PENDING_CONFIRM)
        return queryset


class SampleLoanOutstandingView(LoginRequiredMixin, TemplateView):
    template_name = "sales/sample_loan_outstanding.html"
    active_statuses = [
        SampleLoan.Status.OUT,
        SampleLoan.Status.PART_RETURNED,
        SampleLoan.Status.PART_SOLD,
        SampleLoan.Status.SOLD,
    ]

    def dispatch(self, request, *args, **kwargs):
        require_any_erp_permission(request.user, SampleLoanReturnListView.view_permission_required, "缺少销售数据查看权限")
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        selected_customer_id = self.request.GET.get("customer", "").strip()
        loans = (
            _filter_sample_loan_queryset_for_user(SampleLoan.objects.all(), self.request.user)
            .filter(status__in=self.active_statuses)
            .select_related("customer")
            .prefetch_related("items__material", "items__batch", "items__location")
            .order_by("customer__customer_name", "-loan_date", "-id")
        )
        customer_rows = {}
        detail_rows = []
        for loan in loans:
            customer_row = customer_rows.setdefault(
                loan.customer_id,
                {
                    "customer": loan.customer,
                    "loan_count": 0,
                    "loan_ids": set(),
                    "open_qty": Decimal("0"),
                    "sold_qty": Decimal("0"),
                    "earliest_return_date": None,
                    "overdue_count": 0,
                },
            )
            customer_row["loan_ids"].add(loan.id)
            if loan.overdue_status == SampleLoan.OverdueStatus.OVERDUE:
                customer_row["overdue_count"] += 1
            for item in loan.items.all():
                open_qty = item.loan_qty - item.returned_qty - item.sold_qty
                if open_qty <= 0 and item.sold_qty <= 0:
                    continue
                return_date = item.expected_return_date or loan.expected_return_date
                customer_row["open_qty"] += max(open_qty, Decimal("0"))
                customer_row["sold_qty"] += item.sold_qty
                if return_date and (
                    customer_row["earliest_return_date"] is None
                    or return_date < customer_row["earliest_return_date"]
                ):
                    customer_row["earliest_return_date"] = return_date
                if selected_customer_id and str(loan.customer_id) == selected_customer_id:
                    detail_rows.append(
                        {
                            "loan": loan,
                            "item": item,
                            "open_qty": max(open_qty, Decimal("0")),
                            "return_date": return_date,
                        }
                    )
        for row in customer_rows.values():
            row["loan_count"] = len(row["loan_ids"])
        context["page_title"] = "按客户登记借样归还"
        context["customer_rows"] = sorted(customer_rows.values(), key=lambda row: row["customer"].customer_name)
        context["selected_customer_id"] = selected_customer_id
        context["detail_rows"] = detail_rows
        context["can_process_sales"] = _can_process_sales(self.request.user)
        return context


class SampleLoanReturnExportView(SalesCsvExportView):
    module = "sample_loan_returns"
    list_view_class = SampleLoanReturnListView
    ordering = ("-return_date", "-id")
    select_related = ("sample_loan", "customer")

    def apply_scope(self, queryset):
        return _filter_sample_return_queryset_for_user(queryset, self.request.user)


class SampleLoanCreateView(LoginRequiredMixin, CreateView):
    model = SampleLoan
    form_class = SampleLoanForm
    template_name = "sales/sample_loan_form.html"

    def dispatch(self, request, *args, **kwargs):
        require_erp_permission(request.user, PermissionCode.SALES_PROCESS, "缺少销售单据处理权限")
        return super().dispatch(request, *args, **kwargs)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["customer_queryset"] = _filter_customer_queryset_for_user(Customer.objects.all(), self.request.user)
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["page_title"] = "新建借样单"
        if self.request.POST:
            context["item_formset"] = SampleLoanItemFormSet(self.request.POST, instance=self.object)
        else:
            context["item_formset"] = SampleLoanItemFormSet(instance=self.object)
        return context

    def form_valid(self, form):
        context = self.get_context_data(form=form)
        item_formset = context["item_formset"]
        if not item_formset.is_valid():
            return self.render_to_response(context)

        with transaction.atomic():
            self.object = form.save(commit=False, user=self.request.user)
            self.object.status = SampleLoan.Status.PENDING_APPROVAL
            self.object.save()
            item_formset.instance = self.object
            item_formset.save()

        messages.success(self.request, "借样单已保存")
        return redirect(self.get_success_url())

    def get_success_url(self):
        return reverse("sales:sample_loan_detail", kwargs={"pk": self.object.pk})


class SampleLoanDetailView(LoginRequiredMixin, DetailView):
    model = SampleLoan
    template_name = "sales/sample_loan_detail.html"
    context_object_name = "loan"

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated:
            require_any_erp_permission(request.user, SampleLoanListView.view_permission_required, "缺少销售数据查看权限")
        return super().dispatch(request, *args, **kwargs)

    def get_queryset(self):
        return (
            _filter_sample_loan_queryset_for_user(super().get_queryset(), self.request.user)
            .select_related("customer", "created_by")
            .prefetch_related(
                "items__material",
                "items__batch",
                "items__location",
                "returns__items__material",
                "returns__items__location",
            )
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        can_process_sales = _can_process_sales(self.request.user)
        context["page_title"] = f"借样 {self.object.sample_loan_no}"
        context["can_add_item"] = can_process_sales and self.object.status == SampleLoan.Status.PENDING_APPROVAL
        context["can_process_sales"] = can_process_sales
        context["can_confirm_out"] = can_process_sales and self.object.status == SampleLoan.Status.PENDING_APPROVAL
        context["can_quick_confirm_out"] = context["can_confirm_out"] and all(item.batch_id and item.location_id for item in self.object.items.all())
        context["can_view_amount"] = can_view_amount(self.request.user)
        context["can_convert_to_sales"] = context["can_view_amount"] and can_process_sales and self.object.status in [
            SampleLoan.Status.OUT,
            SampleLoan.Status.PART_RETURNED,
            SampleLoan.Status.PART_SOLD,
        ]
        context["can_create_return"] = can_process_sales and self.object.status in [
            SampleLoan.Status.OUT,
            SampleLoan.Status.PART_RETURNED,
            SampleLoan.Status.PART_SOLD,
        ]
        context["convertible_items"] = [
            {"item": item, "available_qty": item.loan_qty - item.returned_qty - item.sold_qty}
            for item in self.object.items.all()
            if item.loan_qty - item.returned_qty - item.sold_qty > 0
        ]
        context["allocation_rows"] = _sample_loan_allocation_rows(self.object.items.all()) if context["can_confirm_out"] else []
        context["item_formset"] = SampleLoanItemFormSet(instance=self.object)
        context["attachment_panel"] = build_attachment_panel(
            self.request.user,
            "sample_loan",
            self.object.id,
            self.object.sample_loan_no,
        )
        return context


class SampleLoanPrintView(LoginRequiredMixin, DetailView):
    model = SampleLoan
    template_name = "sales/sample_loan_print.html"
    context_object_name = "loan"

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated:
            require_any_erp_permission(request.user, SampleLoanListView.view_permission_required, "缺少销售数据查看权限")
        return super().dispatch(request, *args, **kwargs)

    def get_queryset(self):
        return (
            _filter_sample_loan_queryset_for_user(super().get_queryset(), self.request.user)
            .select_related("customer", "created_by")
            .prefetch_related("items__material", "items__batch", "items__location")
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["page_title"] = f"打印借样单 {self.object.sample_loan_no}"
        record_print_log(
            template_type="sample_loan",
            source_doc_type="sample_loan",
            source_doc_id=self.object.id,
            source_doc_no=self.object.sample_loan_no,
            printed_by_id=self.request.user.id,
        )
        return context


class SampleLoanItemCreateView(LoginRequiredMixin, View):
    def post(self, request, pk):
        require_erp_permission(request.user, PermissionCode.SALES_PROCESS, "缺少销售单据处理权限")
        from decimal import Decimal, InvalidOperation

        try:
            loan = _filter_sample_loan_queryset_for_user(SampleLoan.objects.all(), request.user).get(pk=pk)
        except SampleLoan.DoesNotExist:
            messages.error(request, "借样单不存在")
            return redirect("sales:sample_loan_list")

        if loan.status != SampleLoan.Status.PENDING_APPROVAL:
            messages.error(request, "只有待审核借样单可以新增明细")
            return redirect("sales:sample_loan_detail", pk=pk)

        material_id = request.POST.get("material") or request.POST.get("items-0-material")
        material_search = request.POST.get("material_search") or request.POST.get("items-0-material_search")
        batch_id = request.POST.get("batch") or request.POST.get("items-0-batch") or None
        location_id = request.POST.get("location") or request.POST.get("items-0-location") or None
        remark = request.POST.get("remark") or request.POST.get("items-0-remark") or ""
        expected_return_date = parse_user_date(
            request.POST.get("expected_return_date") or request.POST.get("items-0-expected_return_date"),
            default=loan.expected_return_date,
        )
        try:
            loan_qty = Decimal(request.POST.get("loan_qty") or request.POST.get("items-0-loan_qty") or "")
        except (InvalidOperation, TypeError):
            messages.error(request, "借出数量必须正确填写")
            return redirect("sales:sample_loan_detail", pk=pk)

        if not material_id and material_search:
            material = _material_from_search(material_search)
            material_id = material.id if material else None

        if not material_id or loan_qty <= 0:
            messages.error(request, "样品物料和借出数量必须正确填写")
            return redirect("sales:sample_loan_detail", pk=pk)
        if batch_id:
            from inventory.models import InventoryBatch

            batch = InventoryBatch.objects.filter(id=batch_id).first()
            if not batch or batch.material_id != int(material_id):
                messages.error(request, "批次物料必须与借样物料一致")
                return redirect("sales:sample_loan_detail", pk=pk)
            if location_id and batch.location_id != int(location_id):
                messages.error(request, "库位必须与批次库位一致")
                return redirect("sales:sample_loan_detail", pk=pk)
            if batch.remaining_qty < loan_qty:
                messages.error(request, "借样数量不能超过批次剩余数量")
                return redirect("sales:sample_loan_detail", pk=pk)
            location_id = batch.location_id

        existing_line_no = loan.items.order_by("-line_no").values_list("line_no", flat=True).first() or 0
        SampleLoanItem.objects.create(
            sample_loan=loan,
            line_no=existing_line_no + 1,
            material_id=material_id,
            loan_qty=loan_qty,
            expected_return_date=expected_return_date,
            batch_id=batch_id,
            location_id=location_id,
            line_status=SampleLoanItem.LineStatus.OUT,
            remark=remark,
        )
        messages.success(request, "借样明细已新增")
        return redirect("sales:sample_loan_detail", pk=pk)


class SampleLoanConfirmOutView(LoginRequiredMixin, View):
    def post(self, request, pk):
        require_erp_permission(request.user, PermissionCode.SALES_PROCESS, "缺少销售单据处理权限")
        verification_response = require_second_verify(request, "sales:sample_loan_detail", pk)
        if verification_response:
            return verification_response
        if not _filter_sample_loan_queryset_for_user(SampleLoan.objects.all(), request.user).filter(pk=pk).exists():
            messages.error(request, "借样单不存在或无权限操作")
            return redirect("sales:sample_loan_list")
        allocation_response = _apply_sample_loan_batch_allocation(request, pk)
        if allocation_response:
            return allocation_response
        result = confirm_sample_loan_out(pk, request.user.id, f"sample-out:{pk}")
        if result.success:
            record_audit_log_from_request(request, "sample_loan_confirm_out", "sample_loan", pk, after_snapshot=result.data)
            messages.success(request, result.message)
        else:
            messages.error(request, result.message or result.error_code or "借样出库确认失败")
        return redirect("sales:sample_loan_detail", pk=pk)


class SampleLoanConvertToSalesView(LoginRequiredMixin, View):
    def post(self, request, pk):
        require_erp_permission(request.user, PermissionCode.SALES_PROCESS, "缺少销售单据处理权限")
        require_erp_permission(request.user, PermissionCode.FINANCE_VIEW_AMOUNT, "缺少金额查看权限，不能执行借样转销售")
        from decimal import Decimal, InvalidOperation

        try:
            if not _filter_sample_loan_queryset_for_user(SampleLoan.objects.all(), request.user).filter(pk=pk).exists():
                messages.error(request, "借样单不存在或无权限操作")
                return redirect("sales:sample_loan_list")
            sample_loan_item_id = int(request.POST.get("sample_loan_item", ""))
            convert_qty = Decimal(request.POST.get("convert_qty", ""))
            unit_price = Decimal(request.POST.get("unit_price", ""))
        except (TypeError, ValueError, InvalidOperation):
            messages.error(request, "借样明细、转销售数量和单价必须正确填写")
            return redirect("sales:sample_loan_detail", pk=pk)

        result = convert_sample_loan_item_to_sales_order(
            sample_loan_item_id,
            convert_qty,
            unit_price,
            request.user.id,
            f"sample-to-sales:{sample_loan_item_id}:{convert_qty}:{unit_price}",
        )
        if result.success:
            messages.success(request, result.message)
            return redirect("sales:sales_order_detail", pk=result.data["sales_order_id"])
        messages.error(request, result.message or result.error_code or "借样转销售失败")
        return redirect("sales:sample_loan_detail", pk=pk)


class SampleLoanReturnCreateView(LoginRequiredMixin, View):
    def get(self, request, pk):
        require_erp_permission(request.user, PermissionCode.SALES_PROCESS, "缺少销售单据处理权限")
        loan = self._get_loan(request, pk)
        if not loan:
            return redirect("sales:sample_loan_list")
        if loan.status not in [SampleLoan.Status.OUT, SampleLoan.Status.PART_RETURNED, SampleLoan.Status.PART_SOLD]:
            messages.error(request, "只有已出库、部分归还或部分转销售借样单可以登记归还")
            return redirect("sales:sample_loan_detail", pk=pk)
        form = SampleLoanReturnForm(sample_loan=loan)
        item_formset = SampleLoanReturnItemFormSet(sample_loan=loan)
        return self._render(request, loan, None, form, item_formset)

    def post(self, request, pk):
        require_erp_permission(request.user, PermissionCode.SALES_PROCESS, "缺少销售单据处理权限")
        loan = self._get_loan(request, pk)
        if not loan:
            return redirect("sales:sample_loan_list")
        if loan.status not in [SampleLoan.Status.OUT, SampleLoan.Status.PART_RETURNED, SampleLoan.Status.PART_SOLD]:
            messages.error(request, "只有已出库、部分归还或部分转销售借样单可以登记归还")
            return redirect("sales:sample_loan_detail", pk=pk)
        submit_for_confirm = request.POST.get("action") == "submit"
        form = SampleLoanReturnForm(request.POST, sample_loan=loan)
        item_formset = SampleLoanReturnItemFormSet(
            request.POST,
            sample_loan=loan,
            require_ready=submit_for_confirm,
        )
        if not form.is_valid() or not item_formset.is_valid():
            return self._render(request, loan, None, form, item_formset)

        with transaction.atomic():
            sample_return = form.save(commit=False)
            sample_return.status = SampleLoanReturn.Status.PENDING_CONFIRM if submit_for_confirm else SampleLoanReturn.Status.DRAFT
            sample_return.save()
            item_formset.instance = sample_return
            item_formset.save()

        messages.success(request, "借样归还单已保存")
        return redirect("sales:sample_loan_return_detail", pk=sample_return.pk)

    def _get_loan(self, request, pk):
        try:
            return _filter_sample_loan_queryset_for_user(SampleLoan.objects.prefetch_related("items"), request.user).get(pk=pk)
        except SampleLoan.DoesNotExist:
            messages.error(request, "借样单不存在或无权限操作")
            return None

    def _render(self, request, loan, sample_return, form, item_formset):
        return render(
            request,
            "sales/sample_loan_return_form.html",
            {
                "page_title": f"登记借样归还 {loan.sample_loan_no}",
                "loan": loan,
                "sample_return": sample_return,
                "form": form,
                "item_formset": item_formset,
                "can_submit_for_approval": _can_process_sales(request.user),
            },
        )


class SampleLoanReturnDetailView(LoginRequiredMixin, DetailView):
    model = SampleLoanReturn
    template_name = "sales/sample_loan_return_detail.html"
    context_object_name = "sample_return"

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated:
            require_any_erp_permission(request.user, SampleLoanReturnListView.view_permission_required, "缺少销售数据查看权限")
        return super().dispatch(request, *args, **kwargs)

    def get_queryset(self):
        return (
            _filter_sample_return_queryset_for_user(super().get_queryset(), self.request.user)
            .select_related("sample_loan", "customer")
            .prefetch_related("items__sample_loan_item", "items__material", "items__location")
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        can_process_sales = _can_process_sales(self.request.user)
        context["page_title"] = f"借样归还 {self.object.sample_return_no}"
        context["can_edit"] = can_process_sales and self.object.status == SampleLoanReturn.Status.DRAFT
        context["can_void"] = can_process_sales and self.object.status in [SampleLoanReturn.Status.DRAFT, SampleLoanReturn.Status.PENDING_CONFIRM]
        context["can_confirm"] = can_process_sales and self.object.status == SampleLoanReturn.Status.PENDING_CONFIRM
        context["attachment_panel"] = build_attachment_panel(
            self.request.user,
            "sample_loan_return",
            self.object.id,
            self.object.sample_return_no,
        )
        return context


class SampleLoanReturnPrintView(LoginRequiredMixin, DetailView):
    model = SampleLoanReturn
    template_name = "sales/sample_loan_return_print.html"
    context_object_name = "sample_return"

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated:
            require_any_erp_permission(request.user, SampleLoanReturnListView.view_permission_required, "缺少销售数据查看权限")
        return super().dispatch(request, *args, **kwargs)

    def get_queryset(self):
        return (
            _filter_sample_return_queryset_for_user(super().get_queryset(), self.request.user)
            .select_related("sample_loan", "customer")
            .prefetch_related("items__sample_loan_item", "items__material", "items__location")
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["page_title"] = f"打印借样归还 {self.object.sample_return_no}"
        record_print_log(
            template_type="sample_loan_return",
            source_doc_type="sample_loan_return",
            source_doc_id=self.object.id,
            source_doc_no=self.object.sample_return_no,
            printed_by_id=self.request.user.id,
        )
        return context


class SampleLoanReturnUpdateView(LoginRequiredMixin, View):
    def get(self, request, pk):
        require_erp_permission(request.user, PermissionCode.SALES_PROCESS, "缺少销售单据处理权限")
        sample_return = self._get_sample_return(request, pk)
        if not sample_return:
            return redirect("sales:sample_loan_list")
        if sample_return.status != SampleLoanReturn.Status.DRAFT:
            messages.error(request, "只有草稿借样归还单可以编辑")
            return redirect("sales:sample_loan_return_detail", pk=pk)
        form = SampleLoanReturnForm(instance=sample_return, sample_loan=sample_return.sample_loan)
        item_formset = SampleLoanReturnItemFormSet(instance=sample_return, sample_loan=sample_return.sample_loan)
        return self._render(request, sample_return, form, item_formset)

    def post(self, request, pk):
        require_erp_permission(request.user, PermissionCode.SALES_PROCESS, "缺少销售单据处理权限")
        sample_return = self._get_sample_return(request, pk, for_update=True)
        if not sample_return:
            return redirect("sales:sample_loan_list")
        if sample_return.status != SampleLoanReturn.Status.DRAFT:
            messages.error(request, "只有草稿借样归还单可以编辑")
            return redirect("sales:sample_loan_return_detail", pk=pk)

        before_snapshot = _sample_return_snapshot(sample_return)
        submit_for_confirm = request.POST.get("action") == "submit"
        form = SampleLoanReturnForm(request.POST, instance=sample_return, sample_loan=sample_return.sample_loan)
        item_formset = SampleLoanReturnItemFormSet(
            request.POST,
            instance=sample_return,
            sample_loan=sample_return.sample_loan,
            require_ready=submit_for_confirm,
        )
        if not form.is_valid() or not item_formset.is_valid():
            return self._render(request, sample_return, form, item_formset)

        with transaction.atomic():
            sample_return = form.save(commit=False)
            sample_return.status = SampleLoanReturn.Status.PENDING_CONFIRM if submit_for_confirm else SampleLoanReturn.Status.DRAFT
            sample_return.save()
            item_formset.instance = sample_return
            item_formset.save()
            after_snapshot = {
                **_sample_return_snapshot(sample_return),
                "operation_reason": optional_post_reason(request, default="页面编辑借样归还单"),
            }

        record_audit_log_from_request(
            request,
            "sample_return_update",
            "sample_loan_return",
            sample_return.id,
            sample_return.sample_return_no,
            before_snapshot=before_snapshot,
            after_snapshot=after_snapshot,
        )
        messages.success(request, "借样归还单已更新")
        return redirect("sales:sample_loan_return_detail", pk=sample_return.pk)

    def _get_sample_return(self, request, pk, for_update=False):
        queryset = (
            _filter_sample_return_queryset_for_user(SampleLoanReturn.objects.all(), request.user)
            .select_related("sample_loan", "customer")
            .prefetch_related("items__sample_loan_item", "items__material", "items__location")
        )
        if for_update:
            queryset = queryset.select_for_update()
        try:
            return queryset.get(pk=pk)
        except SampleLoanReturn.DoesNotExist:
            messages.error(request, "借样归还单不存在或无权限操作")
            return None

    def _render(self, request, sample_return, form, item_formset):
        return render(
            request,
            "sales/sample_loan_return_form.html",
            {
                "page_title": f"编辑借样归还 {sample_return.sample_return_no}",
                "loan": sample_return.sample_loan,
                "sample_return": sample_return,
                "form": form,
                "item_formset": item_formset,
                "can_submit_for_approval": _can_process_sales(request.user),
                "is_edit": True,
            },
        )


class SampleLoanReturnVoidView(LoginRequiredMixin, View):
    def post(self, request, pk):
        require_erp_permission(request.user, PermissionCode.SALES_PROCESS, "缺少销售单据处理权限")
        verification_response = require_second_verify(request, "sales:sample_loan_return_detail", pk)
        if verification_response:
            return verification_response
        reason, reason_response = require_post_reason(
            request,
            "sales:sample_loan_return_detail",
            pk,
            field_names=("void_reason", "reason"),
            message="请填写借样归还单作废原因",
        )
        if reason_response:
            return reason_response
        try:
            with transaction.atomic():
                sample_return = (
                    _filter_sample_return_queryset_for_user(SampleLoanReturn.objects.select_for_update(), request.user)
                    .prefetch_related("items__sample_loan_item", "items__material")
                    .get(pk=pk)
                )
                if sample_return.status not in [SampleLoanReturn.Status.DRAFT, SampleLoanReturn.Status.PENDING_CONFIRM]:
                    messages.error(request, "只有草稿或待确认借样归还单可以作废")
                    return redirect("sales:sample_loan_return_detail", pk=pk)
                before_snapshot = _sample_return_snapshot(sample_return)
                sample_return.status = SampleLoanReturn.Status.VOIDED
                sample_return.save(update_fields=["status"])
                after_snapshot = _sample_return_snapshot(sample_return)
        except SampleLoanReturn.DoesNotExist:
            messages.error(request, "借样归还单不存在或无权限操作")
            return redirect("sales:sample_loan_list")

        record_audit_log_from_request(
            request,
            "sample_return_void",
            "sample_loan_return",
            sample_return.id,
            sample_return.sample_return_no,
            before_snapshot=before_snapshot,
            after_snapshot={**after_snapshot, "operation_reason": reason},
        )
        messages.success(request, "借样归还单已作废")
        return redirect("sales:sample_loan_return_detail", pk=pk)


class SampleLoanReturnConfirmView(LoginRequiredMixin, View):
    def post(self, request, pk):
        require_erp_permission(request.user, PermissionCode.SALES_PROCESS, "缺少销售单据处理权限")
        verification_response = require_second_verify(request, "sales:sample_loan_return_detail", pk)
        if verification_response:
            return verification_response
        if not _filter_sample_return_queryset_for_user(SampleLoanReturn.objects.all(), request.user).filter(pk=pk).exists():
            messages.error(request, "借样归还单不存在或无权限操作")
            return redirect("sales:sample_loan_list")
        result = confirm_sample_return(pk, request.user.id, f"sample-return:{pk}")
        if result.success:
            record_audit_log_from_request(request, "sample_return_confirm", "sample_loan_return", pk, after_snapshot=result.data)
            messages.success(request, result.message)
        else:
            messages.error(request, result.message or result.error_code or "借样归还确认失败")
        return redirect("sales:sample_loan_return_detail", pk=pk)


def _can_view_all_sales(user) -> bool:
    return user_has_permission(user, PermissionCode.SALES_VIEW_ALL)


def _can_process_sales(user) -> bool:
    return user_has_permission(user, PermissionCode.SALES_PROCESS)


def _sales_order_can_return_for_revision(order: SalesOrder) -> bool:
    if order.status not in [SalesOrder.Status.PENDING_APPROVAL, SalesOrder.Status.PENDING_BOM, SalesOrder.Status.CONFIRMED]:
        return False
    if any(item.shipped_qty > 0 for item in order.items.all()):
        return False
    if order.items.filter(production_orders__isnull=False).exists():
        return False
    if order.shortage_alerts.filter(purchaserequestitem__isnull=False).exists():
        return False
    return not order.shipments.exclude(status=SalesShipment.Status.VOIDED).exists()


def _sales_order_can_recheck_inventory(order: SalesOrder) -> bool:
    if order.status not in [SalesOrder.Status.PENDING_BOM, SalesOrder.Status.CONFIRMED]:
        return False
    if any(item.shipped_qty > 0 for item in order.items.all()):
        return False
    return any(
        item.line_status == SalesOrderItem.LineStatus.CONFIRMED
        and item.inventory_check_status
        in [
            SalesOrderItem.InventoryCheckStatus.PENDING_BOM,
            SalesOrderItem.InventoryCheckStatus.SHORTAGE,
            SalesOrderItem.InventoryCheckStatus.KITTED,
        ]
        and item.order_qty > item.shipped_qty
        for item in order.items.all()
    )


def _sales_order_has_shippable_items(order: SalesOrder) -> bool:
    return any(
        item.line_status == SalesOrderItem.LineStatus.CONFIRMED
        and item.inventory_check_status == SalesOrderItem.InventoryCheckStatus.SUFFICIENT
        and item.order_qty > item.shipped_qty
        for item in order.items.all()
    )


def _customer_address_payload(address: CustomerAddress, show_contact: bool = True) -> dict:
    return {
        "id": address.id,
        "label": _customer_address_label(address) if show_contact else f"收货地址 #{address.id}",
        "is_default": address.is_default,
    }


def _customer_address_label(address: CustomerAddress) -> str:
    parts = [address.receiver_name, address.receiver_phone_encrypted, address.address_encrypted]
    label = " - ".join(part for part in parts if part)
    if address.is_default:
        label = f"{label}（默认）"
    return label


def _customer_return_sales_order_queryset(user):
    queryset = SalesOrder.objects.select_related("customer").filter(
        status__in=[SalesOrder.Status.SHIPPED, SalesOrder.Status.COMPLETED],
        items__shipped_qty__gt=0,
    )
    return _filter_sales_order_queryset_for_user(queryset, user).distinct()


def _customer_return_sales_item_payload(item: SalesOrderItem) -> dict:
    material = item.finished_material
    return {
        "id": item.id,
        "material_id": material.id,
        "unit_price": str(item.unit_price),
        "returnable_qty": str(customer_returnable_qty(item)),
        "label": customer_return_sales_item_label(item),
    }


def _sample_loan_batch_payload(batch: InventoryBatch) -> dict:
    material = batch.material
    location = batch.location
    return {
        "material_id": material.id,
        "material_code": material.material_code,
        "material_name": material.material_name,
        "material_spec": material.spec,
        "base_unit": material.base_unit,
        "batch_id": batch.id,
        "batch_no": batch.batch_no,
        "location_id": location.id if location else "",
        "location_code": location.location_code if location else "",
        "location_name": location.location_name if location else "",
        "remaining_qty": str(batch.remaining_qty),
        "label": sample_loan_batch_label(batch),
    }


def _sample_loan_material_payload(material: Material, batches: list[dict]) -> dict:
    available_qty = sum((Decimal(batch["remaining_qty"]) for batch in batches), Decimal("0"))
    return {
        "material_id": material.id,
        "material_code": material.material_code,
        "material_name": material.material_name,
        "material_spec": material.spec,
        "base_unit": material.base_unit,
        "available_qty": str(available_qty),
        "batches": batches,
    }


def _material_from_search(keyword: str) -> Material | None:
    keyword = (keyword or "").strip()
    if not keyword:
        return None
    queryset = Material.objects.filter(
        status=Material.MaterialStatus.ACTIVE,
        material_type=Material.MaterialType.FINISHED,
    ).filter(
        Q(material_code__icontains=keyword)
        | Q(material_name__icontains=keyword)
        | Q(spec__icontains=keyword)
    )
    exact = queryset.filter(Q(material_code__iexact=keyword) | Q(material_name__iexact=keyword) | Q(spec__iexact=keyword))
    candidates = list((exact or queryset)[:2])
    if len(candidates) == 1:
        return candidates[0]
    return None


def _sample_loan_allocation_rows(items) -> list[dict]:
    items = list(items)
    material_ids = {item.material_id for item in items if item.material_id}
    batches_by_material = {}
    batches = (
        InventoryBatch.objects.select_related("location")
        .filter(
            material_id__in=material_ids,
            batch_status=InventoryBatch.BatchStatus.IN_STOCK,
            remaining_qty__gt=0,
        )
        .order_by("material_id", "location__location_code", "received_at", "batch_no")
    )
    for batch in batches:
        batches_by_material.setdefault(batch.material_id, []).append(batch)
    return [{"item": item, "batches": batches_by_material.get(item.material_id, [])} for item in items]


def _apply_sample_loan_batch_allocation(request, loan_id: int):
    posted_keys = [key for key in request.POST if key.startswith("item-") and key.endswith("-batch")]
    if not posted_keys:
        return None
    try:
        with transaction.atomic():
            loan = (
                _filter_sample_loan_queryset_for_user(SampleLoan.objects.select_for_update(), request.user)
                .prefetch_related("items")
                .get(pk=loan_id)
            )
            if loan.status != SampleLoan.Status.PENDING_APPROVAL:
                messages.error(request, "只有待审核借样单可以配货确认出库")
                return redirect("sales:sample_loan_detail", pk=loan_id)
            items_by_id = {item.id: item for item in SampleLoanItem.objects.select_for_update().filter(sample_loan=loan)}
            for key in posted_keys:
                raw_item_id = key.removeprefix("item-").removesuffix("-batch")
                if not raw_item_id.isdigit():
                    continue
                item = items_by_id.get(int(raw_item_id))
                if not item:
                    continue
                batch_id = request.POST.get(key) or ""
                if not batch_id:
                    item.batch = None
                    item.location = None
                    item.save(update_fields=["batch", "location"])
                    continue
                batch = InventoryBatch.objects.select_for_update().filter(pk=batch_id).select_related("location").first()
                if not batch or batch.material_id != item.material_id:
                    messages.error(request, "所选批次必须与借样明细物料一致")
                    return redirect("sales:sample_loan_detail", pk=loan_id)
                if batch.batch_status != InventoryBatch.BatchStatus.IN_STOCK or batch.remaining_qty <= 0:
                    messages.error(request, "所选批次未在库或无可用库存")
                    return redirect("sales:sample_loan_detail", pk=loan_id)
                if batch.remaining_qty < item.loan_qty:
                    messages.error(request, "借样数量不能超过批次剩余数量")
                    return redirect("sales:sample_loan_detail", pk=loan_id)
                item.batch = batch
                item.location = batch.location
                item.save(update_fields=["batch", "location"])
    except SampleLoan.DoesNotExist:
        messages.error(request, "借样单不存在或无权限操作")
        return redirect("sales:sample_loan_list")
    return None


def _sales_order_snapshot(order: SalesOrder) -> dict:
    order.refresh_from_db()
    items = order.items.select_related("customer_product", "finished_material").order_by("line_no", "id")
    return {
        "sales_order_no": order.sales_order_no,
        "customer_id": order.customer_id,
        "customer_address_id": order.customer_address_id,
        "order_date": order.order_date.isoformat() if order.order_date else "",
        "delivery_date": order.delivery_date.isoformat() if order.delivery_date else "",
        "status": order.status,
        "total_amount": str(order.total_amount),
        "version": order.version,
        "remark": order.remark,
        "items": [
            {
                "id": item.id,
                "line_no": item.line_no,
                "customer_product_id": item.customer_product_id,
                "finished_material_id": item.finished_material_id,
                "customer_model_remark": item.customer_model_remark,
                "order_qty": str(item.order_qty),
                "unit_price": str(item.unit_price),
                "line_amount": str(item.line_amount),
                "line_status": item.line_status,
            }
            for item in items
        ],
    }


def _customer_return_snapshot(customer_return: CustomerReturn) -> dict:
    customer_return.refresh_from_db()
    items = customer_return.items.select_related("sales_order_item", "material", "location").order_by("id")
    return {
        "return_no": customer_return.return_no,
        "customer_id": customer_return.customer_id,
        "sales_order_id": customer_return.sales_order_id,
        "return_date": customer_return.return_date.isoformat() if customer_return.return_date else "",
        "status": customer_return.status,
        "return_amount": str(customer_return.return_amount),
        "remark": customer_return.remark,
        "items": [
            {
                "id": item.id,
                "sales_order_item_id": item.sales_order_item_id,
                "material_id": item.material_id,
                "return_qty": str(item.return_qty),
                "unit_price": str(item.unit_price),
                "return_amount": str(item.return_amount),
                "location_id": item.location_id,
                "inventory_type": item.inventory_type,
            }
            for item in items
        ],
    }


def _sales_shipment_snapshot(shipment: SalesShipment) -> dict:
    shipment.refresh_from_db()
    items = shipment.items.select_related("sales_order_item", "material", "batch", "location").order_by("id")
    return {
        "shipment_no": shipment.shipment_no,
        "sales_order_id": shipment.sales_order_id,
        "customer_id": shipment.customer_id,
        "shipment_date": shipment.shipment_date.isoformat() if shipment.shipment_date else "",
        "status": shipment.status,
        "remark": shipment.remark,
        "items": [
            {
                "id": item.id,
                "sales_order_item_id": item.sales_order_item_id,
                "material_id": item.material_id,
                "shipment_qty": str(item.shipment_qty),
                "batch_id": item.batch_id,
                "location_id": item.location_id,
                "cost_price": str(item.cost_price) if item.cost_price is not None else "",
            }
            for item in items
        ],
    }


def _sample_return_snapshot(sample_return: SampleLoanReturn) -> dict:
    sample_return.refresh_from_db()
    items = sample_return.items.select_related("sample_loan_item", "material", "location").order_by("id")
    return {
        "sample_return_no": sample_return.sample_return_no,
        "sample_loan_id": sample_return.sample_loan_id,
        "customer_id": sample_return.customer_id,
        "return_date": sample_return.return_date.isoformat() if sample_return.return_date else "",
        "status": sample_return.status,
        "remark": sample_return.remark,
        "items": [
            {
                "id": item.id,
                "sample_loan_item_id": item.sample_loan_item_id,
                "material_id": item.material_id,
                "return_qty": str(item.return_qty),
                "location_id": item.location_id,
                "inventory_type": item.inventory_type,
                "sample_condition": item.sample_condition,
            }
            for item in items
        ],
    }


def _allocate_fifo_batches(material_id: int, required_qty):
    remaining_qty = required_qty
    allocations = []
    batches = (
        InventoryBatch.objects.select_for_update()
        .select_related("location")
        .filter(
            material_id=material_id,
            inventory_type=InventoryBatch.InventoryType.AVAILABLE,
            batch_status=InventoryBatch.BatchStatus.IN_STOCK,
            remaining_qty__gt=0,
        )
        .order_by("received_at", "batch_no", "id")
    )
    for batch in batches:
        if remaining_qty <= 0:
            break
        qty = min(batch.remaining_qty, remaining_qty)
        allocations.append((batch, qty))
        remaining_qty -= qty
    if remaining_qty > 0:
        return []
    return allocations


def _sales_order_invoice_summary(order: SalesOrder) -> dict:
    from files.models import Attachment
    from finance.models import CustomerInvoice, CustomerInvoiceItem

    total_amount = Decimal(order.total_amount or 0).quantize(Decimal("0.01"))
    active_invoice_ids = Attachment.objects.filter(
        source_doc_type="customer_invoice",
        status=Attachment.AttachmentStatus.ACTIVE,
    ).values_list("source_doc_id", flat=True)
    invoiced_amount = (
        CustomerInvoiceItem.objects.filter(
            sales_order=order,
            customer_invoice__status=CustomerInvoice.Status.CONFIRMED,
            customer_invoice_id__in=active_invoice_ids,
        ).aggregate(total=Sum("invoice_amount"))["total"]
        or Decimal("0.00")
    ).quantize(Decimal("0.01"))
    invoiced_amount = min(invoiced_amount, total_amount)
    uninvoiced_amount = max(total_amount - invoiced_amount, Decimal("0.00")).quantize(Decimal("0.01"))
    if total_amount <= Decimal("0.00") or invoiced_amount <= Decimal("0.00"):
        status_label = "未开票"
    elif uninvoiced_amount <= Decimal("0.00"):
        status_label = "已开票"
    else:
        status_label = "部分开票"
    return {
        "total_amount": total_amount,
        "invoiced_amount": invoiced_amount,
        "uninvoiced_amount": uninvoiced_amount,
        "status_label": status_label,
    }


def _filter_customer_queryset_for_user(queryset, user):
    if _can_view_all_sales(user):
        return queryset
    return queryset.filter(Q(created_by=user) | Q(created_by__isnull=True, sales_owner=user)).distinct()


def _contact_customer_queryset_for_user(user):
    if user.is_superuser:
        return Customer.objects.all()
    return Customer.objects.filter(Q(created_by=user) | Q(created_by__isnull=True, sales_owner=user))


def _filter_sales_order_queryset_for_user(queryset, user):
    if _can_view_all_sales(user) or can_review_order_type(user, "sales_order"):
        return queryset
    return queryset.filter(Q(customer__sales_owner=user) | Q(created_by=user)).distinct()


def _filter_shortage_queryset_for_user(queryset, user):
    if _can_view_all_sales(user) or user_has_permission(user, PermissionCode.PURCHASE_VIEW) or user_has_permission(user, PermissionCode.PURCHASE_PROCESS):
        return queryset
    return queryset.filter(Q(sales_order__customer__sales_owner=user) | Q(sales_order__created_by=user)).distinct()


def _filter_sales_shipment_queryset_for_user(queryset, user):
    if _can_view_all_sales(user):
        return queryset
    return queryset.filter(Q(customer__sales_owner=user) | Q(sales_order__created_by=user) | Q(created_by=user)).distinct()


def _filter_customer_return_queryset_for_user(queryset, user):
    if _can_view_all_sales(user):
        return queryset
    return queryset.filter(Q(customer__sales_owner=user) | Q(sales_order__created_by=user)).distinct()


def _filter_sample_loan_queryset_for_user(queryset, user):
    if _can_view_all_sales(user):
        return queryset
    return queryset.filter(Q(customer__sales_owner=user) | Q(created_by=user)).distinct()


def _filter_sample_return_queryset_for_user(queryset, user):
    if _can_view_all_sales(user):
        return queryset
    return queryset.filter(Q(customer__sales_owner=user) | Q(sample_loan__created_by=user)).distinct()
