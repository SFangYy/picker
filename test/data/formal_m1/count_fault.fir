FIRRTL version 1.1.0
circuit count_fault :
  module count_fault :
    input clk : Clock
    input reset : UInt<1>
    input en : UInt<1>
    output count : UInt<8>

    reg value : UInt<8>, clk
    node incremented = bits(add(value, UInt<8>(2)), 7, 0)
    value <= mux(reset, UInt<8>(0), mux(en, incremented, value))
    count <= value
