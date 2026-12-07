from django.urls import path
from .views import (
    DashboardKPIView,
    PnLReportView,
    CustomerListReportView,
    UnpaidCustomersReportView,
    PurchaseReportView,
    SalesReportView,
    ExpenseReportView,
    PeriodicalCollectionReportView,
    DailyCashSummaryReportView,
)

urlpatterns = [
    path("dashboard/", DashboardKPIView.as_view(), name="dashboard-kpi"),
    path("pnl/", PnLReportView.as_view(), name="pnl-report"),
    path("customers/", CustomerListReportView.as_view(), name="customer-list-report"),
    path("unpaid-customers/", UnpaidCustomersReportView.as_view(), name="unpaid-customers-report"),
    path("purchase/", PurchaseReportView.as_view(), name="purchase-report"),
    path("sales/", SalesReportView.as_view(), name="sales-report"),
    path("expenses/", ExpenseReportView.as_view(), name="expense-report"),
    path("periodical-collection/", PeriodicalCollectionReportView.as_view(), name="periodical-collection-report"),
    path("daily-cash-summary/", DailyCashSummaryReportView.as_view(), name="daily-cash-summary-report"),
]
