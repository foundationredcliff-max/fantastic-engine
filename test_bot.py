import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from decimal import Decimal

from bot import (
    MarketplaceBot,
    calculate_discount,
    format_custom_emoji,
    format_price,
    is_channel_member_status,
)
from crypto_verifier import (
    ERC20_TRANSFER_TOPIC,
    USDT_CONTRACTS,
    normalize_ton_address,
    normalize_tron_address,
    normalize_tx_hash,
    parse_bep20_verification,
    parse_btc_verification,
    parse_solana_verification,
    parse_ton_verification,
    parse_trc20_verification,
    usdt_minor_to_btc_amount,
    validate_tx_hash_format,
)


class DiscountTests(unittest.TestCase):
    def test_percentage_discount_is_capped_at_subtotal(self) -> None:
        self.assertEqual(calculate_discount(1000, "percent", 15), 150)
        self.assertEqual(calculate_discount(1000, "percent", 150), 1000)

    def test_fixed_discount_is_capped_at_subtotal(self) -> None:
        self.assertEqual(calculate_discount(1000, "fixed_minor", 250), 250)
        self.assertEqual(calculate_discount(1000, "fixed_minor", 1500), 1000)

    def test_price_formatting_uses_currency(self) -> None:
        self.assertEqual(format_price(12345, "INR"), "₹123.45")
        self.assertEqual(format_price(12345, "USDT"), "123.45 USDT")


class InlineButtonTests(unittest.TestCase):
    def test_custom_emoji_id_uses_native_icon_field(self) -> None:
        button = MarketplaceBot.make_inline_button(
            "Shop", "nav:shop", "🛍️", "5368324170671202286", "success"
        )
        self.assertEqual(button.text, "Shop")
        self.assertEqual(button.icon_custom_emoji_id, "5368324170671202286")
        self.assertEqual(button.style, "success")

    def test_fallback_emoji_is_used_without_valid_custom_id(self) -> None:
        button = MarketplaceBot.make_inline_button(
            "Shop", "nav:shop", "🛍️", "invalid-id", "primary"
        )
        self.assertEqual(button.text, "🛍️ Shop")
        self.assertIsNone(button.icon_custom_emoji_id)
        self.assertEqual(button.style, "primary")

    def test_settings_menu_keeps_screenshot_row_count(self) -> None:
        self.assertEqual(len(MarketplaceBot.settings_keyboard().inline_keyboard), 8)

    def test_product_menu_has_quantity_and_action_rows(self) -> None:
        keyboard = MarketplaceBot.product_menu_keyboard_fallback(
            product_id=42,
            quantity=3,
            stock=8,
        )
        self.assertEqual(len(keyboard.inline_keyboard), 5)
        self.assertEqual(
            [button.callback_data for button in keyboard.inline_keyboard[0]],
            [
                "quantity:down:42:3",
                "quantity:value:42:3",
                "quantity:up:42:3",
            ],
        )
        self.assertEqual(
            keyboard.inline_keyboard[1][0].callback_data,
            "buy:42:3",
        )

    def test_main_menu_keeps_customer_actions(self) -> None:
        buttons = [
            button.callback_data
            for row in MarketplaceBot.main_menu_keyboard().inline_keyboard
            for button in row
        ]
        self.assertEqual(
            buttons,
            [
                "nav:shop",
                "nav:topup",
                "settings:open",
                "nav:support",
                "nav:preorder",
                "warranty:help",
                "nav:rewards",
                "nav:freebies",
            ],
        )


class ForceJoinAndEmojiTests(unittest.TestCase):
    def test_channel_member_statuses(self) -> None:
        self.assertTrue(is_channel_member_status("member"))
        self.assertTrue(is_channel_member_status("administrator"))
        self.assertTrue(is_channel_member_status("creator"))
        self.assertTrue(is_channel_member_status("restricted", True))
        self.assertFalse(is_channel_member_status("restricted", False))
        self.assertFalse(is_channel_member_status("left"))
        self.assertFalse(is_channel_member_status("kicked"))

    def test_custom_emoji_html_and_fallback(self) -> None:
        self.assertEqual(
            format_custom_emoji("5368324170671202286", "🔥"),
            '<tg-emoji emoji-id="5368324170671202286">🔥</tg-emoji>',
        )
        self.assertEqual(format_custom_emoji("not-an-id", "🔥"), "🔥")
        self.assertEqual(format_custom_emoji(None, "💳"), "💳")


class CryptoVerifierTests(unittest.TestCase):
    def test_tx_hash_normalization_and_validation(self) -> None:
        raw_bep = "A" * 64
        norm = normalize_tx_hash("BEP20", raw_bep)
        self.assertEqual(norm, "0x" + ("a" * 64))
        self.assertTrue(validate_tx_hash_format("BEP20", norm))
        self.assertFalse(validate_tx_hash_format("TRC20", norm))
        self.assertTrue(validate_tx_hash_format("TRC20", "b" * 64))
        self.assertTrue(validate_tx_hash_format("BTC", "c" * 64))

    def test_btc_conversion(self) -> None:
        self.assertEqual(
            usdt_minor_to_btc_amount(1000, Decimal("100000")),
            "0.00010000",
        )

    def test_trc20_confirmed_and_underpayment(self) -> None:
        wallet = "TStoreWalletAddress1111111111111111"
        tx_info = {"id": "a" * 64, "blockNumber": 100, "receipt": {"result": "SUCCESS"}}
        events = {
            "data": [
                {
                    "event_name": "Transfer",
                    "contract_address": USDT_CONTRACTS["TRC20"],
                    "result": {"to": wallet, "value": "10000000"},
                }
            ]
        }
        ok = parse_trc20_verification(
            tx_info, events, 102, wallet, USDT_CONTRACTS["TRC20"], Decimal("10"), 2
        )
        self.assertEqual(ok.status, "confirmed")
        self.assertEqual(ok.confirmations, 3)

        underpaid = parse_trc20_verification(
            tx_info, events, 102, wallet, USDT_CONTRACTS["TRC20"], Decimal("12"), 1
        )
        self.assertEqual(underpaid.status, "failed")
        self.assertIn("Underpayment", underpaid.reason or "")

    def test_bep20_confirmed_pending_and_wrong_contract(self) -> None:
        wallet = "0x1111111111111111111111111111111111111111"
        to_topic = "0x" + ("0" * 24) + wallet[2:]
        amount_wei_hex = hex(10 * 10**18)
        receipt = {
            "status": "0x1",
            "blockNumber": "0x64",
            "logs": [
                {
                    "address": USDT_CONTRACTS["BEP20"],
                    "topics": [ERC20_TRANSFER_TOPIC, "0x" + "0" * 64, to_topic],
                    "data": amount_wei_hex,
                }
            ],
        }
        confirmed = parse_bep20_verification(
            receipt, "0x67", wallet, USDT_CONTRACTS["BEP20"], Decimal("10"), 3
        )
        self.assertEqual(confirmed.status, "confirmed")
        self.assertEqual(confirmed.confirmations, 4)

        pending = parse_bep20_verification(
            receipt, "0x64", wallet, USDT_CONTRACTS["BEP20"], Decimal("10"), 3
        )
        self.assertEqual(pending.status, "verifying")

        wrong_contract = parse_bep20_verification(
            receipt, "0x67", wallet, "0x9999999999999999999999999999999999999999", Decimal("10"), 1
        )
        self.assertEqual(wrong_contract.status, "failed")

    def test_ton_confirmed_and_in_progress(self) -> None:
        wallet = "EQStoreTonWalletAddress1234567890"
        payload = {
            "in_progress": False,
            "actions": [
                {
                    "type": "JettonTransfer",
                    "status": "ok",
                    "JettonTransfer": {
                        "amount": "15500000",
                        "recipient": {"address": wallet},
                        "jetton": {
                            "address": USDT_CONTRACTS["TON"],
                            "decimals": 6,
                        },
                    },
                }
            ],
        }
        ok = parse_ton_verification(
            payload, wallet, USDT_CONTRACTS["TON"], Decimal("15.5"), 1
        )
        self.assertEqual(ok.status, "confirmed")

        pending = parse_ton_verification(
            {"in_progress": True, "actions": payload["actions"]},
            wallet,
            USDT_CONTRACTS["TON"],
            Decimal("15.5"),
            1,
        )
        self.assertEqual(pending.status, "verifying")

    def test_solana_confirmed_and_failed(self) -> None:
        wallet = "SolanaStoreWallet111111111111111111111111111"
        tx_result = {
            "meta": {
                "err": None,
                "preTokenBalances": [
                    {
                        "accountIndex": 2,
                        "mint": USDT_CONTRACTS["SOLANA"],
                        "owner": wallet,
                        "uiTokenAmount": {"uiAmountString": "5.00"},
                    }
                ],
                "postTokenBalances": [
                    {
                        "accountIndex": 2,
                        "mint": USDT_CONTRACTS["SOLANA"],
                        "owner": wallet,
                        "uiTokenAmount": {"uiAmountString": "15.00"},
                    }
                ],
            }
        }
        ok = parse_solana_verification(
            tx_result, wallet, USDT_CONTRACTS["SOLANA"], Decimal("10"), 1
        )
        self.assertEqual(ok.status, "confirmed")
        self.assertEqual(ok.received_amount, "10")

        failed = parse_solana_verification(
            {"meta": {"err": {"InstructionError": [0, "Custom"]}}},
            wallet,
            USDT_CONTRACTS["SOLANA"],
            Decimal("10"),
            1,
        )
        self.assertEqual(failed.status, "failed")

    def test_btc_confirmed_unconfirmed_and_wrong_address(self) -> None:
        wallet = "bc1qstorebtcaddress0000000000000000000000"
        tx_payload = {
            "txid": "d" * 64,
            "status": {"confirmed": True, "block_height": 850000},
            "vout": [{"scriptpubkey_address": wallet, "value": 25000}],
        }
        ok = parse_btc_verification(
            tx_payload, 850001, wallet, Decimal("0.00025000"), 2
        )
        self.assertEqual(ok.status, "confirmed")
        self.assertEqual(ok.confirmations, 2)

        unconfirmed = parse_btc_verification(
            {**tx_payload, "status": {"confirmed": False}},
            850001,
            wallet,
            Decimal("0.00025000"),
            1,
        )
        self.assertEqual(unconfirmed.status, "verifying")

        wrong_addr = parse_btc_verification(
            tx_payload, 850001, "bc1qotheraddress", Decimal("0.00025000"), 1
        )
        self.assertEqual(wrong_addr.status, "failed")

    def test_tron_and_ton_address_normalization(self) -> None:
        # Official USDT TRC20 Base58 vs hex
        self.assertEqual(
            normalize_tron_address("TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"),
            "a614f803b6fd780986a42c78ec9c7f77e6ded13c",
        )
        self.assertEqual(
            normalize_tron_address("0xa614f803b6fd780986a42c78ec9c7f77e6ded13c"),
            "a614f803b6fd780986a42c78ec9c7f77e6ded13c",
        )
        # Official USDT TON Jetton Master user-friendly EQ... vs raw 0:...
        raw_ton = normalize_ton_address(USDT_CONTRACTS["TON"])
        self.assertTrue(raw_ton.startswith("0:"))
        self.assertEqual(len(raw_ton), 66)
        self.assertEqual(normalize_ton_address(raw_ton), raw_ton)


if __name__ == "__main__":
    unittest.main()
