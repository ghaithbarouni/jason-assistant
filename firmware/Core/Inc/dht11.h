/**
 * @file    dht11.h
 * @brief   DHT11 single-wire temperature/humidity driver (PF12, TIM6 @ 1 MHz).
 */
#ifndef DHT11_H
#define DHT11_H

#include "stm32f4xx_hal.h"
#include <stdint.h>

#define DHT11_PORT GPIOF
#define DHT11_PIN  GPIO_PIN_12

typedef enum {
    DHT11_OK = 0,
    DHT11_ERR_NO_RESPONSE,
    DHT11_ERR_TIMEOUT,
    DHT11_ERR_CHECKSUM
} DHT11_Status;

typedef struct {
    uint8_t humidity_int;
    uint8_t humidity_dec;
    uint8_t temp_int;
    uint8_t temp_dec;
} DHT11_Data;

/** Bind the driver to a timer configured to tick at 1 MHz (TIM6). Starts the timer. */
void DHT11_Init(TIM_HandleTypeDef *htim_us);

/** Blocking microsecond delay using the bound timer. */
void DHT11_DelayUs(uint16_t us);

/** Perform one full read (~25 ms). Do not call faster than once per second. */
DHT11_Status DHT11_Read(DHT11_Data *out);

#endif /* DHT11_H */
