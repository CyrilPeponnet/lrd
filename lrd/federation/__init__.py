"""Layer 4: Federation — how instances reach each other, and how work arrives.

Instance-to-instance federation is the **fleet** (`fleet.py`): peers publish
signed A2A cards to a bare git remote and address work at each other over it.
There is no server and no port.
"""

from lrd.federation.connectors.webhook import WebhookConnector

__all__ = ["WebhookConnector"]
