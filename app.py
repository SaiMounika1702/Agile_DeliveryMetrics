"""
Production WSGI app wrapper for Dash dashboard.
This allows gunicorn to serve the Dash application.
"""

# MUST be done first - before any other imports that might use comm
import sys

# Create a mock comm module to prevent Dash from trying Jupyter communication
class _FakeComm:
    """Fake comm module for non-Jupyter environments"""
    def _create_comm(self, *args, **kwargs):
        # Silently fail instead of raising
        return None
    
    def __getattr__(self, name):
        if name == 'create_comm' or name == '_create_comm':
            return self._create_comm
        return None

if 'comm' not in sys.modules:
    sys.modules['comm'] = _FakeComm()

# NOW we can safely import the rest
import os
from pathlib import Path

# Set production environment flags
os.environ['DASH_HOT_RELOAD'] = 'False'
os.environ['DASH_DEBUG'] = 'False'

# Add dashboards to path
sys.path.insert(0, str(Path(__file__).parent / "dashboards"))

# Import the Dash app - comm module is now mocked so no Jupyter errors
from DeliveryMetrics_rpt1 import app

# The app object is the Dash application instance
# Gunicorn will use it as: gunicorn app:app

if __name__ == "__main__":
    # For local testing only - use Python dev server
    app.run_server(debug=False, port=8052)






