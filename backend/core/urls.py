from django.urls import path

from . import views, workflow_views as workflow

app_name = "core"
urlpatterns = [
    path("health", views.HealthView.as_view(), name="health"),
    path("auth/session", views.SessionView.as_view(), name="session"),
    path("auth/login", views.LoginView.as_view(), name="login"),
    path("auth/logout", views.LogoutView.as_view(), name="logout"),
    path("runs", workflow.RunsView.as_view(), name="runs"),
    path("runs/mine", workflow.MyRunsView.as_view(), name="my-runs"),
    path("runs/<uuid:r>/candidates", workflow.CandidatesView.as_view(), name="candidates"),
    path("runs/<uuid:r>/lock", workflow.LockView.as_view(), name="lock"),
    path("runs/<uuid:r>/abort", workflow.AbortView.as_view(), name="abort"),
    path("quests", workflow.AskView.as_view(), name="ask"),
    path("quests/mine", workflow.MyQuestsView.as_view(), name="my-quests"),
    path("quests/<uuid:q>/accept", workflow.AddView.as_view(), name="accept"),
    path("quests/<uuid:q>/skip", workflow.SkipView.as_view(), name="skip"),
    path("quests/<uuid:q>/cancel", workflow.CancelView.as_view(), name="cancel"),
    path("quests/<uuid:q>/report", workflow.ReportView.as_view(), name="report"),
    path("quests/<uuid:q>/collect", workflow.CollectView.as_view(), name="collect"),
    path("quests/<uuid:q>/code", workflow.CodeView.as_view(), name="code"),
    path("quests/<uuid:q>/verify", workflow.VerifyView.as_view(), name="verify"),
    path("quests/<uuid:q>", workflow.QuestDetailView.as_view(), name="quest-detail"),
    path("locations", views.LocationsView.as_view(), name="locations"),
]
