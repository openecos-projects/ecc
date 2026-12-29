// ICS55 9T MPC Slot Quick-Start Example (mpc66-v1 five-port contract)
// - Strictly exposes only: clock, reset, io_in[65:0], io_out[65:0], io_oe[65:0]
// - Active-high async reset drives io_oe = 66'b0 and deterministic state
// - Output pins io_out[15:0] (io_oe[15:0] = 16'hFFFF when not in reset):
//     io_out[0]    : cycle heartbeat toggle
//     io_out[7:1]  : selectable-rate blink counter pattern (rate = io_in[18:16])
//     io_out[15:8] : registered input echo of io_in[23:16] (inverted when io_in[24]=1)
// - Input pins io_in[24:16] (io_oe[65:16] = 50'b0 to prevent bus contention):
//     io_in[18:16] : blink divider tap selector (0..7)
//     io_in[23:16] : 8-bit user switch / stimulus input echoed to io_out[15:8]
//     io_in[24]    : invert mask for io_out[15:8] echo

module mpc66_blink (
  input  wire        clock,
  input  wire        reset,
  input  wire [65:0] io_in,
  output wire [65:0] io_out,
  output wire [65:0] io_oe
);
  localparam [65:0] OUTPUT_MASK = 66'h0000_0000_0000_0000_FFFF;

  reg        heartbeat;
  reg [23:0] div_cnt;
  reg [6:0]  blink_pattern;
  reg [7:0]  echo_reg;

  reg        blink_tick;

  always @(*) begin
    case (io_in[18:16])
      3'd0: blink_tick = 1'b1;
      3'd1: blink_tick = (div_cnt[3:0]  == 4'hF);
      3'd2: blink_tick = (div_cnt[7:0]  == 8'hFF);
      3'd3: blink_tick = (div_cnt[11:0] == 12'hFFF);
      3'd4: blink_tick = (div_cnt[15:0] == 16'hFFFF);
      3'd5: blink_tick = (div_cnt[19:0] == 20'hFFFFF);
      3'd6: blink_tick = (div_cnt[21:0] == 22'h3FFFFF);
      default: blink_tick = (div_cnt[23:0] == 24'hFFFFFF);
    endcase
  end

  always @(posedge clock or posedge reset) begin
    if (reset) begin
      heartbeat     <= 1'b0;
      div_cnt       <= 24'd0;
      blink_pattern <= 7'b0000001;
      echo_reg      <= 8'd0;
    end else begin
      heartbeat <= ~heartbeat;
      div_cnt   <= div_cnt + 24'd1;
      if (blink_tick) begin
        blink_pattern <= {blink_pattern[5:0], blink_pattern[6]};
      end
      echo_reg <= io_in[24] ? ~io_in[23:16] : io_in[23:16];
    end
  end

  assign io_out = {50'd0, echo_reg, blink_pattern, heartbeat};
  assign io_oe  = reset ? 66'b0 : OUTPUT_MASK;
endmodule
