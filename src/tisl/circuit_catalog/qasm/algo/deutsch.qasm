// Balanced oracle f(x)=x; ancilla q1 remains unmeasured.
OPENQASM 3.0;
include "stdgates.inc";
qubit[2] q;
bit[1] c;
x q[1];
h q[1];
h q[0];
cx q[0], q[1];
h q[0];
measure q[0] -> c[0];
