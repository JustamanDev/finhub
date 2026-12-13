from django.urls import path

from assistant import views

urlpatterns = [
    path('overview/', views.OverviewView.as_view(), name='assistant-overview'),
    path('balances/', views.BalancesView.as_view(), name='assistant-balances'),
    path('categories/', views.CategoriesView.as_view(), name='assistant-categories'),
    path('summary/', views.SummaryView.as_view(), name='assistant-summary'),
    path('month-plan/', views.MonthPlanView.as_view(), name='assistant-month-plan'),
    path('recurring/', views.RecurringView.as_view(), name='assistant-recurring'),
    path('debts/', views.DebtsView.as_view(), name='assistant-debts'),
]
