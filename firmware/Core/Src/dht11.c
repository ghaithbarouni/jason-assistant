/**
 * @file    dht11.c
 * @brief   DHT11 bit-banged driver.
 *
 * Protocol:
 *  MCU pulls low >= 18 ms, releases (pull-up) 20-40 us.
 *  DHT responds: 80 us low, 80 us high.
 *  40 bits follow: each bit = 50 us low, then high for 26-28 us ("0") or 70 us ("1").
 *  Byte 4 = checksum = sum(bytes 0..3) & 0xFF.
 *
 * The pin is driven open-drain so we never have to reconfigure direction:
 * writing 1 releases the line, and the input data register reads the bus.
 */
#include "dht11.h"
#include "FreeRTOS.h"
#include "task.h"

static TIM_HandleTypeDef *s_htim;

void DHT11_Init(TIM_HandleTypeDef *htim_us)
{
    s_htim = htim_us;
    HAL_TIM_Base_Start(s_htim);

    GPIO_InitTypeDef g = {0};
    __HAL_RCC_GPIOF_CLK_ENABLE();
    g.Pin   = DHT11_PIN;
    g.Mode  = GPIO_MODE_OUTPUT_OD;
    g.Pull  = GPIO_PULLUP;            /* use an external 4.7-10k pull-up for long wires */
    g.Speed = GPIO_SPEED_FREQ_HIGH;
    HAL_GPIO_Init(DHT11_PORT, &g);
    HAL_GPIO_WritePin(DHT11_PORT, DHT11_PIN, GPIO_PIN_SET);
}

void DHT11_DelayUs(uint16_t us)
{
    __HAL_TIM_SET_COUNTER(s_htim, 0);
    while (__HAL_TIM_GET_COUNTER(s_htim) < us) { }
}

/* Wait while pin == level; return elapsed us, or 0xFFFF on timeout. */
static uint16_t wait_while(GPIO_PinState level, uint16_t timeout_us)
{
    __HAL_TIM_SET_COUNTER(s_htim, 0);
    while (HAL_GPIO_ReadPin(DHT11_PORT, DHT11_PIN) == level) {
        if (__HAL_TIM_GET_COUNTER(s_htim) > timeout_us) return 0xFFFF;
    }
    return (uint16_t)__HAL_TIM_GET_COUNTER(s_htim);
}

DHT11_Status DHT11_Read(DHT11_Data *out)
{
    uint8_t b[5] = {0};

    /* Start signal */
    HAL_GPIO_WritePin(DHT11_PORT, DHT11_PIN, GPIO_PIN_RESET);
    vTaskDelay(pdMS_TO_TICKS(20));   /* block (other tasks run) instead of busy-waiting */
    HAL_GPIO_WritePin(DHT11_PORT, DHT11_PIN, GPIO_PIN_SET);
    DHT11_DelayUs(30);

    /* Bit timing is critical: a critical section stops the scheduler and all kernel-aware
       interrupts for the ~4 ms transfer. UART RX keeps landing in RAM by circular DMA. */
    taskENTER_CRITICAL();

    if (wait_while(GPIO_PIN_SET, 100)   == 0xFFFF) { taskEXIT_CRITICAL(); return DHT11_ERR_NO_RESPONSE; }
    if (wait_while(GPIO_PIN_RESET, 100) == 0xFFFF) { taskEXIT_CRITICAL(); return DHT11_ERR_NO_RESPONSE; }
    if (wait_while(GPIO_PIN_SET, 100)   == 0xFFFF) { taskEXIT_CRITICAL(); return DHT11_ERR_NO_RESPONSE; }

    for (int i = 0; i < 40; i++) {
        if (wait_while(GPIO_PIN_RESET, 80) == 0xFFFF) { taskEXIT_CRITICAL(); return DHT11_ERR_TIMEOUT; }
        uint16_t high = wait_while(GPIO_PIN_SET, 100);
        if (high == 0xFFFF) { taskEXIT_CRITICAL(); return DHT11_ERR_TIMEOUT; }
        b[i / 8] <<= 1;
        if (high > 45) b[i / 8] |= 1;   /* ~27 us = 0, ~70 us = 1 */
    }
    taskEXIT_CRITICAL();

    if ((uint8_t)(b[0] + b[1] + b[2] + b[3]) != b[4]) return DHT11_ERR_CHECKSUM;

    out->humidity_int = b[0];
    out->humidity_dec = b[1];
    out->temp_int     = b[2];
    out->temp_dec     = b[3];
    return DHT11_OK;
}
