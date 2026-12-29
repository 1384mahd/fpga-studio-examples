module led_blink_1s (
    input wire clk,
    input wire rst_n,
    output reg led_n
);
    // SPC Center V1.4: 50 MHz clock, active-low LED.
    // Toggle once per second: 1 s ON and 1 s OFF.
    localparam [25:0] LAST_TICK = 26'd49_999_999;
    reg [25:0] ticks;

    always @(posedge clk) begin
        if (!rst_n) begin
            ticks <= 26'd0;
            led_n <= 1'b1;
        end else if (ticks == LAST_TICK) begin
            ticks <= 26'd0;
            led_n <= ~led_n;
        end else begin
            ticks <= ticks + 1'b1;
        end
    end
endmodule
