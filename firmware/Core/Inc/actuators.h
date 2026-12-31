/**
 * @file    actuators.h
 * @brief   Light relay (PB0), fan relay (PB7) and SG90 servo (PE9 / TIM1_CH1).
 */
#ifndef ACTUATORS_H
#define ACTUATORS_H

#include "stm32f4xx_hal.h"
#include <stdint.h>
#include <stdbool.h>

#define LIGHT_PORT GPIOB
#define LIGHT_PIN  GPIO_PIN_0
#define FAN_PORT   GPIOB
#define FAN_PIN    GPIO_PIN_7

#define SERVO_MIN_US 1000u
#define SERVO_MAX_US 2000u

typedef struct {
    bool    light;
    bool    fan;
    uint8_t servo_deg;
} Actuator_State;

/** htim_servo must be TIM1 configured for 1 MHz tick, ARR = 19999 (50 Hz). */
void Actuators_Init(TIM_HandleTypeDef *htim_servo);
void Actuators_SetLight(bool on);
void Actuators_SetFan(bool on);
/** Clamp to 0..180 and map linearly onto 1000..2000 us. */
void Actuators_SetServo(int deg);
const Actuator_State *Actuators_GetState(void);

#endif /* ACTUATORS_H */
