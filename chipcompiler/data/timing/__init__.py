"""SDC constraint fidelity: did iSTA understand what the designer wrote?

Three orthogonal axes describe one constraint (plan §4.6): what iSTA **did** with
the command, **why** it refused, and - computed independently - whether what it
kept still **means** what the hand-written oracle says it must. The oracle is the
only independent source; iSTA's own trace and export cannot prove iSTA right.

Deliberately absent: a Tcl parser. iSTA is the Tcl interpreter (plan §5), and a
second implementation here would only prove that two parsers agree.
"""
