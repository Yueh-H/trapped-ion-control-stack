// H-T-H maps a pi/4 relative phase into unequal Z-basis populations.
OPENQASM 3.0;
include "stdgates.inc";
qubit[1] q;
bit[1] c;
h q[0];
t q[0];
h q[0];
measure q[0] -> c[0];
