"""Quick entry pad: a floating window of user-defined buttons (optional package).

An entry button is a preset for the New trade ticket (side, size, price, stop, target); a position
button presses one of the selected position's own actions. The pad never places an order itself:
an entry goes through the ticket's own submit path, a position action through the page's own
buttons. Layouts are plain JSON so they can be exported and shared.
"""
