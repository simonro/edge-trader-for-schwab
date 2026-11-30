"""Watch: Level 1 on the selected position and alerts on open stock positions (optional package).

Watch and notify only. Nothing in this package can place, change or cancel an order: it is handed
copies of what the poller saw (positions, their stops and targets, quotes) and never the trader or
a Schwab client. Prices come from the poller's own 3 s quote read; when a local Scanner offers its
tick relay (EDGE_WATCH_RELAY), held stocks also get its live last-trade ticks. Alerts show on the
page and, when a bot token is set and the switch is on, go to Telegram.
"""
