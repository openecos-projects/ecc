"""Invocation, termination and step worker records."""

from pathlib import Path

# The package carries links to the checked-in contracts. Wheel and frozen
# builds materialize the same files alongside the protocol.
CONTRACTS = Path(__file__).with_name("contracts")
