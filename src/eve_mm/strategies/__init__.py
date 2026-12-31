"""Strategy registry.

Importing this package registers all built-in strategies. To add your own:
  1. Create a module subclassing base.Strategy with @register.
  2. Import it here so it gets registered.
"""
from .base import (  # noqa: F401
    Opportunity,
    Strategy,
    StrategyContext,
    available_strategies,
    get_strategy,
    register,
    round_trip_margin,
)

# Import strategy modules so their @register decorators run.
from . import spread_capture  # noqa: F401,E402
from . import regional_arb    # noqa: F401,E402
from . import buy_order_fill  # noqa: F401,E402