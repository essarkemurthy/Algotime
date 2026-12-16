"""
algotime.monitor — alerts-only NIFTY setup monitor.

Watches NIFTY during market hours, runs the SAME pure signal functions the
backtests use (strategies/*.py) on completed 5-minute bars, and sends a Telegram
alert when a registered strategy produces a setup. It never places, modifies or
cancels an order: tests/test_monitor_no_orders.py fails the suite if any broker
order endpoint is even imported here.
"""
