"""Charts workspace: candle charts with timeframes, studies and drawn levels (optional package).

A picture of the market and nothing else. This package gets no trader and no Schwab client: it reads
the candle store of the watch package, adds the symbols its charts show to the poller's one batched
quote read, and names the price history the poller should read next. It never opens a Schwab streamer
(live ticks come from a local Scanner's relay when one is set, else from the 3 s quote read), and
nothing in it can place, change or cancel an order.
"""
