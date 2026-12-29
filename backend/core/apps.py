from django.apps import AppConfig, apps
from django.conf import settings
from django.core.checks import Error, register


class CoreConfig(AppConfig):
    name = "core"


@register(deploy=True)
def check_notice_storage(app_configs, **kwargs):
    if not settings.DEBUG and settings.DEMO_MODE and "notice" not in apps.get_app_config("comms").models:
        return [Error(
            "Student workflows require transactional Notice storage.",
            hint="Integrate comms and verify persistence before enabling the hosted demo.",
            id="core.E001",
        )]
    return []
