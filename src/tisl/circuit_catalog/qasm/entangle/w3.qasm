// (|001> + |010> + |100>)/sqrt(3), with q0 the least-significant state-vector bit.
OPENQASM 3.0;
include "stdgates.inc";
qubit[3] q;
bit[3] c;
x q[0];
ry(1.9106332362490186) q[1];
cx q[1], q[0];
cry(1.5707963267948966) q[1], q[2];
cx q[2], q[1];
measure q[0] -> c[0];
measure q[1] -> c[1];
measure q[2] -> c[2];
