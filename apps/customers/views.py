from django.shortcuts import render
from django.http import HttpResponse 

# package imports
from rest_framework.response import Response
from django.shortcuts import render, get_object_or_404
from rest_framework.parsers import MultiPartParser, FormParser
from rest_framework import status, generics, permissions, filters
from drf_spectacular.utils import extend_schema, OpenApiParameter
from rest_framework_simplejwt.authentication import JWTAuthentication

from .services import CustomerPrioritySearchFilter, parse_customer_file, import_customers, ImportFileError, build_sample_workbook, build_sample_csv, DEFAULT_COUNTRY_CODE

# laundry mixin imports
from apps.organizations.mixins import OrgBranchQuerysetMixin

# laundry permission validator
from apps.accounts.permissions import HasAccessPermission, PermissionRequiredMixin

# laundry model imports
from .models import CustomerCategory, Customer, CustomerPayment

from .payment_services import receive_customer_payment

# laundry serializer imports
from .serializers import (
    CustomerCategorySerializer,
    CustomerSerializer,
    CustomerImportSerializer,
    CustomerPaymentRequestSerializer,
    CustomerPaymentResponseSerializer,
    CustomerPaymentListSerializer,
    CustomerPaymentDetailSerializer,
)


# Create your views here.
# customer category views
@extend_schema(tags=["Customer Categories"])
class CustomerCategoryListCreateView(
    PermissionRequiredMixin, OrgBranchQuerysetMixin, generics.ListCreateAPIView
):
    queryset = CustomerCategory.objects.all()
    serializer_class = CustomerCategorySerializer
    authentication_classes = [JWTAuthentication]
    permission_classes = [permissions.IsAuthenticated, HasAccessPermission]

    permission_map = {
        "GET": "customers.view_customercategory",
        "POST": "customers.add_customercategory",
    }

    def get_queryset(self):
        return super().get_queryset().order_by("name")


@extend_schema(tags=["Customer Categories"])
class CustomerCategoryRetrieveUpdateDestroyView(
    PermissionRequiredMixin,
    OrgBranchQuerysetMixin,
    generics.RetrieveUpdateDestroyAPIView,
):
    queryset = CustomerCategory.objects.all()
    serializer_class = CustomerCategorySerializer
    authentication_classes = [JWTAuthentication]
    permission_classes = [permissions.IsAuthenticated, HasAccessPermission]

    permission_map = {
        "GET": "customers.view_customercategory",
        "PUT": "customers.change_customercategory",
        "PATCH": "customers.change_customercategory",
        "DELETE": "customers.delete_customercategory",
    }

@extend_schema(tags=["Customers"])
class CustomerSearchView(
    PermissionRequiredMixin,
    OrgBranchQuerysetMixin,
    generics.ListAPIView,
):
    queryset = Customer.objects.all()
    serializer_class = CustomerSerializer

    authentication_classes = [JWTAuthentication]
    permission_classes = [
        permissions.IsAuthenticated,
        HasAccessPermission,
    ]

    filter_backends = [CustomerPrioritySearchFilter]
    search_fields = ["name", "mobile_number"]

    permission_map = {
        "GET": ["customers.view_customer", "orders.add_order"],
    }

    def get_queryset(self):
        return super().get_queryset().order_by("-created_at")

# customer views
@extend_schema(tags=["Customers"])
class CustomerListCreateView(
    PermissionRequiredMixin, OrgBranchQuerysetMixin, generics.ListCreateAPIView
):
    queryset = Customer.objects.all()
    serializer_class = CustomerSerializer
    authentication_classes = [JWTAuthentication]
    permission_classes = [permissions.IsAuthenticated, HasAccessPermission]

    filter_backends = [CustomerPrioritySearchFilter]
    search_fields = ["name", "mobile_number", "customer_id"]

    permission_map = {
        "GET": ["customers.view_customer", "orders.add_order"],
        "POST": ["customers.add_customer", "orders.add_order"],
    }

    def get_queryset(self):
        return super().get_queryset().order_by("-created_at")


@extend_schema(tags=["Customers"])
class CustomerRetrieveUpdateDestroyView(
    PermissionRequiredMixin,
    OrgBranchQuerysetMixin,
    generics.RetrieveUpdateDestroyAPIView,
):
    queryset = Customer.objects.all()
    serializer_class = CustomerSerializer
    authentication_classes = [JWTAuthentication]
    permission_classes = [permissions.IsAuthenticated, HasAccessPermission]

    permission_map = {
        "GET": "customers.view_customer",
        "PUT": "customers.change_customer",
        "PATCH": "customers.change_customer",
        "DELETE": "customers.delete_customer",
    }

    def destroy(self, request, *args, **kwargs):
        customer = self.get_object()

        if customer.orders.exists():
            return Response(
                {"detail": "Cannot delete customer with existing orders."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        return super().destroy(request, *args, **kwargs)


@extend_schema(tags=["Customer Categories"])
class CategoryCustomerListView(
    PermissionRequiredMixin, OrgBranchQuerysetMixin, generics.ListAPIView
):
    """
    List customers that belong to a specific CustomerCategory (by category PK).
    URL: /api/customers/categories/<pk>/customers/
    """
    queryset = Customer.objects.all()
    serializer_class = CustomerSerializer
    authentication_classes = [JWTAuthentication]
    permission_classes = [permissions.IsAuthenticated, HasAccessPermission]

    permission_map = {
        "GET": "customers.view_customer",
    }

    def get_queryset(self):
        qs = super().get_queryset()
        category_id = self.kwargs.get("pk")
        if category_id is None:
            return qs.none()
        return qs.filter(category__id=category_id).order_by("-created_at")


@extend_schema(tags=["Customers"], request={"multipart/form-data": CustomerImportSerializer})
class CustomerImportView(PermissionRequiredMixin, generics.GenericAPIView):
    serializer_class = CustomerImportSerializer
    parser_classes = [MultiPartParser, FormParser]
    authentication_classes = [JWTAuthentication]
    permission_classes = [permissions.IsAuthenticated, HasAccessPermission]

    permission_map = {"POST": "customers.add_customer"}

    def post(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        v = serializer.validated_data

        try:
            rows = parse_customer_file(v["file"])
        except ImportFileError as e:
            return Response({"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST)

        result = import_customers(
            rows,
            request,
            organization=v.get("organization"),
            branches=v.get("branches"),
            category=v.get("category"),
            country_code=(v.get("country_code") or "").strip() or DEFAULT_COUNTRY_CODE,
            dry_run=v.get("dry_run", False),
        )
        return Response(result, status=status.HTTP_200_OK)

@extend_schema(
    tags=["Customers"],
    parameters=[
        OpenApiParameter(
            "file_format", str, description="xlsx (default) or csv", enum=["xlsx", "csv"]
        )
    ],
    responses={200: bytes},
)
class CustomerImportTemplateView(PermissionRequiredMixin, generics.GenericAPIView):
    authentication_classes = [JWTAuthentication]
    permission_classes = [permissions.IsAuthenticated, HasAccessPermission]

    permission_map = {"GET": "customers.add_customer"}

    def get(self, request, *args, **kwargs):
        # NOTE: "file_format" is used instead of "format" because DRF reserves ?format=
        if request.query_params.get("file_format", "xlsx").lower() == "csv":
            content = build_sample_csv()
            content_type = "text/csv"
            filename = "customer_import_sample.csv"
        else:
            content = build_sample_workbook()
            content_type = (
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            )
            filename = "customer_import_sample.xlsx"

        response = HttpResponse(content, content_type=content_type)
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        return response

@extend_schema(
    tags=["Customer Payments"],
    summary="Receive customer payment",
    description=(
        "Receives a customer payment and automatically allocates it "
        "to opening due first, followed by the oldest unpaid orders."
    ),
    request=CustomerPaymentRequestSerializer,
    responses={201: CustomerPaymentResponseSerializer},
)
class CustomerReceivePaymentView(
    PermissionRequiredMixin,
    OrgBranchQuerysetMixin,
    generics.GenericAPIView,
):
    queryset = Customer.objects.all()
    serializer_class = CustomerPaymentRequestSerializer

    authentication_classes = [JWTAuthentication]
    permission_classes = [
        permissions.IsAuthenticated,
        HasAccessPermission,
    ]

    lookup_url_kwarg = "customer_id"

    permission_map = {
        "POST": "orders.add_orderpayment",
    }

    def post(self, request, *args, **kwargs):
        customer = self.get_object()

        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        result = receive_customer_payment(
            customer=customer,
            received_amount=serializer.validated_data["received_amount"],
            payment_mode=serializer.validated_data["payment_mode"],
            user=request.user,
        )

        receipt = result["receipt"]

        response_data = {
            "message": "Customer payment received successfully.",
            "receipt": {
                "id": receipt.id,
                "customer": receipt.customer_id,
                "received_amount": receipt.received_amount,
                "payment_mode": receipt.payment_mode,
                "opening_due_amount": receipt.opening_due_amount,
                "created_at": receipt.created_at,
            },
            "opening_due_remaining": result["opening_due_remaining"],
            "order_allocations": [
                {
                    "order_id": allocation["order_id"],
                    "allocated_amount": allocation["allocated_amount"],
                    "remaining_due": allocation["remaining_due"],
                }
                for allocation in result["order_allocations"]
            ],
            "remaining_outstanding": result["remaining_outstanding"],
        }

        response_serializer = CustomerPaymentResponseSerializer(
            response_data
        )

        return Response(
            response_serializer.data,
            status=status.HTTP_201_CREATED,
        )

class CustomerPaymentBaseView(
    PermissionRequiredMixin,
    OrgBranchQuerysetMixin,
    generics.GenericAPIView,
):
    queryset = Customer.objects.all()

    authentication_classes = [JWTAuthentication]

    permission_classes = [
        permissions.IsAuthenticated,
        HasAccessPermission,
    ]

    lookup_url_kwarg = "customer_id"

    permission_map = {
        "GET": "orders.view_orderpayment",
    }

@extend_schema(
    tags=["Customer Payments"],
    summary="List customer payments",
    description="Returns the payment history for a customer.",
)
class CustomerPaymentListView(CustomerPaymentBaseView):

    serializer_class = CustomerPaymentListSerializer

    def get(self, request, *args, **kwargs):
        customer = self.get_object()

        payments = (
            CustomerPayment.objects
            .filter(customer=customer)
            .select_related("created_by")
            .order_by("-created_at", "-pk")
        )

        page = self.paginate_queryset(payments)

        if page is not None:
            serializer = self.get_serializer(page, many=True)
            return self.get_paginated_response(serializer.data)

        serializer = self.get_serializer(payments, many=True)

        return Response(serializer.data)

@extend_schema(
    tags=["Customer Payments"],
    summary="Retrieve customer payment",
    description=(
        "Returns a customer payment receipt with its "
        "associated order allocations."
    ),
)
class CustomerPaymentRetrieveView(CustomerPaymentBaseView):

    serializer_class = CustomerPaymentDetailSerializer

    def get(self, request, *args, **kwargs):
        customer = self.get_object()

        payment = get_object_or_404(
            CustomerPayment.objects
            .filter(customer=customer)
            .select_related(
                "customer",
                "created_by",
            )
            .prefetch_related(
                "order_allocations__order",
            ),
            pk=kwargs["payment_id"],
        )

        self.check_object_permissions(request, payment)

        serializer = self.get_serializer(payment)

        return Response(serializer.data)