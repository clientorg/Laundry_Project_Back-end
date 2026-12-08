from decimal import Decimal

from django.db import transaction
from django.db.models import DecimalField, Q, Sum, Value
from django.db.models.functions import Coalesce

from rest_framework.exceptions import ValidationError

from apps.customers.models import Customer, CustomerPayment
from apps.orders.models import Order, OrderPayment


ZERO = Decimal("0.000")
MONEY_FIELD = DecimalField(max_digits=12, decimal_places=3)

def _get_customer_orders_for_user(customer, user):
    """
    Restrict customer orders to the user's organization or branches.
    """

    queryset = Order.objects.filter(customer=customer)

    if user.organization_id:
        queryset = queryset.filter(
            Q(organization_id=user.organization_id)
            | Q(branches__parent_id=user.organization_id)
        )

    elif user.branches.exists():
        queryset = queryset.filter(
            branches__in=user.branches.all()
        )

    else:
        return Order.objects.none()

    # Use a subquery so the outer locking query selects only Order rows.
    return Order.objects.filter(
        pk__in=queryset.values("pk")
    )

@transaction.atomic
def receive_customer_payment(*, customer, received_amount, payment_mode, user):
    """
    Receive a customer payment and automatically allocate it in this order:

    1. Opening due.
    2. Oldest unpaid order.
    3. Next oldest unpaid order.

    Partial order repayments are supported.
    """

    # Validate the amount.
    if received_amount <= ZERO:
        raise ValidationError({
            "received_amount": "Received amount must be greater than zero."
        })

    if payment_mode not in ("cash", "card"):
        raise ValidationError({
            "payment_mode": "Payment mode must be cash or card."
        })

    # Lock customer to prevent concurrent customer receipt allocations.
    customer = Customer.objects.select_for_update().get(pk=customer.pk)

    # Calculate remaining opening due.
    opening_due = customer.opening_due or ZERO

    opening_due_paid = (
        CustomerPayment.objects.filter(customer=customer)
        .aggregate(
            total=Coalesce(
                Sum("opening_due_amount"),
                Value(ZERO),
                output_field=MONEY_FIELD,
            )
        )["total"]
    )

    opening_due_remaining = max(
        ZERO,
        opening_due - opening_due_paid,
    )

    # Lock customer's orders in chronological order.
    orders = list(
        _get_customer_orders_for_user(customer, user)
        .select_for_update()
        .order_by("created_at", "pk")
    )

    order_ids = [order.pk for order in orders]

    # Calculate outstanding credit for every order.
    order_payment_totals = (
        OrderPayment.objects.filter(order_id__in=order_ids)
        .values("order_id")
        .annotate(
            total_credit=Coalesce(
                Sum(
                    "received_amount",
                    filter=Q(payment_type="credit"),
                ),
                Value(ZERO),
                output_field=MONEY_FIELD,
            ),
            total_repaid=Coalesce(
                Sum(
                    "received_amount",
                    filter=Q(payment_type="repayment"),
                ),
                Value(ZERO),
                output_field=MONEY_FIELD,
            ),
        )
    )

    totals_by_order = {
        row["order_id"]: row
        for row in order_payment_totals
    }

    # Collect orders with outstanding balances.
    unpaid_orders = []
    orders_outstanding = ZERO

    for order in orders:
        totals = totals_by_order.get(order.pk)

        if not totals:
            continue

        unpaid = max(
            ZERO,
            totals["total_credit"] - totals["total_repaid"],
        )

        if unpaid > ZERO:
            unpaid_orders.append((order, unpaid))
            orders_outstanding += unpaid

    total_outstanding = opening_due_remaining + orders_outstanding

    # Do not allow overpayment.
    if received_amount > total_outstanding:
        raise ValidationError({
            "received_amount": (
                f"Payment exceeds outstanding balance. "
                f"Outstanding amount: {total_outstanding:.3f}"
            )
        })

    # Allocate opening due first.
    opening_due_allocation = min(
        received_amount,
        opening_due_remaining,
    )

    remaining_amount = received_amount - opening_due_allocation

    # Create the customer-level receipt.
    receipt = CustomerPayment.objects.create(
        customer=customer,
        received_amount=received_amount,
        payment_mode=payment_mode,
        opening_due_amount=opening_due_allocation,
        created_by=user,
    )

    # Allocate remaining amount to oldest unpaid orders.
    allocations = []

    for order, unpaid_amount in unpaid_orders:
        if remaining_amount <= ZERO:
            break

        allocated_amount = min(
            remaining_amount,
            unpaid_amount,
        )

        order_payment = OrderPayment.objects.create(
            order=order,
            customer_payment=receipt,
            payment_type="repayment",
            repayment_type=payment_mode,
            received_amount=allocated_amount,
            created_by=user,
            updated_by=user,
        )

        allocations.append({
            "payment": order_payment,
            "order_id": order.order_id,
            "allocated_amount": allocated_amount,
            "remaining_due": unpaid_amount - allocated_amount,
        })

        remaining_amount -= allocated_amount

    return {
        "receipt": receipt,
        "opening_due_remaining": (
            opening_due_remaining - opening_due_allocation
        ),
        "order_allocations": allocations,
        "remaining_outstanding": total_outstanding - received_amount,
    }