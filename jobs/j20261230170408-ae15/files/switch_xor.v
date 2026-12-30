module switch_xor(input wire sw1, input wire sw2, output wire led_n);
    assign led_n = ~(sw1 ^ sw2);
endmodule
