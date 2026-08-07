"""給 dax.sim 用的合成 ``device_db``。

**這裡沒有一個數字來自任何真實機台。** 主機一律 ``127.0.0.1``，RTIO channel
編號是連號的示範值，不是任何 gateware 的實際對照表。這條規則由架構測試
A5（`test_a5_no_hardcoded_hosts_or_addresses`）強制。

它刻意只宣告**這支 kernel 真的會用到的裝置**，而不是把一台真實機台的
device_db 整份抄過來：

* ``core`` / ``core_cache`` / ``core_dma``
* ``ttl_cooling`` / ``ttl_detection`` —— 兩個 TTLOut，代表冷卻與偵測窗的開關
* ``pmt0_counter`` —— EdgeCounter，讀出鏈
* ``urukul0`` 整組（spi + io_update + sw + CPLD + 一路 AD9910）—— 相干脈衝

多宣告一個裝置不是免費的：``enable_dax_sim`` 會把每個條目換成模擬驅動，
沒被用到的條目只會讓「這支 kernel 需要什麼硬體」這個問題變得更難回答。

PMT 的模擬光子源是**固定速率**（``input_freq``），與量子態無關。
這一點很重要，而且它決定了這條 lane 能宣稱什麼：見
:mod:`tisl.kernels.rabi_scan` 的 ``readout_source``。
"""

from __future__ import annotations

from typing import Any

#: 模擬用主機位址。dax.sim 不會真的連線，但 device_db 的 schema 需要它。
_SIM_HOST = "127.0.0.1"

#: 第一個示範用 RTIO channel。連號配置，與任何真實 gateware 無關。
_TTL_BASE = 0x000010
_COUNTER_BASE = 0x000030
_URUKUL_SPI = 0x010000

DEVICE_DB: dict[str, Any] = {
    "core": {
        "type": "local",
        "module": "artiq.coredevice.core",
        "class": "Core",
        "arguments": {"host": _SIM_HOST, "ref_period": 1e-9},
    },
    "core_cache": {
        "type": "local",
        "module": "artiq.coredevice.cache",
        "class": "CoreCache",
    },
    "core_dma": {
        "type": "local",
        "module": "artiq.coredevice.dma",
        "class": "CoreDMA",
    },
    "ttl_cooling": {
        "type": "local",
        "module": "artiq.coredevice.ttl",
        "class": "TTLOut",
        "arguments": {"channel": _TTL_BASE},
    },
    "ttl_detection": {
        "type": "local",
        "module": "artiq.coredevice.ttl",
        "class": "TTLOut",
        "arguments": {"channel": _TTL_BASE + 1},
    },
    # 固定速率的模擬光子源：它證明計數的接線是通的，不證明任何離子物理。
    "pmt0_counter": {
        "type": "local",
        "module": "artiq.coredevice.edge_counter",
        "class": "EdgeCounter",
        "arguments": {
            "channel": _COUNTER_BASE,
            "input_freq": 20e3,
            "input_stdev": 2e3,
            "seed": 42,
        },
    },
    "spi_urukul0": {
        "type": "local",
        "module": "artiq.coredevice.spi2",
        "class": "SPIMaster",
        "arguments": {"channel": _URUKUL_SPI},
    },
    "ttl_urukul0_io_update": {
        "type": "local",
        "module": "artiq.coredevice.ttl",
        "class": "TTLOut",
        "arguments": {"channel": _URUKUL_SPI + 1},
    },
}

# 一顆 Urukul 有 4 個 RF switch，由同一顆 CPLD 驅動。四個都宣告出來，
# 因為「哪些通道共用 CPLD」是會影響 kernel 正確性的事實：
# cpld.set_profile() 一次動到板上所有通道。少宣告會讓這件事看不出來。
for _c in range(4):
    DEVICE_DB[f"ttl_urukul0_sw{_c}"] = {
        "type": "local",
        "module": "artiq.coredevice.ttl",
        "class": "TTLOut",
        "arguments": {"channel": _URUKUL_SPI + 2 + _c},
    }

DEVICE_DB |= {
    "urukul0_cpld": {
        "type": "local",
        "module": "artiq.coredevice.urukul",
        "class": "CPLD",
        "arguments": {
            "spi_device": "spi_urukul0",
            "sync_device": None,
            "io_update_device": "ttl_urukul0_io_update",
            "refclk": 125e6,
            "clk_sel": 2,
        },
    },
    "dds_raman": {
        "type": "local",
        "module": "artiq.coredevice.ad9910",
        "class": "AD9910",
        "arguments": {
            "pll_n": 32,
            "chip_select": 4,
            "cpld_device": "urukul0_cpld",
            "sw_device": "ttl_urukul0_sw0",
        },
    },
    # 第二路 DDS。**一顆 AD9910 只發得出一個 tone**，而 MS 閘是雙色的，
    # 所以紅、藍邊帶各佔一路，輸出在射頻端合成。這不是為了方便測試，
    # 是這個閘在 Urukul 上唯一做得出來的接法。
    #
    # 兩路共用 urukul0_cpld ⇒ 共用 profile 選擇腳位。對 MS 來說這剛好是
    # 想要的：一次 set_profile 就讓兩色同步換相位，不會有一色先換的縫隙。
    "dds_raman_blue": {
        "type": "local",
        "module": "artiq.coredevice.ad9910",
        "class": "AD9910",
        "arguments": {
            "pll_n": 32,
            "chip_select": 5,
            "cpld_device": "urukul0_cpld",
            "sw_device": "ttl_urukul0_sw1",
        },
    },
}

#: kernel 會 ``get_device`` 的名字。adapter 用它做 preflight，
#: 這樣「device_db 少一個裝置」會在執行前被抓到，而不是跑到一半才死。
REQUIRED_DEVICES: tuple[str, ...] = (
    "core",
    "ttl_cooling",
    "ttl_detection",
    "pmt0_counter",
    "dds_raman",
)

#: MS 閘額外需要的第二路 DDS。與 REQUIRED_DEVICES 分開列，是因為
#: 不跑糾纏閘的 kernel 不該因為缺一路 DDS 而被擋下來。
MS_GATE_DEVICES: tuple[str, ...] = ("dds_raman", "dds_raman_blue")
