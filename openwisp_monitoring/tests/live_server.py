from daphne.testing import DaphneProcess
from django.conf import settings


class DashboardServerProcess(DaphneProcess):
    """
    Workaround for Python 3.14 until
    https://github.com/django/channels/issues/2240 is resolved.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.channel_layers = settings.CHANNEL_LAYERS

    def run(self):
        settings.CHANNEL_LAYERS = self.channel_layers
        super().run()
