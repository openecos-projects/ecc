// The bundled micro-design for the SDC fidelity harness (Job A) and TA-1.
//
// regA -> comb -> regB, clocked from clk. Chosen so the delays are
// hand-computable (plan §4.3): clk->q 1.0/0.8 and comb 3.0/1.2 give a setup
// slack of 10 - 4.0 = 6.0 ns and a hold slack of 2.0 ns at T = 10 ns.
//
// The port names are also the names the golden matrix addresses, so the matrix
// is written against this design and no external PDK is needed.
module micro (
  input  clk,
  input  reset,
  input  req_val,
  input  req_msg_0,
  input  req_msg_1,
  output resp_msg_0,
  output out
);

  wire reg_a_q;
  wire comb_z;

  DFF regA (
    .CK (clk),
    .D  (req_msg_0),
    .Q  (reg_a_q)
  );

  COMB comb (
    .A (reg_a_q),
    .Z (comb_z)
  );

  DFF regB (
    .CK (clk),
    .D  (comb_z),
    .Q  (out)
  );

  COMB io_comb (
    .A (req_msg_1),
    .Z (resp_msg_0)
  );

endmodule
