"""Auto-generated AFE-Pilot v2.0 Python Calibration Driver (mirrors afe_cal_driver.c)."""

from __future__ import annotations

ADS1115_I2C_ADDR = 0x48
ADS1115_CONFIG_WORD = 0xC0E3
ADS1115_FSR_VOLTS = 6.144
ADS1115_LSB_VOLTS = 0.0001875

TARGET_GAIN_VV = 50.0
MEASURED_GAIN_VV = 49.439606
GAIN_CORRECTION_FACTOR = 1.0113349204279662
TARGET_VBIAS_VOLTS = 2.5
MEASURED_VBIAS_VOLTS = 2.5
DC_OFFSET_ERR_VOLTS = 0.0


def ads1115_volts_to_raw(volts: float) -> int:
    """Quantize an analog voltage into a signed 16-bit ADS1115 conversion code."""
    code = int(round(volts / ADS1115_LSB_VOLTS))
    return max(-32768, min(32767, code))


def ads1115_raw_to_volts(raw_code: int) -> float:
    """Convert a signed 16-bit ADS1115 conversion code back to Volts."""
    return float(raw_code) * ADS1115_LSB_VOLTS


def recover_input_uncalibrated(v_adc_volts: float) -> float:
    """Naive recovery using nominal target gain & target bias (exposes raw E24 hardware error)."""
    return (v_adc_volts - TARGET_VBIAS_VOLTS) / TARGET_GAIN_VV


def recover_input_volts(v_adc_volts: float) -> float:
    """Jointly calibrated input recovery compensating SPICE-measured gain & DC bias errors."""
    return (v_adc_volts - MEASURED_VBIAS_VOLTS) / MEASURED_GAIN_VV


def recover_input_from_raw(raw_code: int) -> float:
    """Jointly calibrated input recovery directly from 16-bit ADS1115 raw ADC code."""
    return recover_input_volts(ads1115_raw_to_volts(raw_code))


def compensate_output_volts(v_adc_volts: float) -> float:
    """Map measured hardware output voltage onto ideal target-gain / target-bias transfer curve."""
    return (v_adc_volts - MEASURED_VBIAS_VOLTS) * GAIN_CORRECTION_FACTOR + TARGET_VBIAS_VOLTS
