from django.shortcuts import render
from django.http import HttpResponse 

# package imports
from rest_framework.response import Response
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
from .models import CustomerCategory, Customer

# laundry serializer imports
from .serializers import CustomerCategorySerializer, CustomerSerializer, CustomerImportSerializer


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