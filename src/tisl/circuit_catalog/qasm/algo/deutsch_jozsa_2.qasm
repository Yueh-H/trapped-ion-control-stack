// Balanced oracle f(x)=x0 XOR x1; ancilla q2 remains unmeasured.
OPENQASM 3.0;
include "stdgates.inc";
qubit[3] q;
bit[2] c;
x q[2];
h q[2];
h q[0];
h q[1];
cx q[0], q[2];
cx q[1], q[2];
h q[0];
h q[1];
measure q[0] -> c[0];
measure q[1] -> c[1];
