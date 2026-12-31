FIRRTL version 1.1.0
circuit fifo_fault :
  module fifo_fault :
    input clk : Clock
    input reset : UInt<1>
    input enq_valid : UInt<1>
    input enq_data : UInt<8>
    input deq_ready : UInt<1>
    output enq_ready : UInt<1>
    output deq_valid : UInt<1>
    output deq_data : UInt<8>

    reg count : UInt<2>, clk
    reg rptr : UInt<1>, clk
    reg wptr : UInt<1>, clk
    reg slot0 : UInt<8>, clk
    reg slot1 : UInt<8>, clk

    node ready = or(lt(count, UInt<2>(2)), deq_ready)
    node valid = neq(count, UInt<2>(0))
    enq_ready <= ready
    deq_valid <= valid
    deq_data <= mux(rptr, slot1, slot0)
    node push = and(enq_valid, ready)
    node pop = and(deq_ready, valid)
    node grow = and(push, not(pop))
    node shrink = and(pop, not(push))
    node plus = bits(add(count, UInt<2>(1)), 1, 0)
    node minus = bits(sub(count, UInt<2>(1)), 1, 0)
    count <= mux(reset, UInt<2>(0), mux(grow, plus, mux(shrink, minus, count)))
    node full_push = and(eq(count, UInt<2>(2)), push)
    node advance_head = and(pop, not(full_push))
    rptr <= mux(reset, UInt<1>(0), xor(rptr, advance_head))
    wptr <= mux(reset, UInt<1>(0), xor(wptr, push))
    slot0 <= mux(reset, UInt<8>(0), mux(and(push, not(wptr)), enq_data, slot0))
    slot1 <= mux(reset, UInt<8>(0), mux(and(push, wptr), enq_data, slot1))
