from datetime import date, datetime, time, timedelta
from decimal import Decimal

from django.db.models import OuterRef, Subquery
from django.core.exceptions import FieldDoesNotExist
from django.db.models import Sum, Count, Q, F, Case, When
from django.db.models.functions import TruncDate, Coalesce
from django.db.models import DecimalField, ExpressionWrapper
from django.utils import timezone
from django.db.models import Case, When, Value, IntegerField

from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework import permissions, status
from rest_framework_simplejwt.authentication import JWTAuthentication
from drf_spectacular.utils import extend_schema, OpenApiParameter
from drf_spectacular.types import OpenApiTypes

from apps.accounts.permissions import HasAccessPermission, PermissionRequiredMixin
from apps.organizations.mixins import OrgBranchQuerysetMixin
from apps.organizations.models import Organization
from apps.orders.models import Order, OrderItem, OrderPayment
from apps.customers.models import Customer, CustomerPayment
from apps.expenses.models import Expense
from apps.purchase.models import (
    ACC_TRAN_DETA,
    ACCT_MAST,
    PurchaseInvoice,
    SupplierMaster,
    SupplierPayment,
)


def _resolve_branch_filter(request, user):
    """
    For OrgAdmin users (`user.organization` set), allow filtering reports by a
    specific child branch via `?branch=<id>`. Returns the Branch Organization
    instance or None.
    """
    branch_id = request.query_params.get("branch")
    if not branch_id:
        return None
    if user.organization:
        return Organization.objects.filter(
            id=branch_id, parent=user.organization
        ).first()
    if user.branches.exists():
        return user.branches.filter(id=branch_id).first()
    return None


def _get_company_header(request, user, branch_obj=None):
    """Build printable company & branch header using configured Org / Branch fields (read-only)."""
    org = user.organization
    branch = branch_obj

    if not org:
        branch = branch_obj or user.branches.select_related("parent").first()
        org = branch.parent if (branch and branch.parent) else branch

    active_entity = branch or org
    logo = None
    if branch and branch.logo:
        logo = request.build_absolute_uri(branch.logo.url)
    elif org and org.logo:
        logo = request.build_absolute_uri(org.logo.url)

    if branch:
        branch_label = branch.name
    elif user.organization:
        branch_label = "All Branches"
    else:
        branch_names = list(user.branches.values_list("name", flat=True))
        branch_label = ", ".join(branch_names) if branch_names else (org.name if org else "Head Office")

    def _pick(field, default=""):
        val = getattr(active_entity, field, None) if active_entity else None
        if not val and org:
            val = getattr(org, field, None)
        return val or default

    start_t = _pick("report_start_time", None)
    end_t = _pick("report_end_time", None)
    generated_at = timezone.localtime()

    return {
        "name": org.name if org else (branch.name if branch else ""),
        "name_ar": "",
        "logo": logo,
        "cr_number": _pick("cr_number"),
        "place": _pick("place"),
        "country": _pick("country"),
        "address": _pick("address"),
        "mobile": _pick("contact_mobile_number"),
        "email": _pick("contact_email"),
        "vat_registration_number": _pick("vat_registration_number"),
        "currency_code": _pick("currency_code", "OMR"),
        "report_start_time": start_t.strftime("%H:%M") if start_t else "",
        "report_end_time": end_t.strftime("%H:%M") if end_t else "",
        "branch_id": branch.id if branch else None,
        "branch_name": branch_label,
        "generated_by": user.username,
        "generated_at": generated_at.strftime("%d/%m/%Y %I:%M %p"),
        "generated_at_iso": generated_at.isoformat(),
    }


def _get_org_report_times(user, branch_obj=None):
    """Return configured (report_start_time, report_end_time) from branch or parent org."""
    org = user.organization
    branch = branch_obj
    if not org:
        branch = branch_obj or user.branches.select_related("parent").first()
        org = branch.parent if (branch and branch.parent) else branch
    active = branch or org
    start_t = getattr(active, "report_start_time", None) if active else None
    end_t = getattr(active, "report_end_time", None) if active else None
    if not start_t and org:
        start_t = getattr(org, "report_start_time", None)
    if not end_t and org:
        end_t = getattr(org, "report_end_time", None)
    return start_t, end_t


def _parse_time(value, fallback=None):
    if not value:
        return fallback
    if isinstance(value, time):
        return value
    s = str(value).strip()
    for fmt in ("%H:%M:%S", "%H:%M"):
        try:
            return datetime.strptime(s, fmt).time()
        except ValueError:
            continue
    return fallback


def _expense_ex_vat_expr(D0):
    return Case(
        When(amount_ex_vat__gt=0, then=F("amount_ex_vat")),
        default=F("amount"),
        output_field=DecimalField(max_digits=18, decimal_places=3),
    )


def _expense_inc_vat_expr(D0):
    return Case(
        When(total_incl_vat__gt=0, then=F("total_incl_vat")),
        default=F("amount"),
        output_field=DecimalField(max_digits=18, decimal_places=3),
    )


def _compute_cash_ledger(
    user,
    from_date,
    to_date,
    branch_obj=None,
    start_dt=None,
    end_dt=None,
    end_inclusive=True,
    opening_due_receipts=None,
):
    """
    Compute Opening Cash (strictly before `from_date` or `start_dt`), period Cash In/Out
    (including manual Cash A/C journal handovers/withdrawals in ACC_TRAN_DETA),
    and Closing Cash (end of `to_date` or `end_dt`). Guarantees Day D closing == Day D+1 opening.
    """
    D0 = Decimal("0.000")
    use_dt = start_dt is not None and end_dt is not None
    end_lookup = "lte" if end_inclusive else "lt"

    orders_qs = _filter_by_org_branch(Order.objects.all(), user, branch_obj=branch_obj)
    expenses_qs = _filter_by_org_branch(Expense.objects.filter(is_active=True), user, branch_obj=branch_obj)
    purchases_qs = _filter_by_org_branch(
        PurchaseInvoice.objects.filter(is_active=True).exclude(status__iexact="cancelled"),
        user,
        branch_obj=branch_obj,
    )
    supplier_payments_qs = _filter_by_org_branch(
        SupplierPayment.objects.filter(is_active=True),
        user,
        branch_obj=branch_obj,
    )
    cash_accounts = _filter_by_org_branch(
        ACCT_MAST.objects.filter(is_active=True, grpcode="ASSET", accname__icontains="cash"),
        user,
        branch_obj=branch_obj,
    )
    cash_tran_details = _filter_by_org_branch(
        ACC_TRAN_DETA.objects.filter(is_active=True, account__in=cash_accounts),
        user,
        branch_obj=branch_obj,
    )

    def _prior_filter(qs, date_field):
        if use_dt:
            return qs.filter(created_at__lt=start_dt)
        return qs.filter(**{f"{date_field}__lt": from_date})

    def _period_filter(qs, date_field):
        if use_dt:
            return qs.filter(**{"created_at__gte": start_dt, f"created_at__{end_lookup}": end_dt})
        return qs.filter(**{f"{date_field}__gte": from_date, f"{date_field}__lte": to_date})

    prior_opening_due_cash = D0
    period_opening_due = {"cash": D0, "card": D0}
    if opening_due_receipts is not None:
        prior_opening_due_cash = _prior_filter(
            opening_due_receipts.filter(payment_mode="cash"), "created_at__date"
        ).aggregate(total=Sum("opening_due_amount", default=D0))["total"]
        period_opening_due = _period_filter(
            opening_due_receipts, "created_at__date"
        ).aggregate(
            cash=Sum("opening_due_amount", filter=Q(payment_mode="cash"), default=D0),
            card=Sum("opening_due_amount", filter=Q(payment_mode="card"), default=D0),
        )

    # ── Prior balances strictly before period start (Opening Cash) ─────
    base_cash_opening = cash_accounts.aggregate(
        t=Coalesce(Sum("opening_balance"), D0, output_field=DecimalField())
    )["t"]
    prior_pay_qs = OrderPayment.objects.filter(order__in=orders_qs)
    prior_pay_qs = prior_pay_qs.filter(created_at__lt=start_dt) if use_dt else prior_pay_qs.filter(created_at__date__lt=from_date)
    prior_cash_payments = prior_pay_qs.filter(
        Q(payment_type="cash") | Q(payment_type="repayment", repayment_type="cash")
    ).aggregate(
        t=Coalesce(Sum("received_amount"), D0, output_field=DecimalField())
    )["t"]
    prior_cash_expenses = _prior_filter(expenses_qs, "expense_date").filter(
        payment_mode__iexact="cash",
    ).aggregate(
        t=Coalesce(Sum(_expense_inc_vat_expr(D0)), D0, output_field=DecimalField())
    )["t"]
    prior_cash_purchases = _prior_filter(purchases_qs, "invoice_date").filter(
        entry_type="purchase",
        paymode__iexact="cash",
    ).aggregate(
        t=Coalesce(Sum("amount_inc_vat"), D0, output_field=DecimalField())
    )["t"]
    prior_cash_sup_pay = _prior_filter(supplier_payments_qs, "payment_date").filter(
        paymode__iexact="cash",
    ).aggregate(
        t=Coalesce(Sum("amount"), D0, output_field=DecimalField())
    )["t"]
    prior_cash_debits = _prior_filter(cash_tran_details, "voucher_date").filter(
        dc_flag="Debit",
    ).aggregate(
        t=Coalesce(Sum("amount"), D0, output_field=DecimalField())
    )["t"]
    prior_cash_credits = _prior_filter(cash_tran_details, "voucher_date").filter(
        dc_flag="Credit",
    ).aggregate(
        t=Coalesce(Sum("amount"), D0, output_field=DecimalField())
    )["t"]

    opening_cash = (
        base_cash_opening
        + prior_cash_payments
        + prior_opening_due_cash
        + prior_cash_debits
        - prior_cash_credits
        - prior_cash_expenses
        - prior_cash_purchases
        - prior_cash_sup_pay
    )

    # ── Period cash inflows & outflows ─────────────────────────────────
    period_pay_qs = OrderPayment.objects.filter(order__in=orders_qs)
    if use_dt:
        period_pay_qs = period_pay_qs.filter(**{"created_at__gte": start_dt, f"created_at__{end_lookup}": end_dt})
    else:
        period_pay_qs = period_pay_qs.filter(created_at__date__gte=from_date, created_at__date__lte=to_date)

    period_cash_payments = period_pay_qs.filter(
        Q(payment_type="cash") | Q(payment_type="repayment", repayment_type="cash")
    ).aggregate(
        t=Coalesce(Sum("received_amount"), D0, output_field=DecimalField())
    )["t"]
    period_cash_expenses = _period_filter(expenses_qs, "expense_date").filter(
        payment_mode__iexact="cash",
    ).aggregate(
        t=Coalesce(Sum(_expense_inc_vat_expr(D0)), D0, output_field=DecimalField())
    )["t"]
    period_cash_purchases = _period_filter(purchases_qs, "invoice_date").filter(
        entry_type="purchase",
        paymode__iexact="cash",
    ).aggregate(
        t=Coalesce(Sum("amount_inc_vat"), D0, output_field=DecimalField())
    )["t"]
    period_cash_sup_pay = _period_filter(supplier_payments_qs, "payment_date").filter(
        paymode__iexact="cash",
    ).aggregate(
        t=Coalesce(Sum("amount"), D0, output_field=DecimalField())
    )["t"]

    period_debits_qs = _period_filter(cash_tran_details, "voucher_date").filter(
        dc_flag="Debit",
    ).select_related("acc_tran", "account")
    period_credits_qs = _period_filter(cash_tran_details, "voucher_date").filter(
        dc_flag="Credit",
    ).select_related("acc_tran", "account")

    period_cash_debits = period_debits_qs.aggregate(
        t=Coalesce(Sum("amount"), D0, output_field=DecimalField())
    )["t"]
    period_cash_credits = period_credits_qs.aggregate(
        t=Coalesce(Sum("amount"), D0, output_field=DecimalField())
    )["t"]

    cash_handovers = [
        {
            "vrno": d.acc_tran.vrno if d.acc_tran else "",
            "label": (
                (d.acc_tran.paid_to if d.acc_tran and d.acc_tran.paid_to else None)
                or d.remark
                or (d.acc_tran.narration if d.acc_tran and d.acc_tran.narration else None)
                or "Cash Handover / Withdrawal"
            ),
            "amount": float(d.amount or D0),
        }
        for d in period_credits_qs
    ]
    cash_additions = [
        {
            "vrno": d.acc_tran.vrno if d.acc_tran else "",
            "label": (
                d.remark
                or (d.acc_tran.narration if d.acc_tran and d.acc_tran.narration else None)
                or "Cash Addition / Receipt"
            ),
            "amount": float(d.amount or D0),
        }
        for d in period_debits_qs
    ]

    cash_in = period_cash_payments + period_opening_due["cash"] + period_cash_debits
    cash_out = period_cash_expenses + period_cash_purchases + period_cash_sup_pay + period_cash_credits
    closing_cash = opening_cash + cash_in - cash_out

    return {
        "opening_cash": opening_cash,
        "period_cash_payments": period_cash_payments,
        "period_opening_due_receipts": period_opening_due,
        "period_cash_debits": period_cash_debits,
        "period_cash_credits": period_cash_credits,
        "period_cash_expenses": period_cash_expenses,
        "period_cash_supplier_payments": period_cash_purchases + period_cash_sup_pay,
        "cash_handovers": cash_handovers,
        "cash_additions": cash_additions,
        "cash_in": cash_in,
        "cash_out": cash_out,
        "closing_cash": closing_cash,
    }


def _parse_date(value, fallback):
    if not value:
        return fallback
    try:
        from datetime import datetime
        return datetime.strptime(value, "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return fallback


def _filter_by_org_branch(qs, user, org_field="organization", branch_field="branches", branch_obj=None):
    """
    Mirrors OrgBranchQuerysetMixin logic for APIView querysets, with optional
    `branch_obj` narrowing for OrgAdmin branch filtering.
    """
    if branch_obj is not None:
        return qs.filter(**{branch_field: branch_obj}).distinct()

    if user.organization:
        return qs.filter(
            Q(**{org_field: user.organization})
            | Q(**{f"{branch_field}__parent": user.organization})
        ).distinct()

    elif user.branches.exists():
        filters = Q(**{f"{branch_field}__in": user.branches.all()})

        # Include is_global items scoped to the parent org when supported.
        try:
            qs.model._meta.get_field("is_global")
            first_branch = user.branches.first()
            parent_org = first_branch.parent if first_branch else None
            if parent_org:
                filters |= Q(is_global=True) & (
                    Q(**{org_field: parent_org})
                    | Q(**{f"{branch_field}__parent": parent_org})
                )
        except FieldDoesNotExist:
            pass

        return qs.filter(filters).distinct()

    return qs.none()

def _search_customers_by_priority(queryset, search):
    if not search:
        return queryset

    return queryset.filter(
        Q(name__icontains=search)
        | Q(mobile_number__icontains=search)
        | Q(customer_id__icontains=search)
    ).annotate(
        search_priority=Case(
            # 1. Exact matches
            When(name__iexact=search, then=Value(0)),
            When(mobile_number__iexact=search, then=Value(1)),
            When(customer_id__iexact=search, then=Value(2)),

            # 2. Starts-with matches
            When(name__istartswith=search, then=Value(3)),
            When(mobile_number__istartswith=search, then=Value(4)),
            When(customer_id__istartswith=search, then=Value(5)),

            # 3. Contains matches
            When(name__icontains=search, then=Value(6)),
            When(mobile_number__icontains=search, then=Value(7)),
            When(customer_id__icontains=search, then=Value(8)),

            default=Value(9),
            output_field=IntegerField(),
        )
    ).order_by("search_priority", "-created_at")

def _customer_opening_due_paid_subquery():
    return (
        CustomerPayment.objects
        .filter(customer_id=OuterRef("pk"))
        .order_by()
        .values("customer_id")
        .annotate(
            total=Sum("opening_due_amount")
        )
        .values("total")[:1]
    )

def _get_customer_credit_details(customer):
    zero = Decimal("0.000")

    opening_due = customer.opening_due or zero
    opening_due_paid = customer.opening_due_paid or zero
    total_credit = customer.total_credit or zero
    credit_repaid = customer.total_repaid or zero
    credit_limit = customer.credit_limit or zero

    credit_used = max(
        zero,
        opening_due
        - opening_due_paid
        + total_credit
        - credit_repaid,
    )

    credit_remaining = credit_limit - credit_used

    return {
        "opening_due": float(opening_due),
        "opening_due_paid": float(opening_due_paid),
        "credit_limit": float(credit_limit),
        "total_credit": float(total_credit),
        "credit_repaid": float(credit_repaid),
        "credit_used": float(credit_used),
        "credit_remaining": float(credit_remaining),
        "unpaid_balance": float(credit_used),
    }

# ----------------------------- Dashboard KPIs --------------------------------

@extend_schema(
    tags=["Reports: Dashboard"],
    summary="Dashboard KPIs and revenue chart",
    description=(
        "Returns KPI cards and order/revenue chart data.\n\n"
        "**KPIs returned:**\n"
        "- `today` / `this_month` / `this_year`: orders count, revenue, collected_amount, credit_given\n"
        "- `expenses_this_month`\n"
        "- `unpaid_credit_total` — all-time outstanding credit (see `unpaid_credit_label` for period)\n\n"
        "**Chart:** daily (≤60 days) or weekly (>60 days) order counts + revenue.\n"
        "Use `chart_period` for a preset range or `chart_from`/`chart_to` for a custom range. "
        "Defaults to last 30 days."
    ),
    parameters=[
        OpenApiParameter("chart_period", OpenApiTypes.INT, description="Preset range in days: 7, 14, 30 (default), 60, or 90"),
        OpenApiParameter("chart_from", OpenApiTypes.DATE, description="Custom chart start date (YYYY-MM-DD)"),
        OpenApiParameter("chart_to", OpenApiTypes.DATE, description="Custom chart end date (YYYY-MM-DD)"),
    ],
)
class DashboardKPIView(APIView):
    authentication_classes = [JWTAuthentication]
    permission_classes = [permissions.IsAuthenticated, HasAccessPermission]

    permission_map = {"GET": "orders.view_order"}

    def get(self, request):
        user = request.user
        today = date.today()
        month_start = today.replace(day=1)
        year_start = today.replace(month=1, day=1)

        D0 = Decimal("0.000")

        # Base querysets scoped to user's org/branch
        orders_qs = _filter_by_org_branch(Order.objects.all(), user)
        expenses_qs = _filter_by_org_branch(Expense.objects.all(), user)

        def _order_stats(qs):
            """Revenue + collected + credit_given for a set of orders."""
            revenue = qs.aggregate(
                count=Count("id"),
                revenue=Coalesce(Sum("total"), D0, output_field=DecimalField()),
            )
            payments = OrderPayment.objects.filter(order__in=qs)
            collected = float(
                payments.exclude(payment_type__in=["credit"]).aggregate(
                    t=Coalesce(Sum("received_amount"), D0, output_field=DecimalField())
                )["t"]
            )
            credit_given = float(
                payments.filter(payment_type="credit").aggregate(
                    t=Coalesce(Sum("received_amount"), D0, output_field=DecimalField())
                )["t"]
            )
            return {
                "orders": revenue["count"],
                "revenue": float(revenue["revenue"]),
                "collected_amount": collected,
                "credit_given": credit_given,
            }

        # ── KPI periods ────────────────────────────────────────────────
        today_qs = orders_qs.filter(inward_date=today)
        month_qs = orders_qs.filter(inward_date__gte=month_start)
        year_qs = orders_qs.filter(inward_date__gte=year_start)

        expenses_this_month = expenses_qs.filter(
            is_active=True,
            expense_date__gte=month_start,
        ).aggregate(
            total=Coalesce(Sum(_expense_inc_vat_expr(D0)), D0, output_field=DecimalField())
        )["total"]

        # All-time unpaid credit scoped to the user's org/branch
        all_payments = OrderPayment.objects.filter(order__in=orders_qs)

        credit_total = float(
            all_payments.filter(payment_type="credit").aggregate(
                t=Coalesce(Sum("received_amount"), D0, output_field=DecimalField())
            )["t"]
        )

        repaid_total = float(
            all_payments.filter(payment_type="repayment").aggregate(
                t=Coalesce(Sum("received_amount"), D0, output_field=DecimalField())
            )["t"]
        )

        # Outstanding opening dues, scoped to user's organization/branches
        customers_with_opening_due = (
            _filter_by_org_branch(Customer.objects.all(), user)
            .annotate(
                opening_due_paid=Coalesce(
                    Subquery(
                        _customer_opening_due_paid_subquery(),
                        output_field=DecimalField(
                            max_digits=12,
                            decimal_places=3,
                        ),
                    ),
                    Decimal("0.000"),
                    output_field=DecimalField(
                        max_digits=12,
                        decimal_places=3,
                    ),
                ),
                opening_due_amount=Coalesce(
                    "opening_due",
                    Decimal("0.000"),
                    output_field=DecimalField(
                        max_digits=12,
                        decimal_places=3,
                    ),
                ),
            )
            .annotate(
                opening_due_outstanding=ExpressionWrapper(
                    F("opening_due_amount") - F("opening_due_paid"),
                    output_field=DecimalField(
                        max_digits=12,
                        decimal_places=3,
                    ),
                )
            )
            .filter(opening_due_outstanding__gt=0)
        )

        opening_due_total = customers_with_opening_due.aggregate(
            total=Coalesce(
                Sum("opening_due_outstanding"),
                Decimal("0.000"),
                output_field=DecimalField(
                    max_digits=12,
                    decimal_places=3,
                ),
            )
        )["total"]

        unpaid_credit = max(
            0.0,
            float(opening_due_total) + credit_total - repaid_total,
        )

        # ── Revenue chart — dynamic period / grouping ──────────────────
        chart_period_param = request.query_params.get("chart_period")
        chart_from_param = request.query_params.get("chart_from")
        chart_to_param = request.query_params.get("chart_to")

        if chart_from_param and chart_to_param:
            chart_end = _parse_date(chart_to_param, today)
            chart_start = _parse_date(chart_from_param, today - timedelta(days=29))
        else:
            try:
                period_days = int(chart_period_param) if chart_period_param else 30
                if period_days not in (7, 14, 30, 60, 90):
                    period_days = 30
            except (ValueError, TypeError):
                period_days = 30
            chart_end = today
            chart_start = today - timedelta(days=period_days - 1)

        days_span = (chart_end - chart_start).days + 1
        grouping = "daily" if days_span <= 60 else "weekly"

        chart_orders = orders_qs.filter(inward_date__gte=chart_start, inward_date__lte=chart_end)

        revenue_rows = list(
            chart_orders
            .values("inward_date")
            .annotate(
                orders=Count("id"),
                revenue=Coalesce(Sum("total"), D0, output_field=DecimalField()),
            )
            .order_by("inward_date")
        )
        collected_rows = list(
            OrderPayment.objects
            .filter(order__in=chart_orders)
            .exclude(payment_type="credit")
            .values("order__inward_date")
            .annotate(collected=Coalesce(Sum("received_amount"), D0, output_field=DecimalField()))
        )

        if grouping == "daily":
            revenue_map = {row["inward_date"]: float(row["revenue"]) for row in revenue_rows}
            orders_map = {row["inward_date"]: row["orders"] for row in revenue_rows}
            collected_map = {row["order__inward_date"]: float(row["collected"]) for row in collected_rows}

            chart = []
            for i in range(days_span):
                d = chart_start + timedelta(days=i)
                chart.append({
                    "date": str(d),
                    "orders": orders_map.get(d, 0),
                    "revenue": revenue_map.get(d, 0.0),
                    "collected": collected_map.get(d, 0.0),
                })
        else:
            def _week_monday(d):
                return d - timedelta(days=d.weekday())

            weekly_orders = {}
            weekly_revenue = {}
            for row in revenue_rows:
                wk = _week_monday(row["inward_date"])
                weekly_orders[wk] = weekly_orders.get(wk, 0) + row["orders"]
                weekly_revenue[wk] = weekly_revenue.get(wk, 0.0) + float(row["revenue"])

            weekly_collected = {}
            for row in collected_rows:
                wk = _week_monday(row["order__inward_date"])
                weekly_collected[wk] = weekly_collected.get(wk, 0.0) + float(row["collected"])

            chart = []
            wk = _week_monday(chart_start)
            while wk <= chart_end:
                chart.append({
                    "date": str(wk),
                    "week_end": str(min(wk + timedelta(days=6), chart_end)),
                    "orders": weekly_orders.get(wk, 0),
                    "revenue": weekly_revenue.get(wk, 0.0),
                    "collected": weekly_collected.get(wk, 0.0),
                })
                wk += timedelta(weeks=1)

        return Response({
            "kpis": {
                "today": _order_stats(today_qs),
                "this_month": _order_stats(month_qs),
                "this_year": _order_stats(year_qs),
                "expenses_this_month": float(expenses_this_month),
                "unpaid_credit_total": round(unpaid_credit, 3),
                "unpaid_credit_period": "all_time",
                "unpaid_credit_label": "Total Outstanding (All Time)",
            },
            "revenue_chart": {
                "grouping": grouping,
                "from": str(chart_start),
                "to": str(chart_end),
                "data": chart,
            },
        })


# ----------------------------- P&L Report --------------------------------

@extend_schema(
    tags=["Reports: P&L"],
    summary="Profit & Loss Report",
    description=(
        "Detailed P&L for a date range matching client format.\n\n"
        "**Parameters:**\n"
        "- `from_date`, `to_date` (YYYY-MM-DD)\n"
        "- `cogs_type`: `material_consumption` (default) or `purchase`\n\n"
        "**P&L Statement (Without VAT):**\n"
        "- Total Sales (Ex VAT) - Less COGS (Material Consumption or Purchase net of returns, Ex VAT) = Gross Profit\n"
        "- Gross Profit - Total Expenses (by GL Expense A/C, Ex VAT) = Net Profit"
    ),
    parameters=[
        OpenApiParameter("from_date", OpenApiTypes.DATE, description="Start date (YYYY-MM-DD)"),
        OpenApiParameter("to_date", OpenApiTypes.DATE, description="End date (YYYY-MM-DD)"),
        OpenApiParameter("cogs_type", OpenApiTypes.STR, description="COGS basis: material_consumption (default) or purchase"),
    ],
)
class PnLReportView(APIView):
    authentication_classes = [JWTAuthentication]
    permission_classes = [permissions.IsAuthenticated, HasAccessPermission]

    permission_map = {"GET": "orders.view_order"}

    def get(self, request):
        user = request.user
        today = date.today()
        from_date = _parse_date(request.query_params.get("from_date"), today.replace(day=1))
        to_date = _parse_date(request.query_params.get("to_date"), today)
        cogs_type = (request.query_params.get("cogs_type") or "material_consumption").strip().lower()
        if cogs_type not in ("material_consumption", "purchase"):
            cogs_type = "material_consumption"

        D0 = Decimal("0.000")
        branch_obj = _resolve_branch_filter(request, user)

        orders_qs = _filter_by_org_branch(Order.objects.all(), user, branch_obj=branch_obj)
        expenses_qs = _filter_by_org_branch(Expense.objects.filter(is_active=True), user, branch_obj=branch_obj)
        purchase_qs = _filter_by_org_branch(
            PurchaseInvoice.objects.filter(is_active=True).exclude(status__iexact="cancelled"),
            user,
            branch_obj=branch_obj,
        )

        period_orders = orders_qs.filter(inward_date__gte=from_date, inward_date__lte=to_date)
        period_expenses = expenses_qs.filter(expense_date__gte=from_date, expense_date__lte=to_date)
        period_invoices = purchase_qs.filter(invoice_date__gte=from_date, invoice_date__lte=to_date)

        # ── Order Revenue ──────────────────────────────────────────────
        revenue_data = period_orders.aggregate(
            total_orders=Count("id"),
            gross_revenue=Coalesce(Sum("total"), D0, output_field=DecimalField()),
            order_price=Coalesce(Sum("price"), D0, output_field=DecimalField()),
            vat_collected=Coalesce(Sum("vat_price"), D0, output_field=DecimalField()),
            discount_given=Coalesce(Sum("discount_price"), D0, output_field=DecimalField()),
            delivery_charges=Coalesce(Sum("delivery_charge_price"), D0, output_field=DecimalField()),
        )
        total_sales_ex_vat = (revenue_data["gross_revenue"] or D0) - (revenue_data["vat_collected"] or D0)

        # ── Payment Collections ────────────────────────────────────────
        payments_qs = OrderPayment.objects.filter(order__in=period_orders)

        def _pay_sum(ptype):
            return float(
                payments_qs.filter(payment_type=ptype).aggregate(
                    t=Coalesce(Sum("received_amount"), D0, output_field=DecimalField())
                )["t"]
            )

        payment_collections = {
            "cash": _pay_sum("cash"),
            "card": _pay_sum("card"),
            "upi": _pay_sum("upi"),
            "wallet": _pay_sum("wallet"),
            "credit_given": _pay_sum("credit"),
            "credit_repaid": _pay_sum("repayment"),
            "other": _pay_sum("other"),
        }
        payment_collections["net_credit_outstanding"] = round(
            payment_collections["credit_given"] - payment_collections["credit_repaid"], 3
        )

        # ── Purchase & Material Consumption Cost (Without VAT) ─────────
        purchase_only = period_invoices.filter(entry_type="purchase")
        return_only = period_invoices.filter(entry_type="purchase_return")
        mat_cons_only = period_invoices.filter(entry_type="material_consumption")

        purchase_data = purchase_only.aggregate(
            invoice_count=Count("id"),
            purchase_ex_vat=Coalesce(Sum("amount_ex_vat"), D0, output_field=DecimalField()),
            purchase_vat=Coalesce(Sum("vat_amount"), D0, output_field=DecimalField()),
            purchase_total=Coalesce(Sum("amount_inc_vat"), D0, output_field=DecimalField()),
        )
        return_data = return_only.aggregate(
            return_ex_vat=Coalesce(Sum("amount_ex_vat"), D0, output_field=DecimalField()),
            return_vat=Coalesce(Sum("vat_amount"), D0, output_field=DecimalField()),
            return_total=Coalesce(Sum("amount_inc_vat"), D0, output_field=DecimalField()),
        )
        mat_cons_data = mat_cons_only.aggregate(
            count=Count("id"),
            amount_ex_vat=Coalesce(Sum("amount_ex_vat"), D0, output_field=DecimalField()),
            amount_inc_vat=Coalesce(Sum("amount_inc_vat"), D0, output_field=DecimalField()),
        )

        net_purchase_ex_vat = (purchase_data["purchase_ex_vat"] or D0) - (return_data["return_ex_vat"] or D0)
        mat_cons_ex_vat = mat_cons_data["amount_ex_vat"] or D0

        if cogs_type == "purchase":
            cogs_ex_vat = net_purchase_ex_vat
            cogs_label = "PURCHASE"
        else:
            cogs_ex_vat = mat_cons_ex_vat
            cogs_label = "MATERIAL CONSUMPTION"

        # ── Direct Expenses (Without VAT, grouped by GL Account) ───────
        expense_data = period_expenses.aggregate(
            expense_count=Count("id"),
            total_expenses_ex_vat=Coalesce(Sum(_expense_ex_vat_expr(D0)), D0, output_field=DecimalField()),
            total_expenses_inc_vat=Coalesce(Sum(_expense_inc_vat_expr(D0)), D0, output_field=DecimalField()),
        )

        expense_by_gl = list(
            period_expenses
            .values("gl_account__acno", "gl_account__accname", "category__name")
            .annotate(
                total_ex_vat=Coalesce(Sum(_expense_ex_vat_expr(D0)), D0, output_field=DecimalField()),
                total_inc_vat=Coalesce(Sum(_expense_inc_vat_expr(D0)), D0, output_field=DecimalField()),
            )
            .order_by("-total_ex_vat")
        )

        # Merge rows that share the same resolved account name
        account_totals = {}
        for r in expense_by_gl:
            acno = r["gl_account__acno"]
            acc_name = r["gl_account__accname"] or r["category__name"] or "Uncategorized Expense"
            key = (acno, acc_name)
            if key not in account_totals:
                account_totals[key] = {
                    "acno": acno,
                    "account_name": acc_name,
                    "amount_ex_vat": Decimal("0.000"),
                    "amount_inc_vat": Decimal("0.000"),
                }
            account_totals[key]["amount_ex_vat"] += r["total_ex_vat"] or D0
            account_totals[key]["amount_inc_vat"] += r["total_inc_vat"] or D0

        expenses_by_account = [
            {
                "acno": item["acno"],
                "account_name": item["account_name"],
                "amount_ex_vat": float(item["amount_ex_vat"]),
                "amount_inc_vat": float(item["amount_inc_vat"]),
            }
            for item in sorted(account_totals.values(), key=lambda x: x["amount_ex_vat"], reverse=True)
        ]

        # ── Summary (Without VAT per Sheet 6) ──────────────────────────
        total_expenses_ex_vat = expense_data["total_expenses_ex_vat"] or D0
        gross_profit = total_sales_ex_vat - cogs_ex_vat
        net_profit = gross_profit - total_expenses_ex_vat

        return Response({
            "company": _get_company_header(request, user, branch_obj=branch_obj),
            "period": {"from": str(from_date), "to": str(to_date)},
            "cogs_type": cogs_type,
            "cogs_label": cogs_label,

            "pnl_statement": {
                "total_sales_ex_vat": float(total_sales_ex_vat),
                "cogs_ex_vat": float(cogs_ex_vat),
                "material_consumption_ex_vat": float(mat_cons_ex_vat),
                "net_purchase_ex_vat": float(net_purchase_ex_vat),
                "gross_profit": float(gross_profit),
                "total_expenses_ex_vat": float(total_expenses_ex_vat),
                "expenses_by_account": expenses_by_account,
                "net_profit": float(net_profit),
                "profit_margin_percent": (
                    round(float(net_profit / total_sales_ex_vat * 100), 2) if total_sales_ex_vat else 0.0
                ),
            },

            # Backward-compatible sections
            "order_revenue": {
                "total_orders": revenue_data["total_orders"],
                "gross_revenue": float(revenue_data["gross_revenue"]),
                "sales_ex_vat": float(total_sales_ex_vat),
                "order_price": float(revenue_data["order_price"]),
                "vat_collected": float(revenue_data["vat_collected"]),
                "discount_given": float(revenue_data["discount_given"]),
                "delivery_charges": float(revenue_data["delivery_charges"]),
            },

            "payment_collections": payment_collections,

            "purchase_cost": {
                "invoice_count": purchase_data["invoice_count"],
                "amount_ex_vat": float(net_purchase_ex_vat),
                "vat_amount": float((purchase_data["purchase_vat"] or D0) - (return_data["return_vat"] or D0)),
                "amount_inc_vat": float((purchase_data["purchase_total"] or D0) - (return_data["return_total"] or D0)),
                "material_consumption_ex_vat": float(mat_cons_ex_vat),
            },

            "direct_expenses": {
                "expense_count": expense_data["expense_count"],
                "total_expenses": float(total_expenses_ex_vat),
                "total_expenses_inc_vat": float(expense_data["total_expenses_inc_vat"] or D0),
                "by_category": [
                    {
                        "category": item["account_name"],
                        "acno": item["acno"],
                        "total": item["amount_ex_vat"],
                    }
                    for item in expenses_by_account
                ],
            },

            "summary": {
                "total_income": float(total_sales_ex_vat),
                "purchase_cost": float(cogs_ex_vat),
                "gross_profit": float(gross_profit),
                "direct_expenses": float(total_expenses_ex_vat),
                "total_cost": float(cogs_ex_vat + total_expenses_ex_vat),
                "net_profit": float(net_profit),
                "profit_margin_percent": (
                    round(float(net_profit / total_sales_ex_vat * 100), 2) if total_sales_ex_vat else 0.0
                ),
            },
        })


# ----------------------------- Customer List Report --------------------------------

@extend_schema(
    tags=["Reports: Customers"],
    summary="Customer List Report",
    description=(
        "Full customer list with order totals, credit information, "
        "and last order date. Search results prioritize name matches, "
        "followed by mobile number and customer ID matches."
    ),
    parameters=[
        OpenApiParameter(
            "from_date",
            OpenApiTypes.DATE,
            description="Filter by order date from",
        ),
        OpenApiParameter(
            "to_date",
            OpenApiTypes.DATE,
            description="Filter by order date to",
        ),
        OpenApiParameter(
            "category",
            OpenApiTypes.INT,
            description="Filter by customer category ID",
        ),
        OpenApiParameter(
            "search",
            OpenApiTypes.STR,
            description=(
                "Search by customer name, mobile number, or customer ID. "
                "Priority: name, mobile number, then customer ID."
            ),
        ),
    ],
)
class CustomerListReportView(APIView):
    authentication_classes = [JWTAuthentication]
    permission_classes = [permissions.IsAuthenticated, HasAccessPermission]

    permission_map = {"GET": "customers.view_customer"}

    def get(self, request):
        user = request.user
        from_date = request.query_params.get("from_date")
        to_date = request.query_params.get("to_date")
        category_id = request.query_params.get("category")
        search = request.query_params.get("search", "").strip()

        customers_qs = _filter_by_org_branch(Customer.objects.all(), user)
        if category_id:
            customers_qs = customers_qs.filter(category_id=category_id)
        if search:
            customers_qs = _search_customers_by_priority(
                customers_qs,
                search,
            )

        # Build order filter
        order_filter = Q()
        if from_date:
            order_filter &= Q(orders__inward_date__gte=from_date)
        if to_date:
            order_filter &= Q(orders__inward_date__lte=to_date)

        customers_qs = customers_qs.annotate(
            opening_due_paid=Coalesce(
                Subquery(
                    _customer_opening_due_paid_subquery(),
                    output_field=DecimalField(max_digits=12, decimal_places=3),
                ),
                Decimal("0.000"),
                output_field=DecimalField(max_digits=12, decimal_places=3),
            ),
            total_orders=Count("orders", filter=order_filter),
            total_amount=Coalesce(
                Sum("orders__total", filter=order_filter),
                Decimal("0.000"),
                output_field=DecimalField(),
            ),
            total_credit=Coalesce(
                Sum(
                    "orders__payments__received_amount",
                    filter=Q(orders__payments__payment_type="credit"),
                ),
                Decimal("0.000"),
                output_field=DecimalField(),
            ),
            total_repaid=Coalesce(
                Sum(
                    "orders__payments__received_amount",
                    filter=Q(orders__payments__payment_type="repayment"),
                ),
                Decimal("0.000"),
                output_field=DecimalField(),
            ),
        ).select_related("category")

        if search:
            customers_qs = customers_qs.order_by(
                "search_priority",
                "-created_at",
            )

        data = []
        for c in customers_qs:
            data.append({
                "id": c.id,
                "customer_id": c.customer_id,
                "name": c.name,
                "mobile": f"{c.country_code or ''}{c.mobile_number or ''}",
                "email": c.email,
                "category": {"id": c.category.id, "name": c.category.name} if c.category else None,
                **_get_customer_credit_details(c),
                "total_orders": c.total_orders,
                "total_amount": float(c.total_amount or 0),
                "is_active": c.is_active,
            })

        return Response({"count": len(data), "results": data})


# ----------------------------- Unpaid Customers Report --------------------------------

@extend_schema(
    tags=["Reports: Customers"],
    summary="Unpaid Customers Report",
    description=(
        "Lists customers with outstanding unpaid credit balance greater "
        "than zero. Search results prioritize name matches, followed "
        "by mobile number and customer ID matches."
    ),
    parameters=[
        OpenApiParameter(
            "search",
            OpenApiTypes.STR,
            description=(
                "Search by customer name, mobile number, or customer ID. "
                "Priority: name, mobile number, then customer ID."
            ),
        ),
    ],
)
class UnpaidCustomersReportView(APIView):
    authentication_classes = [JWTAuthentication]
    permission_classes = [permissions.IsAuthenticated, HasAccessPermission]

    permission_map = {"GET": "customers.view_customer"}

    def get(self, request):
        user = request.user
        search = request.query_params.get("search", "").strip()

        customers_qs = _filter_by_org_branch(Customer.objects.all(), user)
        if search:
            customers_qs = _search_customers_by_priority(
                customers_qs,
                search,
            )

        customers_qs = customers_qs.annotate(
            opening_due_amount=Coalesce(
                "opening_due",
                Decimal("0.000"),
                output_field=DecimalField(max_digits=12, decimal_places=3),
            ),
            opening_due_paid=Coalesce(
                Subquery(
                    _customer_opening_due_paid_subquery(),
                    output_field=DecimalField(max_digits=12, decimal_places=3),
                ),
                Decimal("0.000"),
                output_field=DecimalField(max_digits=12, decimal_places=3),
            ),
            total_credit=Coalesce(
                Sum(
                    "orders__payments__received_amount",
                    filter=Q(orders__payments__payment_type="credit"),
                ),
                Decimal("0.000"),
                output_field=DecimalField(),
            ),
            total_repaid=Coalesce(
                Sum(
                    "orders__payments__received_amount",
                    filter=Q(orders__payments__payment_type="repayment"),
                ),
                Decimal("0.000"),
                output_field=DecimalField(),
            ),
        ).annotate(
            unpaid_balance=ExpressionWrapper(
                F("opening_due_amount")
                - F("opening_due_paid")
                + F("total_credit")
                - F("total_repaid"),
                output_field=DecimalField(max_digits=12, decimal_places=3),
            )
        ).filter(unpaid_balance__gt=0).select_related("category")

        if search:
            customers_qs = customers_qs.order_by(
                "search_priority",
                "-unpaid_balance",
            )
        else:
            customers_qs = customers_qs.order_by("-unpaid_balance")

        data = []
        for c in customers_qs:
            data.append({
                "id": c.id,
                "customer_id": c.customer_id,
                "name": c.name,
                "mobile": f"{c.country_code or ''}{c.mobile_number or ''}",
                "email": c.email,
                "category": {"id": c.category.id, "name": c.category.name} if c.category else None,
                **_get_customer_credit_details(c),
            })

        total_unpaid = sum(r["unpaid_balance"] for r in data)
        return Response({
            "count": len(data),
            "total_unpaid": round(total_unpaid, 3),
            "results": data,
        })


# ----------------------------- Purchase Report --------------------------------

@extend_schema(
    tags=["Reports: Purchase"],
    summary="Purchase / Return / Material Consumption / Damage Report",
    description=(
        "Returns Purchase, Purchase Return, Material Consumption, or Damage report.\n\n"
        "- `report_type`: `purchase` (default), `purchase_return`, `material_consumption`, `damage`\n"
        "- `supplier`: optional supplier ID (applied for `purchase` and `purchase_return`)\n"
        "- `view_mode`: `summary` (default) or `detail` (includes line items)"
    ),
    parameters=[
        OpenApiParameter("from_date", OpenApiTypes.DATE, description="Start date (YYYY-MM-DD)"),
        OpenApiParameter("to_date", OpenApiTypes.DATE, description="End date (YYYY-MM-DD)"),
        OpenApiParameter("report_type", OpenApiTypes.STR, description="purchase | purchase_return | material_consumption | damage"),
        OpenApiParameter("supplier", OpenApiTypes.INT, description="Supplier ID filter"),
        OpenApiParameter("view_mode", OpenApiTypes.STR, description="summary (default) | detail"),
    ],
)
class PurchaseReportView(APIView):
    authentication_classes = [JWTAuthentication]
    permission_classes = [permissions.IsAuthenticated, HasAccessPermission]

    permission_map = {"GET": "purchase.view_purchaseinvoice"}

    REPORT_TITLES = {
        "purchase": "PURCHASE REPORT",
        "purchase_return": "PURCHASE RETURN REPORT",
        "material_consumption": "MATERIAL CONSUMPTION REPORT",
        "damage": "DAMAGE REPORT",
    }

    def get(self, request):
        user = request.user
        today = date.today()
        from_date = _parse_date(request.query_params.get("from_date"), today.replace(day=1))
        to_date = _parse_date(request.query_params.get("to_date"), today)
        report_type = (request.query_params.get("report_type") or "purchase").strip().lower()
        if report_type not in self.REPORT_TITLES:
            report_type = "purchase"
        view_mode = (request.query_params.get("view_mode") or "summary").strip().lower()
        if view_mode not in ("summary", "detail"):
            view_mode = "summary"
        supplier_id = request.query_params.get("supplier")
        branch_obj = _resolve_branch_filter(request, user)

        qs = _filter_by_org_branch(
            PurchaseInvoice.objects.filter(
                is_active=True,
                entry_type=report_type,
                invoice_date__gte=from_date,
                invoice_date__lte=to_date,
            ).exclude(status__iexact="cancelled"),
            user,
            branch_obj=branch_obj,
        ).select_related("supplier", "vr_type", "created_by").prefetch_related("lines__item", "lines__unit").order_by("invoice_date", "id")

        supplier_filter_label = "ALL"
        if supplier_id and report_type in ("purchase", "purchase_return"):
            qs = qs.filter(supplier_id=supplier_id)
            sup = _filter_by_org_branch(SupplierMaster.objects.filter(id=supplier_id), user).first()
            if sup:
                supplier_filter_label = f"SUP{sup.id:04d} - {sup.name}"

        rows = []
        tot_ex_vat = Decimal("0.000")
        tot_vat = Decimal("0.000")
        tot_inc_vat = Decimal("0.000")

        for idx, inv in enumerate(qs, start=1):
            ex_vat = inv.amount_ex_vat or Decimal("0.000")
            vat_amt = inv.vat_amount or Decimal("0.000")
            inc_vat = inv.amount_inc_vat or Decimal("0.000")
            tot_ex_vat += ex_vat
            tot_vat += vat_amt
            tot_inc_vat += inc_vat

            vr_dt = (
                timezone.localtime(inv.created_at).strftime("%d/%m/%Y %I:%M %p")
                if inv.created_at
                else inv.invoice_date.strftime("%d/%m/%Y")
            )
            row = {
                "sr_no": idx,
                "id": inv.id,
                "vrno": inv.invoice_no,
                "vr_date": str(inv.invoice_date),
                "vr_datetime": vr_dt,
                "sup_no": f"SUP{inv.supplier.id:04d}" if inv.supplier else "",
                "sup_name": inv.supplier.name if inv.supplier else "",
                "inv_no": inv.reference_no or "",
                "remark": inv.narration or "",
                "paymode": inv.paymode or "",
                "amt_ex_vat": float(ex_vat),
                "vat_amt": float(vat_amt),
                "amt_inc_vat": float(inc_vat),
                "amount": float(ex_vat if report_type in ("material_consumption", "damage") else inc_vat),
            }
            if view_mode == "detail":
                row["lines"] = [
                    {
                        "sr_no": l_idx,
                        "item_code": f"ITM{line.item.id:04d}" if line.item else "",
                        "item_name": line.item.itname if line.item else "",
                        "unit_name": line.unit.unitname if line.unit else "",
                        "qty": float(line.qty or 0),
                        "rate": float(line.rate or 0),
                        "amount": float(line.amount or 0),
                        "vat_per": float(line.vat_per or 0),
                        "vat_amount": float(line.vat_amount or 0),
                        "line_total": float((line.amount or 0) + (line.vat_amount or 0)),
                    }
                    for l_idx, line in enumerate(inv.lines.all(), start=1)
                ]
            rows.append(row)

        # Populate available suppliers for the filter dropdown (handles org & branch users)
        sup_base_qs = SupplierMaster.objects.filter(is_active=True)
        if user.organization:
            sup_qs = sup_base_qs.filter(
                Q(organization=user.organization) | Q(branches__parent=user.organization)
            ).distinct()
        elif user.branches.exists():
            first_branch = user.branches.first()
            parent_org = first_branch.parent if first_branch else None
            sup_filter = Q(branches__in=user.branches.all())
            if parent_org:
                sup_filter |= Q(organization=parent_org)
            sup_qs = sup_base_qs.filter(sup_filter).distinct()
        else:
            sup_qs = sup_base_qs.none()

        available_suppliers = [
            {"id": s.id, "name": s.name, "sup_no": f"SUP{s.id:04d}"}
            for s in sup_qs.order_by("name")
        ]

        return Response({
            "company": _get_company_header(request, user, branch_obj=branch_obj),
            "period": {"from": str(from_date), "to": str(to_date)},
            "report_type": report_type,
            "report_title": self.REPORT_TITLES[report_type],
            "view_mode": view_mode,
            "supplier_filter": supplier_filter_label if report_type in ("purchase", "purchase_return") else None,
            "available_suppliers": available_suppliers,
            "count": len(rows),
            "rows": rows,
            "totals": {
                "amt_ex_vat": float(tot_ex_vat),
                "vat_amt": float(tot_vat),
                "amt_inc_vat": float(tot_inc_vat),
                "amount": float(tot_ex_vat if report_type in ("material_consumption", "damage") else tot_inc_vat),
            },
        })


# ----------------------------- Sales Report --------------------------------

@extend_schema(
    tags=["Reports: Sales"],
    summary="Sales Report",
    description=(
        "Read-only Sales Report filtered by date range, payment mode (cash/visa/bank/credit/all), "
        "optional customer (when paymode=credit), and optional only_unpaid toggle."
    ),
    parameters=[
        OpenApiParameter("from_date", OpenApiTypes.DATE, description="Start date (YYYY-MM-DD)"),
        OpenApiParameter("to_date", OpenApiTypes.DATE, description="End date (YYYY-MM-DD)"),
        OpenApiParameter("paymode", OpenApiTypes.STR, description="all (default) | cash | visa | bank | credit"),
        OpenApiParameter("customer", OpenApiTypes.INT, description="Customer ID (when paymode=credit)"),
        OpenApiParameter("only_unpaid", OpenApiTypes.BOOL, description="Only unpaid credit bills (when paymode=credit)"),
    ],
)
class SalesReportView(APIView):
    authentication_classes = [JWTAuthentication]
    permission_classes = [permissions.IsAuthenticated, HasAccessPermission]

    permission_map = {"GET": "orders.view_order"}

    PAYMODE_TO_TYPES = {
        "cash": ["cash"],
        "visa": ["card"],
        "bank": ["upi", "wallet", "other"],
        "credit": ["credit"],
    }

    @staticmethod
    def _resolve_paymode_label(payments):
        types = [p.payment_type for p in payments if p.payment_type != "repayment"]
        if not types:
            return "UNPAID"
        labels = []
        for t in types:
            if t == "cash":
                lbl = "CASH"
            elif t == "card":
                lbl = "VISA"
            elif t in ("upi", "wallet", "other"):
                lbl = "BANK"
            elif t == "credit":
                lbl = "CREDIT"
            else:
                lbl = t.upper()
            if lbl not in labels:
                labels.append(lbl)
        return " / ".join(labels)

    def get(self, request):
        user = request.user
        today = date.today()
        from_date = _parse_date(request.query_params.get("from_date"), today.replace(day=1))
        to_date = _parse_date(request.query_params.get("to_date"), today)
        paymode = (request.query_params.get("paymode") or "all").strip().lower()
        if paymode not in ("all", "cash", "visa", "bank", "credit"):
            paymode = "all"
        customer_id = request.query_params.get("customer")
        only_unpaid = (request.query_params.get("only_unpaid") or "").strip().lower() in ("1", "true", "yes")
        branch_obj = _resolve_branch_filter(request, user)

        orders_qs = _filter_by_org_branch(
            Order.objects.filter(inward_date__gte=from_date, inward_date__lte=to_date),
            user,
            branch_obj=branch_obj,
        )

        customer_filter_label = "ALL"
        if paymode == "credit" and customer_id:
            orders_qs = orders_qs.filter(customer_id=customer_id)
            cust = _filter_by_org_branch(Customer.objects.filter(id=customer_id), user).first()
            if cust:
                customer_filter_label = cust.name

        if paymode != "all":
            target_types = self.PAYMODE_TO_TYPES[paymode]
            orders_qs = orders_qs.filter(payments__payment_type__in=target_types).distinct()

        if paymode == "credit" and only_unpaid:
            unpaid_ids = orders_qs.with_unpaid_credit(tolerance=Decimal("0.00")).values_list("id", flat=True)
            orders_qs = orders_qs.filter(id__in=unpaid_ids)

        orders_qs = orders_qs.select_related("customer").prefetch_related("payments").order_by("inward_date", "id")

        rows = []
        tot_ex_vat = Decimal("0.000")
        tot_vat = Decimal("0.000")
        tot_inc_vat = Decimal("0.000")

        for idx, order in enumerate(orders_qs, start=1):
            inc_vat = order.total or Decimal("0.000")
            vat_amt = order.vat_price or Decimal("0.000")
            ex_vat = inc_vat - vat_amt

            tot_ex_vat += ex_vat
            tot_vat += vat_amt
            tot_inc_vat += inc_vat

            order_payments = list(order.payments.all())
            credit_sum = sum((p.received_amount or Decimal("0")) for p in order_payments if p.payment_type == "credit")
            repaid_sum = sum((p.received_amount or Decimal("0")) for p in order_payments if p.payment_type == "repayment")
            unpaid_bal = max(Decimal("0.000"), credit_sum - repaid_sum)

            notes = [p.note for p in order_payments if p.note]
            vr_dt = (
                timezone.localtime(order.created_at).strftime("%d/%m/%Y %I:%M %p")
                if order.created_at
                else (order.inward_date.strftime("%d/%m/%Y") if order.inward_date else "")
            )
            rows.append({
                "sr_no": idx,
                "id": order.id,
                "vrno": order.order_id,
                "vr_date": str(order.inward_date) if order.inward_date else "",
                "vr_datetime": vr_dt,
                "paymode": self._resolve_paymode_label(order_payments),
                "customer_name": order.customer.name if order.customer else "Walk-in",
                "amt_ex_vat": float(ex_vat),
                "vat_amt": float(vat_amt),
                "amt_inc_vat": float(inc_vat),
                "ref": notes[0] if notes else "",
                "unpaid_balance": float(unpaid_bal),
            })

        return Response({
            "company": _get_company_header(request, user, branch_obj=branch_obj),
            "period": {"from": str(from_date), "to": str(to_date)},
            "paymode": paymode.upper(),
            "customer_filter": customer_filter_label if paymode == "credit" else None,
            "only_unpaid": only_unpaid if paymode == "credit" else False,
            "count": len(rows),
            "rows": rows,
            "totals": {
                "amt_ex_vat": float(tot_ex_vat),
                "vat_amt": float(tot_vat),
                "amt_inc_vat": float(tot_inc_vat),
            },
        })


# ----------------------------- Expense Report --------------------------------

@extend_schema(
    tags=["Reports: Expenses"],
    summary="Expense Report",
    description="Expense report filtered by date range and optional GL Expense Account (`gl_account`).",
    parameters=[
        OpenApiParameter("from_date", OpenApiTypes.DATE, description="Start date (YYYY-MM-DD)"),
        OpenApiParameter("to_date", OpenApiTypes.DATE, description="End date (YYYY-MM-DD)"),
        OpenApiParameter("gl_account", OpenApiTypes.INT, description="GL Account (ACCT_MAST) ID"),
    ],
)
class ExpenseReportView(APIView):
    authentication_classes = [JWTAuthentication]
    permission_classes = [permissions.IsAuthenticated, HasAccessPermission]

    permission_map = {"GET": "expenses.view_expense"}

    def get(self, request):
        user = request.user
        today = date.today()
        from_date = _parse_date(request.query_params.get("from_date"), today.replace(day=1))
        to_date = _parse_date(request.query_params.get("to_date"), today)
        gl_account_id = request.query_params.get("gl_account")
        branch_obj = _resolve_branch_filter(request, user)

        qs = _filter_by_org_branch(
            Expense.objects.filter(
                is_active=True,
                expense_date__gte=from_date,
                expense_date__lte=to_date,
            ),
            user,
            branch_obj=branch_obj,
        ).select_related("gl_account", "category", "vr_type", "vat").order_by("expense_date", "id")

        gl_account_label = "ALL"
        if gl_account_id:
            qs = qs.filter(gl_account_id=gl_account_id)
            acc = _filter_by_org_branch(ACCT_MAST.objects.filter(id=gl_account_id), user).first()
            if acc:
                gl_account_label = f"{acc.acno} - {acc.accname}"

        rows = []
        tot_ex_vat = Decimal("0.000")
        tot_vat = Decimal("0.000")
        tot_inc_vat = Decimal("0.000")

        for idx, exp in enumerate(qs, start=1):
            ex_vat = exp.amount_ex_vat if (exp.amount_ex_vat and exp.amount_ex_vat > 0) else (exp.amount or Decimal("0.000"))
            vat_amt = exp.vat_amount or Decimal("0.000")
            inc_vat = exp.total_incl_vat if (exp.total_incl_vat and exp.total_incl_vat > 0) else (ex_vat + vat_amt)

            tot_ex_vat += ex_vat
            tot_vat += vat_amt
            tot_inc_vat += inc_vat

            vr_dt = (
                timezone.localtime(exp.created_at).strftime("%d/%m/%Y %I:%M %p")
                if exp.created_at
                else exp.expense_date.strftime("%d/%m/%Y")
            )
            ac_no = exp.gl_account.acno if exp.gl_account else ""
            ac_name = (
                exp.gl_account.accname
                if exp.gl_account
                else (exp.category.name if exp.category else "Uncategorized")
            )
            rows.append({
                "sr_no": idx,
                "id": exp.id,
                "vrno": exp.expense_no,
                "vr_date": str(exp.expense_date),
                "vr_datetime": vr_dt,
                "ac_no": ac_no,
                "ac_name": ac_name,
                "remark": exp.narration or exp.description or "",
                "amt_ex_vat": float(ex_vat),
                "vat_amt": float(vat_amt),
                "amt_inc_vat": float(inc_vat),
                "paid_to": exp.paid_to or "",
                "vatin": exp.vatin or "",
                "payment_mode": exp.payment_mode or "",
            })

        return Response({
            "company": _get_company_header(request, user, branch_obj=branch_obj),
            "period": {"from": str(from_date), "to": str(to_date)},
            "gl_account_filter": gl_account_label,
            "count": len(rows),
            "rows": rows,
            "totals": {
                "amt_ex_vat": float(tot_ex_vat),
                "vat_amt": float(tot_vat),
                "amt_inc_vat": float(tot_inc_vat),
            },
        })


# ----------------------------- Periodical Collection Report --------------------------------

@extend_schema(
    tags=["Reports: Collection"],
    summary="Periodical Collection Report",
    description=(
        "Periodical Collection Report matching Sheet 4 & client voice notes:\n"
        "- Opening Cash (cash balance up to the day before from_date)\n"
        "- Cash, Visa, Bank collections + Total, plus Credit shown separately\n"
        "- Cash and card customer receipts included in collections\n"
        "- Product Delivered Summary (actual OrderItem totals, excluding 0-qty items)\n"
        "- Product Collection Summary (actual OrderItem totals, excluding 0-qty items)\n"
        "- Checked By / Approved By sign-off section on print"
    ),
    parameters=[
        OpenApiParameter("from_date", OpenApiTypes.DATE, description="Start date (YYYY-MM-DD)"),
        OpenApiParameter("to_date", OpenApiTypes.DATE, description="End date (YYYY-MM-DD)"),
        OpenApiParameter(
            "defaults_only",
            OpenApiTypes.BOOL,
            description="Return the default end date and configured times without running the report",
        ),
        OpenApiParameter(
            "include_opening", OpenApiTypes.BOOL, description="Include opening balance (default: false)"
        ),
    ],
)
class PeriodicalCollectionReportView(APIView):
    authentication_classes = [JWTAuthentication]
    permission_classes = [permissions.IsAuthenticated, HasAccessPermission]

    permission_map = {"GET": "orders.view_order"}

    @staticmethod
    def _build_product_summary(order_qs):
        D0 = Decimal("0.000")
        items_qs = OrderItem.objects.filter(
            order__in=order_qs, quantity__gt=0
        ).only("cloth_name", "cloth_arabic_name", "service_name", "quantity", "price", "total")

        grouped = {}
        total_qty = 0
        total_amt = D0
        for oi in items_qs:
            cname = (oi.cloth_name or "Item").strip()
            car = (oi.cloth_arabic_name or "").strip()
            sname = (oi.service_name or "").strip()
            key = (cname, car, sname)
            qty = int(oi.quantity or 0)
            amt = oi.total if (oi.total and oi.total > 0) else (oi.price or D0)
            if key not in grouped:
                grouped[key] = {"qty": 0, "amount": D0}
            grouped[key]["qty"] += qty
            grouped[key]["amount"] += amt
            total_qty += qty
            total_amt += amt

        rows = [
            {
                "item": f"{cname} - {sname}" if sname else cname,
                "cloth_name": cname,
                "cloth_arabic_name": car,
                "service_name": sname,
                "qty": vals["qty"],
                "amount": float(vals["amount"]),
            }
            for (cname, car, sname), vals in sorted(
                grouped.items(), key=lambda x: (-x[1]["amount"], x[0][0], x[0][2])
            )
        ]
        return {
            "rows": rows,
            "total_amount": round(float(total_amt), 3),
            "total_quantity": total_qty,
        }

    def get(self, request):
        user = request.user
        today = date.today()
        D0 = Decimal("0.000")
        branch_obj = _resolve_branch_filter(request, user)

        org_start_t, org_end_t = _get_org_report_times(user, branch_obj=branch_obj)
        req_from_time = _parse_time(request.query_params.get("from_time"), None)
        req_to_time = _parse_time(request.query_params.get("to_time"), None)

        effective_from_time = req_from_time or org_start_t
        effective_to_time = req_to_time or org_end_t

        from_date = _parse_date(request.query_params.get("from_date"), today)
        default_to_date = (
            from_date + timedelta(days=1)
            if (effective_from_time and effective_to_time and effective_to_time <= effective_from_time)
            else from_date
        )
        if request.query_params.get("defaults_only") == "true":
            return Response({
                "to_date": default_to_date.isoformat(),
                "from_time": org_start_t.strftime("%H:%M") if org_start_t else "",
                "to_time": org_end_t.strftime("%H:%M") if org_end_t else "",
            })
        to_date = _parse_date(request.query_params.get("to_date"), default_to_date)

        inc_param = (request.query_params.get("include_opening") or "false").strip().lower()
        include_opening = inc_param not in ("0", "false", "no", "without")

        use_time_window = (
            effective_from_time is not None or effective_to_time is not None
        )
        start_time_val = effective_from_time or time(0, 0, 0)
        end_time_val = effective_to_time or time(23, 59, 59)
        if use_time_window and start_time_val == time(0, 0, 0) and (
            end_time_val.hour == 23 and end_time_val.minute == 59
        ):
            use_time_window = False

        start_dt = None
        end_dt = None
        end_inclusive = True
        if use_time_window:
            start_dt = timezone.make_aware(datetime.combine(from_date, start_time_val))
            end_dt = timezone.make_aware(datetime.combine(to_date, end_time_val))
            end_inclusive = end_time_val.hour == 23 and end_time_val.minute == 59

        end_lookup = "lte" if end_inclusive else "lt"

        orders_qs = _filter_by_org_branch(Order.objects.all(), user, branch_obj=branch_obj)
        customers_qs = _filter_by_org_branch(Customer.objects.all(), user, branch_obj=branch_obj)
        opening_due_receipts = CustomerPayment.objects.filter(
            customer__in=customers_qs, opening_due_amount__gt=0
        )
        ledger = _compute_cash_ledger(
            user,
            from_date,
            to_date,
            branch_obj=branch_obj,
            start_dt=start_dt,
            end_dt=end_dt,
            end_inclusive=end_inclusive,
            opening_due_receipts=opening_due_receipts,
        )

        if include_opening:
            opening_cash = ledger["opening_cash"]
            closing_cash = ledger["closing_cash"]
        else:
            # Without Opening Balance: start as fresh period (opening = 0, closing = period net cash)
            opening_cash = D0
            closing_cash = ledger["cash_in"] - ledger["cash_out"]

        # ── Period Collections (include repayments by their actual mode) ──
        period_payments = OrderPayment.objects.filter(order__in=orders_qs)
        if use_time_window:
            period_payments = period_payments.filter(
                **{"created_at__gte": start_dt, f"created_at__{end_lookup}": end_dt}
            )
        else:
            period_payments = period_payments.filter(
                created_at__date__gte=from_date,
                created_at__date__lte=to_date,
            )

        cash_repayment = Q(payment_type="repayment", repayment_type="cash")
        card_repayment = Q(payment_type="repayment", repayment_type="card")
        bank_modes = ["upi", "wallet", "other"]
        payment_totals = period_payments.aggregate(
            cash=Sum("received_amount", filter=Q(payment_type="cash") | cash_repayment, default=D0),
            card=Sum("received_amount", filter=Q(payment_type="card") | card_repayment, default=D0),
            bank=Sum(
                "received_amount",
                filter=Q(payment_type__in=bank_modes)
                | Q(payment_type="repayment", repayment_type__in=bank_modes),
                default=D0,
            ),
            credit=Sum("received_amount", filter=Q(payment_type="credit"), default=D0),
            cash_repaid=Sum("received_amount", filter=cash_repayment, default=D0),
            card_repaid=Sum("received_amount", filter=card_repayment, default=D0),
        )
        # Allocated receipts are already counted through OrderPayment. Add only the opening-due portion.
        opening_due_received = ledger["period_opening_due_receipts"]
        cash_total = payment_totals["cash"] + opening_due_received["cash"]
        visa_total = payment_totals["card"] + opening_due_received["card"]
        bank_total = payment_totals["bank"]
        collected_total = cash_total + visa_total + bank_total

        # ── Products Delivered Summary (qty > 0 only) ─────────────────────
        if use_time_window:
            delivered_orders = orders_qs.filter(status__icontains="deliver").filter(
                **{"updated_at__gte": start_dt, f"updated_at__{end_lookup}": end_dt}
            )
            received_orders = orders_qs.filter(
                **{"created_at__gte": start_dt, f"created_at__{end_lookup}": end_dt}
            )
        else:
            delivered_orders = orders_qs.filter(status__icontains="deliver").filter(
                Q(delivery_date__gte=from_date, delivery_date__lte=to_date)
                | Q(delivery_date__isnull=True, updated_at__date__gte=from_date, updated_at__date__lte=to_date)
            )
            received_orders = orders_qs.filter(inward_date__gte=from_date, inward_date__lte=to_date)

        delivered_summary = self._build_product_summary(delivered_orders)
        received_summary = self._build_product_summary(received_orders)

        drawer_movements = []
        for a in ledger["cash_additions"]:
            drawer_movements.append({"type": "in", "vrno": a["vrno"], "label": a["label"], "amount": a["amount"]})
        for h in ledger["cash_handovers"]:
            drawer_movements.append({"type": "out", "vrno": h["vrno"], "label": h["label"], "amount": h["amount"]})

        from_display = (
            datetime.combine(from_date, start_time_val).strftime("%d %b %Y %I:%M %p")
            if use_time_window
            else from_date.strftime("%d %b %Y")
        )
        to_display = (
            datetime.combine(to_date, end_time_val).strftime("%d %b %Y %I:%M %p")
            if use_time_window
            else to_date.strftime("%d %b %Y")
        )

        company = _get_company_header(request, user, branch_obj=branch_obj)
        return Response({
            "company": company,
            "branch_name": company["branch_name"],
            "include_opening": include_opening,
            "period": {
                "from": str(from_date),
                "to": str(to_date),
                "from_time": start_time_val.strftime("%H:%M") if use_time_window else "",
                "to_time": end_time_val.strftime("%H:%M") if use_time_window else "",
                "from_display": from_display,
                "to_display": to_display,
                "use_time_window": use_time_window,
            },
            "opening_cash": float(opening_cash),
            "closing_cash": float(closing_cash),
            "cash_inflows": float(ledger["cash_in"]),
            "cash_outflows": float(ledger["cash_out"]),
            "period_cash_expenses": float(ledger["period_cash_expenses"]),
            "period_cash_supplier_payments": float(ledger["period_cash_supplier_payments"]),
            "cash_handovers": {
                "total": float(ledger["period_cash_credits"]),
                "items": ledger["cash_handovers"],
            },
            "cash_additions": {
                "total": float(ledger["period_cash_debits"]),
                "items": ledger["cash_additions"],
            },
            "drawer_movements": drawer_movements,
            "collections": {
                "cash": float(cash_total),
                "visa": float(visa_total),
                "bank": float(bank_total),
                "card_and_bank": float(visa_total + bank_total),
                "total": float(collected_total),
                "total_with_opening": float(opening_cash + collected_total),
                "credit": float(payment_totals["credit"]),
            },
            "customer_receipts": {
                "cash": float(payment_totals["cash_repaid"] + opening_due_received["cash"]),
                "card": float(payment_totals["card_repaid"] + opening_due_received["card"]),
            },
            "product_delivered_summary": delivered_summary,
            "product_received_summary": received_summary,
            "product_collection_summary": received_summary,
        })


# ----------------------------- Daily Cash A/C Summary --------------------------------

@extend_schema(
    tags=["Reports: Daily Cash Summary"],
    summary="Daily Cash A/C Summary",
    description=(
        "Single-day Daily Cash A/C Summary matching Sheet 5:\n"
        "- Counter Sales (grouped by counter/cashier)\n"
        "- Cash / Visa / Credit breakdown (Credit excluded from Cash & Visa total)\n"
        "- Supplier Payments (grouped by supplier)\n"
        "- Expenses (grouped by GL Expense Account)\n"
        "- Cash Balance"
    ),
    parameters=[
        OpenApiParameter("report_date", OpenApiTypes.DATE, description="Single day date (YYYY-MM-DD)"),
        OpenApiParameter("from_date", OpenApiTypes.DATE, description="Alias for report_date (YYYY-MM-DD)"),
    ],
)
class DailyCashSummaryReportView(APIView):
    authentication_classes = [JWTAuthentication]
    permission_classes = [permissions.IsAuthenticated, HasAccessPermission]

    permission_map = {"GET": "orders.view_order"}

    def get(self, request):
        user = request.user
        today = date.today()
        target_date = _parse_date(
            request.query_params.get("report_date")
            or request.query_params.get("from_date")
            or request.query_params.get("date"),
            today,
        )
        D0 = Decimal("0.000")
        branch_obj = _resolve_branch_filter(request, user)

        orders_qs = _filter_by_org_branch(Order.objects.all(), user, branch_obj=branch_obj)
        expenses_qs = _filter_by_org_branch(
            Expense.objects.filter(is_active=True, expense_date=target_date),
            user,
            branch_obj=branch_obj,
        )
        cash_purchases_qs = _filter_by_org_branch(
            PurchaseInvoice.objects.filter(
                is_active=True,
                entry_type="purchase",
                invoice_date=target_date,
                paymode__iexact="cash",
            ).exclude(status__iexact="cancelled"),
            user,
            branch_obj=branch_obj,
        )
        supplier_payments_qs = _filter_by_org_branch(
            SupplierPayment.objects.filter(is_active=True, payment_date=target_date),
            user,
            branch_obj=branch_obj,
        )

        # ── Payments on target_date ────────────────────────────────────
        day_payments = OrderPayment.objects.filter(
            order__in=orders_qs,
            created_at__date=target_date,
        ).select_related("created_by", "order")

        paid_non_credit = day_payments.exclude(payment_type="credit")

        # Counter sales grouped by counter/cashier (or branch)
        counter_map = {}
        for pay in paid_non_credit:
            counter_name = (
                pay.created_by.username
                if pay.created_by
                else (pay.order.created_by.username if pay.order and pay.order.created_by else "Counter 1")
            )
            counter_map[counter_name] = counter_map.get(counter_name, D0) + (pay.received_amount or D0)

        counter_items = [
            {"label": name, "amount": float(amt)}
            for name, amt in sorted(counter_map.items(), key=lambda x: x[0])
        ]
        counter_sales_total = sum(counter_map.values(), D0)

        # Cash / Visa / Credit breakdown
        total_cash_sales = day_payments.filter(
            Q(payment_type="cash") | Q(payment_type="repayment", repayment_type="cash")
        ).aggregate(t=Coalesce(Sum("received_amount"), D0, output_field=DecimalField()))["t"]

        total_visa_sales = day_payments.filter(
            Q(payment_type__in=["card", "upi", "wallet", "other"])
            | Q(payment_type="repayment", repayment_type__in=["card", "upi", "wallet", "other"])
        ).aggregate(t=Coalesce(Sum("received_amount"), D0, output_field=DecimalField()))["t"]

        total_credit_sales = day_payments.filter(
            payment_type="credit"
        ).aggregate(t=Coalesce(Sum("received_amount"), D0, output_field=DecimalField()))["t"]

        total_cash_and_visa = total_cash_sales + total_visa_sales

        # ── Supplier Payments (combine cash purchases + explicit SupplierPayment) ──
        supplier_map = {}
        cash_supplier_total = D0

        for inv in cash_purchases_qs.select_related("supplier"):
            sup_name = inv.supplier.name if inv.supplier else "Cash Supplier"
            amt = inv.amount_inc_vat or D0
            supplier_map[sup_name] = supplier_map.get(sup_name, D0) + amt
            cash_supplier_total += amt

        for sp in supplier_payments_qs.select_related("supplier"):
            sup_name = sp.supplier.name if sp.supplier else "Supplier"
            amt = sp.amount or D0
            supplier_map[sup_name] = supplier_map.get(sup_name, D0) + amt
            if (sp.paymode or "").strip().lower() == "cash":
                cash_supplier_total += amt

        supplier_payment_items = [
            {"label": name, "amount": float(amt)}
            for name, amt in sorted(supplier_map.items(), key=lambda x: x[0])
        ]
        supplier_payment_total = sum(supplier_map.values(), D0)

        # ── Expenses grouped by GL Account / Category ──────────────────
        expense_map = {}
        cash_expense_total = D0
        for exp in expenses_qs.select_related("gl_account", "category"):
            head = (
                exp.gl_account.accname
                if exp.gl_account
                else (exp.category.name if exp.category else (exp.narration or "Other Expense"))
            )
            amt = exp.total_incl_vat if (exp.total_incl_vat and exp.total_incl_vat > 0) else (exp.amount or D0)
            expense_map[head] = expense_map.get(head, D0) + amt
            if (exp.payment_mode or "").strip().lower() == "cash":
                cash_expense_total += amt

        expense_items = [
            {"label": name, "amount": float(amt)}
            for name, amt in sorted(expense_map.items(), key=lambda x: x[0])
        ]
        expenses_total = sum(expense_map.values(), D0)

        # ── Items / Services Sold breakdown (Z-Report style, read-only from OrderItem) ──
        day_order_items = OrderItem.objects.filter(
            order__in=orders_qs.filter(inward_date=target_date)
        ).only("cloth_name", "cloth_arabic_name", "service_name", "quantity", "price", "total")

        item_service_map = {}
        items_sold_total_qty = 0
        items_sold_total_amount = D0
        for oi in day_order_items:
            cname = (oi.cloth_name or "Item").strip()
            car = (oi.cloth_arabic_name or "").strip()
            sname = (oi.service_name or "General").strip()
            key = (cname, car, sname)
            qty = int(oi.quantity or 0)
            amt = oi.total if (oi.total and oi.total > 0) else (oi.price or D0)
            if key not in item_service_map:
                item_service_map[key] = {"qty": 0, "amount": D0}
            item_service_map[key]["qty"] += qty
            item_service_map[key]["amount"] += amt
            items_sold_total_qty += qty
            items_sold_total_amount += amt

        items_sold_list = [
            {
                "cloth_name": cname,
                "cloth_arabic_name": car,
                "service_name": sname,
                "label": f"{cname} - {sname}" if sname else cname,
                "qty": vals["qty"],
                "amount": float(vals["amount"]),
            }
            for (cname, car, sname), vals in sorted(
                item_service_map.items(),
                key=lambda x: (-x[1]["amount"], x[0][0], x[0][2]),
            )
        ]

        # Match Sheet 5 formula: Cash & Visa Total - Supplier Payments - Expenses
        # Plus true Daily Cash Ledger Opening & Closing Balances (Audio 3)
        ledger = _compute_cash_ledger(user, target_date, target_date, branch_obj=branch_obj)
        cash_balance = total_cash_and_visa - supplier_payment_total - expenses_total
        cash_only_balance = total_cash_sales - cash_supplier_total - cash_expense_total

        return Response({
            "company": _get_company_header(request, user, branch_obj=branch_obj),
            "report_date": str(target_date),
            "opening_cash_balance": float(ledger["opening_cash"]),
            "counter_sales": {
                "total": float(counter_sales_total),
                "items": counter_items,
            },
            "payment_breakdown": {
                "total_cash_and_visa": float(total_cash_and_visa),
                "total_visa_sales": float(total_visa_sales),
                "total_cash_sales": float(total_cash_sales),
                "total_credit_sales": float(total_credit_sales),
            },
            "supplier_payments": {
                "total": float(supplier_payment_total),
                "items": supplier_payment_items,
            },
            "expenses": {
                "total": float(expenses_total),
                "items": expense_items,
            },
            "cash_handovers": {
                "total": float(ledger["period_cash_credits"]),
                "items": ledger["cash_handovers"],
            },
            "cash_additions": {
                "total": float(ledger["period_cash_debits"]),
                "items": ledger["cash_additions"],
            },
            "items_sold": {
                "total_qty": items_sold_total_qty,
                "total_amount": float(items_sold_total_amount),
                "items": items_sold_list,
            },
            "day_cash_in": float(ledger["cash_in"]),
            "day_cash_out": float(ledger["cash_out"]),
            "cash_balance": float(cash_balance),
            "cash_only_balance": float(cash_only_balance),
            "closing_cash_balance": float(ledger["closing_cash"]),
        })
