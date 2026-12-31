# Pinout & STM32CubeMX Configuration — Nucleo-F439ZI

## Wiring

| Function | Module pin | Nucleo pin | MCU pin | Peripheral | Notes |
|---|---|---|---|---|---|
| DHT11 data | DATA | D8 (Arduino header) | PF12 | GPIO open-drain | 4.7–10 kΩ pull-up to 3V3; VCC 3V3 or 5V |
| MQ gas sensor | A0 | Morpho CN11/CN12 (PA0) | PA0 | ADC1_IN0 | Divide 5V output to ≤3.3V (e.g. 10k/20k) |
| LDR module | A0 | A0 (Arduino header) | PA3 | ADC1_IN3 | Power module from 3V3 |
| Light relay / LED | IN | Morpho (PB0) | PB0 | GPIO PP | Onboard LD1 (green) mirrors state |
| Fan relay / MOSFET | IN | Morpho (PB7) | PB7 | GPIO PP | Onboard LD2 (blue) mirrors state; logic-level MOSFET + flyback diode for fans |
| Servo SG90 | signal (orange) | D6 (Arduino header) | PE9 | TIM1_CH1 | Power servo from external 5V; share GND |
| VCP TX | — | ST-LINK | PD8 | USART3_TX | Routed to ST-LINK by default (SB5/SB6) |
| VCP RX | — | ST-LINK | PD9 | USART3_RX | |

> On the Nucleo-144 Arduino header, **A0 = PA3**; PA0 is only on the Morpho connector. Confirm exact Morpho pin numbers against UM1974 (Nucleo-144 user manual) for your board revision.
>
> **MQ sensors output up to 5 V** when powered from 5 V — STM32 analog pins are **not** 5 V tolerant in analog mode. Use a voltage divider.
>
> MQ sensors need a 24–48 h burn-in and ~2 min warm-up for stable readings.

## Clock tree (RCC)

| Setting | Value |
|---|---|
| HSE | **BYPASS Clock Source** (8 MHz from ST-LINK MCO) |
| PLL source | HSE |
| PLLM / PLLN / PLLP / PLLQ | 8 / 336 / 2 / 7 |
| SYSCLK / HCLK | 168 MHz |
| APB1 prescaler | /4 → PCLK1 42 MHz, **APB1 timer clock 84 MHz** |
| APB2 prescaler | /2 → PCLK2 84 MHz, **APB2 timer clock 168 MHz** |
| Flash latency | 5 WS |

(The F439 can run at 180 MHz with over-drive; 168 MHz keeps prescalers integer and the 48 MHz domain exact.)

## Peripherals in CubeMX

### USART3 (Connectivity)
- Mode: Asynchronous, 115200, 8 bits, None, 1 stop, oversampling 16
- Pins: PD8 TX, PD9 RX
- DMA Settings → Add **USART3_RX**: DMA1 Stream 1, Channel 4, Peripheral→Memory, **Circular**, byte/byte, memory increment
- NVIC: enable USART3 global interrupt (priority 2), DMA1 Stream1 (priority 1)

### ADC1 (Analog)
- IN0 and IN3 checked
- Clock prescaler PCLK2/4 (21 MHz), 12-bit, right aligned
- Scan: Disabled, Continuous: Disabled, EOC: single conversion
- Software trigger; channel is reconfigured per read in `adc_read()`, sampling 144 cycles

### TIM1 (Timers)
- Clock source: Internal
- Channel1: **PWM Generation CH1** (PE9 — remap from PA8 by clicking PE9 → TIM1_CH1)
- Prescaler: **167**, Counter period: **19999**, auto-reload preload: Enable
- PWM mode 1, pulse 1500, polarity High
- Servo mapping: `pulse_us = 1000 + deg × 1000 / 180`

### TIM6 (Timers)
- Activated, Prescaler **83**, Period **65535**, no interrupt
- Gives a free-running 1 µs counter used by `DHT11_DelayUs()`

### GPIO
- PB0: GPIO_Output, push-pull, low, label `LIGHT`
- PB7: GPIO_Output, push-pull, low, label `FAN`
- PF12: GPIO_Output, **open drain**, pull-up, high speed, label `DHT11` (driver re-inits it)
- PA0, PA3: analog (set automatically by ADC)

### SYS
- Debug: Serial Wire; Timebase: SysTick

## Project Manager
- Toolchain: STM32CubeIDE (or Makefile)
- Code generator: "Generate peripheral initialization as a pair of .c/.h files" — optional.

## Integrating the provided sources
1. Generate the project from CubeMX with the settings above.
2. Copy `dht11.*`, `actuators.*`, `json_protocol.*` into `Core/Inc` / `Core/Src`.
3. Either replace the generated `main.c` with the one in this repo, **or** keep the generated one
   and copy the user code (handles, `uart_poll_rx`, `handle_line`, main loop) into `USER CODE` blocks.
   If you keep CubeMX's `stm32f4xx_it.c` and `stm32f4xx_hal_msp.c`, delete the duplicated MSP and IRQ
   handler functions at the bottom of this `main.c` to avoid multiple-definition link errors.
4. Build & flash. Open the VCP at 115200 and you should see a `boot` line, then telemetry every second.

## Manual test from a terminal
```
{"cmd":"ping"}
{"cmd":"set","light":1,"servo":180}
{"cmd":"set","fan":true}
{"cmd":"get"}
```
