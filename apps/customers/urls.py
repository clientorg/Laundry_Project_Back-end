from django.urls import path

# laundry view imports
from .views import (
    # customer category views
    CustomerSearchView,
    CustomerCategoryListCreateView,
    CustomerCategoryRetrieveUpdateDestroyView,
    # customer views
    CustomerListCreateView,
    CustomerRetrieveUpdateDestroyView,
    CategoryCustomerListView,
    CustomerImportView,
    CustomerImportTemplateView
)

urlpatterns = [
    # customer category urls
    path(
        "customer-categories/",
        CustomerCategoryListCreateView.as_view(),
        name="customer-category-list-create",
    ),
    path(
        "customer-categories/<int:pk>/",
        CustomerCategoryRetrieveUpdateDestroyView.as_view(),
        name="customer-category-detail",
    ),
    # customer urls
    path(
        "",
        CustomerListCreateView.as_view(),
        name="customer-list-create",
    ),
    path(
        "<int:pk>/",
        CustomerRetrieveUpdateDestroyView.as_view(),
        name="customer-detail",
    ),
    path(
    "search/",
    CustomerSearchView.as_view(),
    name="customer-search",
),
    path("categories/<int:pk>/customers/", CategoryCustomerListView.as_view(), name="category-customers"),
    path("import/", CustomerImportView.as_view(), name="customer-import"),
    path("import/template/", CustomerImportTemplateView.as_view(), name="customer-import-template"),
]
