module increment3 (
    input wire [2:0] value,
    output wire [2:0] next_value
);
    assign next_value = value + 3'd1;
endmodule

module counter (
    input wire clk,
    input wire en,
    input wire rst,
    output reg [2:0] count = 3'd0
);
    wire [2:0] incremented;
    increment3 increment (.value(count), .next_value(incremented));

    always @(posedge clk) begin
        if (rst)
            count <= 3'd0;
        else if (en)
            count <= incremented;
    end
endmodule
