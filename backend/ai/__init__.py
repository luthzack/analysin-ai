"""AI interpretation of deterministic analysis evidence.

Contract: the LLM receives only an EvidencePack produced by backend.analysis
and must return an Interpretation that (a) cites evidence fact IDs for every
claim, (b) uses no numbers absent from the evidence, and (c) separates
interpretation from uncertainty and missing evidence. Output that violates
the contract is rejected, never shown as fact.
"""
