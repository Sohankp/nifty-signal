"""Offline one-month replay of the live signal engine.

This package never changes live strategy, colour, or entry thresholds. It builds
point-in-time snapshots from cached bars and calls ``evaluate_snapshot`` exactly as
the running app does. Option-chain history is not available: that strategy is
forced to NA ("no historical data"). Outcomes are graded on the underlying, not
on option P&L (no historical premiums).
"""
