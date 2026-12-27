use uarch_probes::{AbiRule, GATES};

#[test]
fn gate_registry_is_auditable() {
    for (index, gate) in GATES.iter().enumerate() {
        assert!(!gate.symbol.is_empty());
        assert!(
            !GATES[..index]
                .iter()
                .any(|other| other.symbol == gate.symbol)
        );
        assert!(
            !gate
                .require
                .iter()
                .any(|instruction| gate.deny.contains(instruction))
        );
        assert!(gate.max_instructions.is_none_or(|limit| limit > 0));
        assert!(
            gate.mca
                .is_none_or(|bound| bound.max_block_reciprocal_throughput.is_finite()
                    && bound.max_block_reciprocal_throughput > 0.0)
        );
    }
    assert!(GATES.iter().any(|gate| gate.abi == AbiRule::Registers));
    assert!(GATES.iter().any(|gate| gate.abi == AbiRule::MemoryControl));
}

#[test]
fn mixed_division_rejects_control_flow() {
    use uarch_probes::Instruction::{Call, Div, Idiv, Jcc, Udivti3};
    assert!(GATES.iter().any(|gate| {
        gate.symbol == "fast_divisor_u64_div_branchless"
            && gate.target_arch == "x86_64"
            && [Jcc, Div, Idiv, Udivti3, Call]
                .iter()
                .all(|op| gate.deny.contains(op))
            && gate.mca.is_some_and(|bound| bound.cpu == "znver4")
    }));
}
