OPENQASM 3.0;
include "stdgates.inc";
qubit[1] q;
bit[1] c;
rx(3.141592653589793) q[0];
measure q[0] -> c[0];
