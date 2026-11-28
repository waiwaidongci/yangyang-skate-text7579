"""Register all SQLAlchemy tables in every entry point using this package."""

from .account import Account
from .audit import Audit
from .dataset import Dataset
from .review import Review
from .run import Run
from .spotcheck import SpotCheck

__all__ = ['Account', 'Audit', 'Dataset', 'Review', 'Run', 'SpotCheck']
