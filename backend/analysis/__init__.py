"""Deterministic market analysis (no I/O, no LLM).

Every function here is pure: same input, same output. The AI layer may only
interpret results produced here; it never recomputes or replaces them.
Series are aligned lists where index i is candle i; warm-up values are None.
"""
