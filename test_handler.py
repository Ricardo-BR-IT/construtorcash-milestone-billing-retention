import pytest
from decimal import Decimal
from handler import execute_action, handle_webhook


def test_calculate_retention_release_default_payload():
    payload = {
        "contract_value": 150000,
        "milestone_percent": 30,
        "retention_percent": 5,
        "days_late": 12,
        "monthly_interest_rate": 1.0,
        "late_fee_fixed_percent": 2.0,
        "include_federal_tax": True,
    }
    result = execute_action("calculate_retention_release", payload, {})
    
    # Verify retention amount: 150000 * 5% = 7500.00
    assert result["retention_amount"] == 7500.0
    
    # Verify taxes are present and correct
    expected_taxes = {
        "ISS": 150.00,       # 7500 * 0.02
        "IRRF": 112.50,      # 7500 * 0.015
        "CSLL": 75.00,       # 7500 * 0.01
        "PIS": 48.75,        # 7500 * 0.0065
        "COFINS": 236.25,    # 7500 * 0.0315
        "FIXED": 20.00,      # Fixed administrative tax
    }
    assert result["taxes"] == expected_taxes
    
    # Verify net retention: 7500 - (150 + 112.50 + 75 + 48.75 + 236.25 + 20) = 6857.50
    total_taxes = sum(expected_taxes.values())
    expected_net = 7500.0 - total_taxes
    assert result["net_retention"] == expected_net


def test_simulate_late_fee_and_pix_recovery_edge_cases():
    # Test simulate_late_fee with realistic B2B values
    late_fee_payload = {
        "contract_value": 250000,
        "days_late": 45,
        "monthly_interest_rate": 1.5,
        "late_fee_fixed_percent": 3.0,
    }
    late_fee_result = execute_action("simulate_late_fee", late_fee_payload, {})
    
    # Fixed fee: 250000 * 3% = 7500.00
    assert late_fee_result["fixed_fee"] == 7500.0
    
    # Interest: 250000 * 1.5% * 45/30 = 250000 * 0.015 * 1.5 = 5625.00
    assert late_fee_result["interest"] == 5625.0
    
    # Total: 7500 + 5625 = 13125.00
    assert late_fee_result["total_late_fee"] == 13125.0
    
    # Test generate_pix_recovery_qr with edge case values
    pix_payload = {
        "contract_value": 0.01,  # Minimum amount
        "pix_key": "test@example.com",
        "description": "Test Recovery",
    }
    pix_result = execute_action("generate_pix_recovery_qr", pix_payload, {})
    
    assert pix_result["amount"] == 0.01
    assert "pix_br_code" in pix_result
    assert len(pix_result["pix_br_code"]) > 0
    # BRCode should end with 4-character CRC
    assert len(pix_result["pix_br_code"][-4:]) == 4
    assert all(c in "0123456789ABCDEF" for c in pix_result["pix_br_code"][-4:])


def test_handle_webhook_payment_failed_event():
    # Simulate a realistic Asaas webhook for payment failure
    event_type = "invoice.payment_failed"
    payload = {
        "value": 100000,
        "days_late": 15,
        "interest_rate": 1.2,
        "late_fee_percent": 2.5,
    }
    tenant_ctx = {"access_token": "test_token_123"}
    
    result = handle_webhook(event_type, payload, tenant_ctx)
    
    # Verify handled is True
    assert result["handled"] is True
    assert result["event_type"] == event_type
    
    # Verify late fee calculation was performed
    assert "fixed_fee" in result
    assert "interest" in result
    assert "total_late_fee" in result
    
    # Fixed fee: 100000 * 2.5% = 2500.00
    assert result["fixed_fee"] == 2500.0
    
    # Interest: 100000 * 1.2% * 15/30 = 100000 * 0.012 * 0.5 = 600.00
    assert result["interest"] == 600.0
    
    # Total: 2500 + 600 = 3100.00
    assert result["total_late_fee"] == 3100.0
    
    # Verify Asaas sync was included
    assert "asaas_sync" in result
    assert result["asaas_sync"]["endpoint"] == "https://api.asaas.com/v3/sync"
    assert result["asaas_sync"]["headers"]["Authorization"] == "Bearer test_token_123"


def test_boundary_and_invalid_values():
    # Test zero contract value
    zero_payload = {
        "contract_value": 0,
        "retention_percent": 5,
        "include_federal_tax": True,
    }
    zero_result = execute_action("calculate_retention_release", zero_payload, {})
    assert zero_result["retention_amount"] == 0.0
    assert zero_result["net_retention"] == 0.0
    # No taxes should be applied when retention is 0
    assert zero_result["taxes"] == {}
    
    # Test unknown action
    with pytest.raises(ValueError, match="Unknown action"):
        execute_action("unknown_action", {}, {})
    
    # Test invalid payload type
    with pytest.raises(ValueError, match="payload must be a dict"):
        execute_action("calculate_retention_release", "not_a_dict", {})
    
    # Test invalid action type
    with pytest.raises(ValueError, match="action must be a string"):
        execute_action(123, {}, {})
    
    # Test webhook with unhandled event type
    result = handle_webhook("unknown.event", {"value": 100}, {})
    assert result["handled"] is False
    assert result["event_type"] == "unknown.event"
    assert "fixed_fee" not in result
    assert "retention_amount" not in result
    
    # Test webhook with missing payload fields (should use defaults)
    minimal_payload = {}
    result = handle_webhook("invoice.payment_failed", minimal_payload, {})
    assert result["handled"] is True
    # Should use default values: value=0, days_late=0, interest_rate=1.0, late_fee_percent=2.0
    assert result["fixed_fee"] == 0.0
    assert result["interest"] == 0.0
    assert result["total_late_fee"] == 0.0
    
    # Test negative values (should still compute, though business logic may vary)
    negative_payload = {
        "contract_value": -1000,
        "retention_percent": 5,
        "include_federal_tax": False,
    }
    negative_result = execute_action("calculate_retention_release", negative_payload, {})
    assert negative_result["retention_amount"] == -50.0
    assert negative_result["net_retention"] == -50.0
    assert negative_result["taxes"] == {}