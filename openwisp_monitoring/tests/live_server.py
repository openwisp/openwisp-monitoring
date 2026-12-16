from daphne.testing import DaphneProcess
from django.conf import settings

from openwisp_utils.admin_theme.dashboard import DASHBOARD_TEMPLATES


class DashboardServerProcess(DaphneProcess):
    """
    Workaround for Python 3.14 until
    https://github.com/django/channels/issues/2240 is resolved.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.channel_layers = settings.CHANNEL_LAYERS
        self.chart_url = DASHBOARD_TEMPLATES[55][1]["api_url"]

    def run(self):
        settings.CHANNEL_LAYERS = self.channel_layers
        self.database_setup, self.setup = self.setup, self._setup
        super().run()

    def _setup(self):
        # Runs after Django is loaded, which registers the wrong chart URL.
        DASHBOARD_TEMPLATES[55][1]["api_url"] = self.chart_url
        self.database_setup()
