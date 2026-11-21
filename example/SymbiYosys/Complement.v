module Complement(input clk, rst, toggle, sample, output reg alarm);
  reg a, b;
  always @(posedge clk) begin
    if (rst) begin
      a <= 0;
      b <= 1;
      alarm <= 0;
    end else begin
      if (toggle) begin
        a <= ~a;
        b <= ~b;
      end
      alarm <= sample && a && b;
    end
  end
endmodule
