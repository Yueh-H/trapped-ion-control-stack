// Current XXPhase convention: exp(-i*theta*X tensor X), so theta=pi/4 is Bell-forming.
OPENQASM 3.0;
include "stdgates.inc";
qubit[2] q;
bit[2] c;
xxphase(pi/4) q[0], q[1];
measure q[0] -> c[0];
measure q[1] -> c[1];
