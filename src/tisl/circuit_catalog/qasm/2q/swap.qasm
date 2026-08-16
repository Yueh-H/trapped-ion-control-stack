// Move the excitation from q0 to q1 through an abstract SWAP.
OPENQASM 3.0;
include "stdgates.inc";
qubit[2] q;
bit[2] c;
x q[0];
swap q[0], q[1];
measure q[0] -> c[0];
measure q[1] -> c[1];
