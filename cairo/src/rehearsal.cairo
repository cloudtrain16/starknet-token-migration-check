use starknet::syscalls::{call_contract_syscall, deploy_syscall};
use starknet::{ContractAddress, SyscallResultTrait};

#[starknet::contract]
mod LegacyToken {
    use openzeppelin_token::erc20::{ERC20Component, ERC20HooksEmptyImpl};
    use starknet::ContractAddress;

    component!(path: ERC20Component, storage: erc20, event: TokenEvent);
    #[abi(embed_v0)]
    impl ERC20 = ERC20Component::ERC20Impl<ContractState>;
    impl Internal = ERC20Component::InternalImpl<ContractState>;
    impl EightDecimals of ERC20Component::ImmutableConfig {
        const DECIMALS: u8 = 8;
    }

    #[storage]
    struct Storage {
        #[substorage(v0)]
        erc20: ERC20Component::Storage,
    }

    #[event]
    #[derive(Drop, starknet::Event)]
    enum Event {
        #[flat]
        TokenEvent: ERC20Component::Event,
    }

    #[constructor]
    fn constructor(ref self: ContractState, holder: ContractAddress) {
        self.erc20.initializer("Migration fixture", "FIX");
        self.erc20.mint(holder, 300_000_000);
    }
}

// This destination is compiled only in tests. It has different storage names,
// stores approvals spender-first, and exposes the camel-case ERC-20 views.
#[starknet::contract]
mod Destination {
    use starknet::ContractAddress;
    use starknet::storage::{
        Map, StorageMapReadAccess, StorageMapWriteAccess, StoragePointerReadAccess,
        StoragePointerWriteAccess,
    };

    #[storage]
    struct Storage {
        units: u256,
        credits: Map<ContractAddress, u256>,
        limits_by_spender: Map<(ContractAddress, ContractAddress), u256>,
    }

    #[constructor]
    fn constructor(
        ref self: ContractState,
        supply: u256,
        mut balances: Array<(ContractAddress, u256)>,
        mut approvals: Array<(ContractAddress, ContractAddress, u256)>,
    ) {
        self.units.write(supply);
        while let Some((owner, value)) = balances.pop_front() {
            self.credits.write(owner, value);
        }
        while let Some((owner, spender, value)) = approvals.pop_front() {
            self.limits_by_spender.write((spender, owner), value);
        }
    }

    #[external(v0)]
    fn totalSupply(self: @ContractState) -> u256 {
        self.units.read()
    }

    #[external(v0)]
    fn balanceOf(self: @ContractState, account: ContractAddress) -> u256 {
        self.credits.read(account)
    }

    #[external(v0)]
    fn allowance(self: @ContractState, owner: ContractAddress, spender: ContractAddress) -> u256 {
        self.limits_by_spender.read((spender, owner))
    }
}

fn addresses() -> Array<felt252> {
    array![0x11, 0x22, 0x33]
}

fn call(token: ContractAddress, selector: felt252, args: Array<felt252>) -> Span<felt252> {
    call_contract_syscall(token, selector, args.span()).unwrap_syscall()
}

fn read_u256(token: ContractAddress, selector: felt252, args: Array<felt252>) -> u256 {
    let mut raw = call(token, selector, args);
    let value = Serde::<u256>::deserialize(ref raw).unwrap();
    assert!(raw.is_empty());
    value
}

fn legacy() -> ContractAddress {
    let (token, _) = deploy_syscall(LegacyToken::TEST_CLASS_HASH, 0, array![0x11].span(), false)
        .unwrap_syscall();
    // Public ERC-20 operations carried out by the named local test callers.
    starknet::testing::set_contract_address(0x11.try_into().unwrap());
    call(token, selector!("transfer"), array![0x22, 100_000_000, 0]);
    call(token, selector!("approve"), array![0x44, 500, 0]);
    starknet::testing::set_contract_address(0x22.try_into().unwrap());
    call(token, selector!("approve"), array![0x44, 71, 0]);
    call(token, selector!("approve"), array![0x44, 0, 0]);
    starknet::testing::set_contract_address(0x33.try_into().unwrap());
    call(token, selector!("approve"), array![0x44, 17, 1]);
    token
}

fn restore(source: ContractAddress, variant: u32) -> ContractAddress {
    let supply = read_u256(source, selector!("total_supply"), array![]);
    let mut balances: Array<(ContractAddress, u256)> = array![];
    let mut approvals: Array<(ContractAddress, ContractAddress, u256)> = array![];
    for key in addresses() {
        let mut value = read_u256(source, selector!("balance_of"), array![key]);
        if variant == 1 && key == 0x11 {
            value -= 1;
        }
        if variant == 1 && key == 0x22 {
            value += 1;
        }
        balances.append((key.try_into().unwrap(), value));
        if variant != 2 || key != 0x33 {
            let value = read_u256(source, selector!("allowance"), array![key, 0x44]);
            approvals.append((key.try_into().unwrap(), 0x44.try_into().unwrap(), value));
        }
    }
    let mut args = array![];
    supply.serialize(ref args);
    balances.serialize(ref args);
    approvals.serialize(ref args);
    let (target, _) = deploy_syscall(
        Destination::TEST_CLASS_HASH, variant.into(), args.span(), false,
    )
        .unwrap_syscall();
    target
}

fn log_read(
    series: u32,
    token: ContractAddress,
    sel: felt252,
    args: Array<felt252>,
    key: felt252,
    spender: felt252,
) {
    let raw = call(token, sel, args);
    assert_eq!(raw.len(), 2);
    let address: felt252 = token.into();
    // All felt columns use hex, including the two unmodified ABI return words.
    println!(
        "MAPROW|{}|{:x}|{:x}|{:x}|{:x}|{:x}|{:x}",
        series,
        address,
        sel,
        key,
        spender,
        *raw.at(0),
        *raw.at(1),
    );
}

fn capture(series: u32, token: ContractAddress) {
    let supply = if series == 0 {
        selector!("total_supply")
    } else {
        selector!("totalSupply")
    };
    let balance = if series == 0 {
        selector!("balance_of")
    } else {
        selector!("balanceOf")
    };
    log_read(series, token, supply, array![], 0, 0);
    for key in addresses() {
        log_read(series, token, balance, array![key], key, 0);
        log_read(series, token, selector!("allowance"), array![key, 0x44], key, 0x44);
    }
}

#[test]
fn export_migration_views() {
    let source = legacy();
    let emitter: felt252 = source.into();
    while let Some((keys, data)) = starknet::testing::pop_log_raw(source) {
        assert_eq!(keys.len(), 3);
        assert_eq!(data.len(), 2);
        println!(
            "MAPEVENT|{:x}|{:x}|{:x}|{:x}|{:x}|{:x}",
            emitter,
            *keys.at(0),
            *keys.at(1),
            *keys.at(2),
            *data.at(0),
            *data.at(1),
        );
    }
    assert_eq!(read_u256(source, selector!("balance_of"), array![0x33]), 0);
    assert_eq!(
        read_u256(source, selector!("allowance"), array![0x33, 0x44]), u256 { low: 17, high: 1 },
    );
    capture(0, source);
    for variant in 0_u32..3_u32 {
        let target = restore(source, variant);
        capture(variant + 1, target);
    }
}
