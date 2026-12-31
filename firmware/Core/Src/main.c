/**
 * @file    main.c
 * @brief   Jason ambient assistant firmware - STM32 Nucleo-F439ZI, running FreeRTOS.
 *
 * Peripherals:
 *   SYSCLK 168 MHz (HSE 8 MHz bypass from ST-LINK MCO -> PLL)
 *   TIM6   1 MHz free-running base for DHT11 microsecond timing
 *   TIM1   CH1 PWM on PE9, 1 MHz tick, ARR 19999 -> 50 Hz servo
 *   ADC1   IN0 (PA0, gas) and IN3 (PA3, LDR), 12-bit, polled
 *   USART3 PD8 TX / PD9 RX, 115200 8N1, RX via DMA1 Stream1 Ch4 circular ring buffer
 *          + IDLE-line interrupt (HAL_UARTEx_ReceiveToIdle_DMA)
 *   GPIO   PB0 light, PB7 fan, PF12 DHT11 (open-drain)
 *
 * FreeRTOS tasks - Rate Monotonic priorities (shorter period = higher priority):
 *
 *   task       period / trigger          priority  does
 *   UartRx     UART idle-line IRQ (<=20ms)   4     ring buffer -> lines -> parse -> cmdQueue
 *   Control    cmdQueue (event)              4     drive light / fan / servo, ack
 *   Sensors    200 ms                        3     ADC gas + LDR, 8x oversampled
 *   Telemetry  1000 ms                       2     JSON telemetry line to the host
 *   Dht11      2000 ms                       1     DHT11 temperature / humidity
 *
 * Inter-task communication:
 *   - ISR -> UartRx: direct-to-task notification (deferred interrupt processing)
 *   - UartRx -> Control: queue of parsed JsonCommand (producer / consumer)
 *   - shared sensor snapshot protected by a mutex (sensorMutex)
 *   - USART3 TX is shared by Control and Telemetry, protected by uartTxMutex
 *
 * Schedulability (Liu & Layland, periodic tasks, C measured worst case):
 *   Sensors  C~0.3 ms / T=200 ms   U=0.0015
 *   Telem    C~12 ms  / T=1000 ms  U=0.0120   (~110 bytes at 115200 baud, polled TX)
 *   Dht11    C~5 ms   / T=2000 ms  U=0.0025   (the 20 ms start pulse is a vTaskDelay, not CPU)
 *   total U ~ 0.016  <<  n(2^(1/n)-1) = 0.780 for n=3  -> schedulable under RMS.
 */
#include "stm32f4xx_hal.h"
#include <string.h>
#include "FreeRTOS.h"
#include "task.h"
#include "queue.h"
#include "semphr.h"
#include "dht11.h"
#include "actuators.h"
#include "json_protocol.h"

/* ------------------------------------------------------------------ handles */
ADC_HandleTypeDef  hadc1;
TIM_HandleTypeDef  htim1;
TIM_HandleTypeDef  htim6;
UART_HandleTypeDef huart3;
DMA_HandleTypeDef  hdma_usart3_rx;

/* ------------------------------------------------------------------ config */
#define TELEMETRY_PERIOD_MS 1000u
#define ADC_PERIOD_MS        200u
#define DHT_PERIOD_MS       2000u
#define RX_POLL_MS            20u    /* safety net if an idle interrupt is ever missed */
#define RX_RING_SIZE         256u    /* power of two */
#define ADC_OVERSAMPLE         8u

#define PRIO_DHT        (tskIDLE_PRIORITY + 1)
#define PRIO_TELEMETRY  (tskIDLE_PRIORITY + 2)
#define PRIO_SENSORS    (tskIDLE_PRIORITY + 3)
#define PRIO_UART       (tskIDLE_PRIORITY + 4)

/* ------------------------------------------------------------------ RTOS objects */
static TaskHandle_t      rxTask;
static QueueHandle_t     cmdQueue;
static SemaphoreHandle_t sensorMutex;
static SemaphoreHandle_t uartTxMutex;

/* ------------------------------------------------------------------ state */
static uint8_t  rx_ring[RX_RING_SIZE];  /* written by DMA (circular) */
static uint32_t rx_tail;                /* read index owned by UartRx task */
static char     line_buf[JSON_MAX_LINE];
static size_t   line_len;
static bool     line_overflow;

/* sensor snapshot: written by Sensors / Dht11, read by Telemetry - guarded by sensorMutex */
static uint16_t   gas_raw, ldr_raw;
static DHT11_Data dht = { 0 };
static bool       dht_ok;
static uint8_t    dht_err = 1;

/* ------------------------------------------------------------------ prototypes */
void SystemClock_Config(void);
static void MX_GPIO_Init(void);
static void MX_DMA_Init(void);
static void MX_USART3_UART_Init(void);
static void MX_ADC1_Init(void);
static void MX_TIM1_Init(void);
static void MX_TIM6_Init(void);
void Error_Handler(void);

static void uart_send(const char *s, size_t n);
static void uart_rx_start(void);
static void uart_drain_rx(void);
static void handle_line(const char *line);
static uint16_t adc_read(uint32_t channel);
static void publish_telemetry(void);

static void UartRxTask(void *arg);
static void ControlTask(void *arg);
static void SensorsTask(void *arg);
static void TelemetryTask(void *arg);
static void Dht11Task(void *arg);

/* ================================================================== main */
int main(void)
{
    HAL_Init();                 /* also sets NVIC priority grouping 4 (all bits preempt), as FreeRTOS needs */
    SystemClock_Config();

    MX_GPIO_Init();
    MX_DMA_Init();
    MX_USART3_UART_Init();
    MX_ADC1_Init();
    MX_TIM1_Init();
    MX_TIM6_Init();

    DHT11_Init(&htim6);
    Actuators_Init(&htim1);

    cmdQueue    = xQueueCreate(8, sizeof(JsonCommand));
    sensorMutex = xSemaphoreCreateMutex();      /* mutexes use priority inheritance */
    uartTxMutex = xSemaphoreCreateMutex();
    if (!cmdQueue || !sensorMutex || !uartTxMutex) Error_Handler();

    BaseType_t ok = pdPASS;
    ok &= xTaskCreate(UartRxTask,    "UartRx",  384, NULL, PRIO_UART,      &rxTask);
    ok &= xTaskCreate(ControlTask,   "Control", 384, NULL, PRIO_UART,      NULL);
    ok &= xTaskCreate(SensorsTask,   "Sensors", 256, NULL, PRIO_SENSORS,   NULL);
    ok &= xTaskCreate(TelemetryTask, "Telem",   384, NULL, PRIO_TELEMETRY, NULL);
    ok &= xTaskCreate(Dht11Task,     "Dht11",   256, NULL, PRIO_DHT,       NULL);
    if (ok != pdPASS) Error_Handler();

    uart_rx_start();
    static const char hello[] = "{\"type\":\"boot\",\"fw\":\"jason-2.0-freertos\"}\n";
    HAL_UART_Transmit(&huart3, (const uint8_t *)hello, sizeof hello - 1, 50);

    vTaskStartScheduler();      /* never returns */
    Error_Handler();
}

/* ================================================================== tasks */
static void UartRxTask(void *arg)
{
    (void)arg;
    for (;;) {
        /* Sleep until the UART ISR says bytes arrived (or 20 ms passes). Zero CPU while idle. */
        ulTaskNotifyTake(pdTRUE, pdMS_TO_TICKS(RX_POLL_MS));
        uart_drain_rx();
    }
}

static void ControlTask(void *arg)
{
    (void)arg;
    JsonCommand cmd;
    char out[96];
    for (;;) {
        if (xQueueReceive(cmdQueue, &cmd, portMAX_DELAY) != pdPASS) continue;   /* blocks */
        size_t n;
        switch (cmd.type) {
        case JCMD_SET:
            if (cmd.has_light) Actuators_SetLight(cmd.light);
            if (cmd.has_fan)   Actuators_SetFan(cmd.fan);
            if (cmd.has_servo) Actuators_SetServo(cmd.servo);
            n = JSON_SerializeAck("set", true, out, sizeof out);
            uart_send(out, n);
            publish_telemetry();          /* immediate state echo */
            break;
        case JCMD_GET:
            publish_telemetry();
            break;
        case JCMD_PING:
            n = JSON_SerializeAck("ping", true, out, sizeof out);
            uart_send(out, n);
            break;
        default:
            break;
        }
    }
}

static void SensorsTask(void *arg)
{
    (void)arg;
    TickType_t last = xTaskGetTickCount();
    for (;;) {
        uint32_t g = 0, l = 0;
        for (uint32_t i = 0; i < ADC_OVERSAMPLE; i++) {
            g += adc_read(ADC_CHANNEL_0);
            l += adc_read(ADC_CHANNEL_3);
        }
        xSemaphoreTake(sensorMutex, portMAX_DELAY);
        gas_raw = (uint16_t)(g / ADC_OVERSAMPLE);
        ldr_raw = (uint16_t)(l / ADC_OVERSAMPLE);
        xSemaphoreGive(sensorMutex);
        vTaskDelayUntil(&last, pdMS_TO_TICKS(ADC_PERIOD_MS));   /* fixed period, no drift */
    }
}

static void TelemetryTask(void *arg)
{
    (void)arg;
    TickType_t last = xTaskGetTickCount();
    for (;;) {
        publish_telemetry();
        vTaskDelayUntil(&last, pdMS_TO_TICKS(TELEMETRY_PERIOD_MS));
    }
}

static void Dht11Task(void *arg)
{
    (void)arg;
    vTaskDelay(pdMS_TO_TICKS(1000));   /* DHT11 needs ~1 s after power-up */
    TickType_t last = xTaskGetTickCount();
    for (;;) {
        DHT11_Data d;
        DHT11_Status st = DHT11_Read(&d);
        xSemaphoreTake(sensorMutex, portMAX_DELAY);
        dht_ok  = (st == DHT11_OK);
        dht_err = (uint8_t)st;
        if (dht_ok) dht = d;            /* keep last good value on failure */
        xSemaphoreGive(sensorMutex);
        vTaskDelayUntil(&last, pdMS_TO_TICKS(DHT_PERIOD_MS));
    }
}

/* ================================================================== app logic */
static void uart_send(const char *s, size_t n)
{
    xSemaphoreTake(uartTxMutex, portMAX_DELAY);   /* one writer at a time: lines never interleave */
    HAL_UART_Transmit(&huart3, (const uint8_t *)s, (uint16_t)n, 50);
    xSemaphoreGive(uartTxMutex);
}

static void uart_rx_start(void)
{
    rx_tail = 0;
    /* Circular DMA into rx_ring; an interrupt fires on line idle, half and full buffer. */
    if (HAL_UARTEx_ReceiveToIdle_DMA(&huart3, rx_ring, RX_RING_SIZE) != HAL_OK) Error_Handler();
}

/* ISR context: just wake the task (deferred interrupt processing). */
void HAL_UARTEx_RxEventCallback(UART_HandleTypeDef *huart, uint16_t size)
{
    (void)size;
    if (huart->Instance != USART3 || rxTask == NULL) return;
    BaseType_t woken = pdFALSE;
    vTaskNotifyGiveFromISR(rxTask, &woken);
    portYIELD_FROM_ISR(woken);
}

static void uart_drain_rx(void)
{
    uint32_t head = RX_RING_SIZE - __HAL_DMA_GET_COUNTER(&hdma_usart3_rx);
    while (rx_tail != (head & (RX_RING_SIZE - 1u))) {
        char ch = (char)rx_ring[rx_tail];
        rx_tail = (rx_tail + 1u) & (RX_RING_SIZE - 1u);

        if (ch == '\r') continue;
        if (ch == '\n') {
            if (line_overflow) {
                char out[64];
                size_t n = JSON_SerializeError("line too long", out, sizeof out);
                uart_send(out, n);
            } else if (line_len) {
                line_buf[line_len] = '\0';
                handle_line(line_buf);
            }
            line_len = 0;
            line_overflow = false;
            continue;
        }
        if (line_len < JSON_MAX_LINE - 1) line_buf[line_len++] = ch;
        else line_overflow = true;
    }
}

static void handle_line(const char *line)
{
    JsonCommand cmd;
    if (!JSON_ParseCommand(line, &cmd)) {
        char out[64];
        size_t n = JSON_SerializeError("bad json", out, sizeof out);
        uart_send(out, n);
        return;
    }
    if (xQueueSend(cmdQueue, &cmd, 0) != pdPASS) {   /* queue full: tell the host instead of blocking */
        char out[64];
        size_t n = JSON_SerializeError("busy", out, sizeof out);
        uart_send(out, n);
    }
}

static void publish_telemetry(void)
{
    const Actuator_State *a = Actuators_GetState();
    xSemaphoreTake(sensorMutex, portMAX_DELAY);
    JsonTelemetry t = {
        .temp_c    = (float)dht.temp_int + (float)dht.temp_dec / 10.0f,
        .humidity  = dht.humidity_int,
        .gas_raw   = gas_raw,
        .ldr_raw   = ldr_raw,
        .light     = a->light,
        .fan       = a->fan,
        .servo     = a->servo_deg,
        .dht_ok    = dht_ok,
        .dht_err   = dht_err,
        .uptime_ms = xTaskGetTickCount(),
    };
    xSemaphoreGive(sensorMutex);
    char out[160];
    size_t n = JSON_SerializeTelemetry(&t, out, sizeof out);
    if (n) uart_send(out, n);
}

static uint16_t adc_read(uint32_t channel)
{
    ADC_ChannelConfTypeDef c = {0};
    c.Channel      = channel;
    c.Rank         = 1;
    c.SamplingTime = ADC_SAMPLETIME_144CYCLES;
    HAL_ADC_ConfigChannel(&hadc1, &c);
    HAL_ADC_Start(&hadc1);
    uint16_t v = 0;
    if (HAL_ADC_PollForConversion(&hadc1, 5) == HAL_OK) v = (uint16_t)HAL_ADC_GetValue(&hadc1);
    HAL_ADC_Stop(&hadc1);
    return v;
}

/* If the line is noisy and an RX error occurs, HAL aborts DMA; restart it. */
void HAL_UART_ErrorCallback(UART_HandleTypeDef *huart)
{
    if (huart->Instance == USART3) {
        __HAL_UART_CLEAR_OREFLAG(huart);
        line_len = 0;
        uart_rx_start();
    }
}

/* ================================================================== RTOS hooks */
void vApplicationStackOverflowHook(TaskHandle_t t, char *name) { (void)t; (void)name; Error_Handler(); }
void vApplicationMallocFailedHook(void) { Error_Handler(); }

/* ================================================================== init */
void SystemClock_Config(void)
{
    RCC_OscInitTypeDef osc = {0};
    RCC_ClkInitTypeDef clk = {0};

    __HAL_RCC_PWR_CLK_ENABLE();
    __HAL_PWR_VOLTAGESCALING_CONFIG(PWR_REGULATOR_VOLTAGE_SCALE1);

    osc.OscillatorType = RCC_OSCILLATORTYPE_HSE;
    osc.HSEState       = RCC_HSE_BYPASS;          /* 8 MHz MCO from ST-LINK */
    osc.PLL.PLLState   = RCC_PLL_ON;
    osc.PLL.PLLSource  = RCC_PLLSOURCE_HSE;
    osc.PLL.PLLM = 8;                             /* 1 MHz VCO input */
    osc.PLL.PLLN = 336;                           /* 336 MHz VCO */
    osc.PLL.PLLP = RCC_PLLP_DIV2;                 /* 168 MHz SYSCLK */
    osc.PLL.PLLQ = 7;                             /* 48 MHz USB/RNG */
    if (HAL_RCC_OscConfig(&osc) != HAL_OK) Error_Handler();

    clk.ClockType = RCC_CLOCKTYPE_HCLK | RCC_CLOCKTYPE_SYSCLK |
                    RCC_CLOCKTYPE_PCLK1 | RCC_CLOCKTYPE_PCLK2;
    clk.SYSCLKSource   = RCC_SYSCLKSOURCE_PLLCLK;
    clk.AHBCLKDivider  = RCC_SYSCLK_DIV1;         /* HCLK 168 */
    clk.APB1CLKDivider = RCC_HCLK_DIV4;           /* PCLK1 42, TIM6 clk 84 */
    clk.APB2CLKDivider = RCC_HCLK_DIV2;           /* PCLK2 84, TIM1 clk 168 */
    if (HAL_RCC_ClockConfig(&clk, FLASH_LATENCY_5) != HAL_OK) Error_Handler();
}

static void MX_GPIO_Init(void)
{
    GPIO_InitTypeDef g = {0};
    __HAL_RCC_GPIOA_CLK_ENABLE();
    __HAL_RCC_GPIOB_CLK_ENABLE();
    __HAL_RCC_GPIOD_CLK_ENABLE();
    __HAL_RCC_GPIOE_CLK_ENABLE();
    __HAL_RCC_GPIOF_CLK_ENABLE();
    __HAL_RCC_GPIOH_CLK_ENABLE();

    /* Actuator outputs */
    HAL_GPIO_WritePin(GPIOB, LIGHT_PIN | FAN_PIN, GPIO_PIN_RESET);
    g.Pin   = LIGHT_PIN | FAN_PIN;
    g.Mode  = GPIO_MODE_OUTPUT_PP;
    g.Pull  = GPIO_NOPULL;
    g.Speed = GPIO_SPEED_FREQ_LOW;
    HAL_GPIO_Init(GPIOB, &g);

    /* Analog inputs */
    g.Pin  = GPIO_PIN_0 | GPIO_PIN_3;
    g.Mode = GPIO_MODE_ANALOG;
    g.Pull = GPIO_NOPULL;
    HAL_GPIO_Init(GPIOA, &g);

    /* PF12 (DHT11) is configured in DHT11_Init(). */
}

static void MX_DMA_Init(void)
{
    __HAL_RCC_DMA1_CLK_ENABLE();
    HAL_NVIC_SetPriority(DMA1_Stream1_IRQn, 6, 0);   /* >= configMAX_SYSCALL (5): may call FromISR APIs */
    HAL_NVIC_EnableIRQ(DMA1_Stream1_IRQn);
}

static void MX_USART3_UART_Init(void)
{
    huart3.Instance          = USART3;
    huart3.Init.BaudRate     = 115200;
    huart3.Init.WordLength   = UART_WORDLENGTH_8B;
    huart3.Init.StopBits     = UART_STOPBITS_1;
    huart3.Init.Parity       = UART_PARITY_NONE;
    huart3.Init.Mode         = UART_MODE_TX_RX;
    huart3.Init.HwFlowCtl    = UART_HWCONTROL_NONE;
    huart3.Init.OverSampling = UART_OVERSAMPLING_16;
    if (HAL_UART_Init(&huart3) != HAL_OK) Error_Handler();
}

static void MX_ADC1_Init(void)
{
    hadc1.Instance                   = ADC1;
    hadc1.Init.ClockPrescaler        = ADC_CLOCK_SYNC_PCLK_DIV4;  /* 21 MHz */
    hadc1.Init.Resolution            = ADC_RESOLUTION_12B;
    hadc1.Init.ScanConvMode          = DISABLE;
    hadc1.Init.ContinuousConvMode    = DISABLE;
    hadc1.Init.DiscontinuousConvMode = DISABLE;
    hadc1.Init.ExternalTrigConvEdge  = ADC_EXTERNALTRIGCONVEDGE_NONE;
    hadc1.Init.ExternalTrigConv      = ADC_SOFTWARE_START;
    hadc1.Init.DataAlign             = ADC_DATAALIGN_RIGHT;
    hadc1.Init.NbrOfConversion       = 1;
    hadc1.Init.DMAContinuousRequests = DISABLE;
    hadc1.Init.EOCSelection          = ADC_EOC_SINGLE_CONV;
    if (HAL_ADC_Init(&hadc1) != HAL_OK) Error_Handler();
}

static void MX_TIM1_Init(void)
{
    TIM_OC_InitTypeDef oc = {0};
    TIM_BreakDeadTimeConfigTypeDef bdt = {0};

    htim1.Instance               = TIM1;
    htim1.Init.Prescaler         = 168 - 1;        /* 168 MHz -> 1 MHz */
    htim1.Init.CounterMode       = TIM_COUNTERMODE_UP;
    htim1.Init.Period            = 20000 - 1;      /* 20 ms -> 50 Hz */
    htim1.Init.ClockDivision     = TIM_CLOCKDIVISION_DIV1;
    htim1.Init.RepetitionCounter = 0;
    htim1.Init.AutoReloadPreload = TIM_AUTORELOAD_PRELOAD_ENABLE;
    if (HAL_TIM_PWM_Init(&htim1) != HAL_OK) Error_Handler();

    oc.OCMode     = TIM_OCMODE_PWM1;
    oc.Pulse      = 1500;
    oc.OCPolarity = TIM_OCPOLARITY_HIGH;
    oc.OCFastMode = TIM_OCFAST_DISABLE;
    oc.OCIdleState = TIM_OCIDLESTATE_RESET;
    if (HAL_TIM_PWM_ConfigChannel(&htim1, &oc, TIM_CHANNEL_1) != HAL_OK) Error_Handler();

    bdt.OffStateRunMode  = TIM_OSSR_DISABLE;
    bdt.OffStateIDLEMode = TIM_OSSI_DISABLE;
    bdt.LockLevel        = TIM_LOCKLEVEL_OFF;
    bdt.BreakState       = TIM_BREAK_DISABLE;
    bdt.AutomaticOutput  = TIM_AUTOMATICOUTPUT_DISABLE;
    if (HAL_TIMEx_ConfigBreakDeadTime(&htim1, &bdt) != HAL_OK) Error_Handler();
}

static void MX_TIM6_Init(void)
{
    htim6.Instance               = TIM6;
    htim6.Init.Prescaler         = 84 - 1;         /* 84 MHz -> 1 MHz */
    htim6.Init.CounterMode       = TIM_COUNTERMODE_UP;
    htim6.Init.Period            = 0xFFFF;
    htim6.Init.AutoReloadPreload = TIM_AUTORELOAD_PRELOAD_DISABLE;
    if (HAL_TIM_Base_Init(&htim6) != HAL_OK) Error_Handler();
}

/* ================================================================== MSP (low-level) */
void HAL_UART_MspInit(UART_HandleTypeDef *h)
{
    if (h->Instance != USART3) return;
    GPIO_InitTypeDef g = {0};
    __HAL_RCC_USART3_CLK_ENABLE();
    __HAL_RCC_GPIOD_CLK_ENABLE();
    g.Pin       = GPIO_PIN_8 | GPIO_PIN_9;
    g.Mode      = GPIO_MODE_AF_PP;
    g.Pull      = GPIO_PULLUP;
    g.Speed     = GPIO_SPEED_FREQ_VERY_HIGH;
    g.Alternate = GPIO_AF7_USART3;
    HAL_GPIO_Init(GPIOD, &g);

    hdma_usart3_rx.Instance                 = DMA1_Stream1;
    hdma_usart3_rx.Init.Channel             = DMA_CHANNEL_4;
    hdma_usart3_rx.Init.Direction           = DMA_PERIPH_TO_MEMORY;
    hdma_usart3_rx.Init.PeriphInc           = DMA_PINC_DISABLE;
    hdma_usart3_rx.Init.MemInc              = DMA_MINC_ENABLE;
    hdma_usart3_rx.Init.PeriphDataAlignment = DMA_PDATAALIGN_BYTE;
    hdma_usart3_rx.Init.MemDataAlignment    = DMA_MDATAALIGN_BYTE;
    hdma_usart3_rx.Init.Mode                = DMA_CIRCULAR;
    hdma_usart3_rx.Init.Priority            = DMA_PRIORITY_HIGH;
    hdma_usart3_rx.Init.FIFOMode            = DMA_FIFOMODE_DISABLE;
    if (HAL_DMA_Init(&hdma_usart3_rx) != HAL_OK) Error_Handler();
    __HAL_LINKDMA(h, hdmarx, hdma_usart3_rx);

    HAL_NVIC_SetPriority(USART3_IRQn, 6, 0);
    HAL_NVIC_EnableIRQ(USART3_IRQn);
}

void HAL_ADC_MspInit(ADC_HandleTypeDef *h)
{
    if (h->Instance == ADC1) __HAL_RCC_ADC1_CLK_ENABLE();
}

void HAL_TIM_PWM_MspInit(TIM_HandleTypeDef *h)
{
    if (h->Instance != TIM1) return;
    GPIO_InitTypeDef g = {0};
    __HAL_RCC_TIM1_CLK_ENABLE();
    __HAL_RCC_GPIOE_CLK_ENABLE();
    g.Pin       = GPIO_PIN_9;
    g.Mode      = GPIO_MODE_AF_PP;
    g.Pull      = GPIO_NOPULL;
    g.Speed     = GPIO_SPEED_FREQ_LOW;
    g.Alternate = GPIO_AF1_TIM1;
    HAL_GPIO_Init(GPIOE, &g);
}

void HAL_TIM_Base_MspInit(TIM_HandleTypeDef *h)
{
    if (h->Instance == TIM6) __HAL_RCC_TIM6_CLK_ENABLE();
}

/* ================================================================== IRQ handlers */
/* SysTick drives both the HAL 1 ms tick and, once started, the FreeRTOS scheduler tick. */
extern void xPortSysTickHandler(void);
void SysTick_Handler(void)
{
    HAL_IncTick();
    if (xTaskGetSchedulerState() != taskSCHEDULER_NOT_STARTED) xPortSysTickHandler();
}
void DMA1_Stream1_IRQHandler(void){ HAL_DMA_IRQHandler(&hdma_usart3_rx); }
void USART3_IRQHandler(void)      { HAL_UART_IRQHandler(&huart3); }

void Error_Handler(void)
{
    __disable_irq();
    for (;;) {
        /* Blink red LED (PB14) fast would go here; spin to make the fault obvious in a debugger. */
    }
}

#ifdef USE_FULL_ASSERT
void assert_failed(uint8_t *file, uint32_t line) { (void)file; (void)line; Error_Handler(); }
#endif
