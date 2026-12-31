/**
 * @file    actuators.c
 */
#include "actuators.h"

static TIM_HandleTypeDef *s_htim;
static Actuator_State s_state = { false, false, 90 };

void Actuators_Init(TIM_HandleTypeDef *htim_servo)
{
    s_htim = htim_servo;
    HAL_TIM_PWM_Start(s_htim, TIM_CHANNEL_1);   /* TIM1 is advanced: HAL_TIM_PWM_Start also sets MOE */
    Actuators_SetLight(false);
    Actuators_SetFan(false);
    Actuators_SetServo(90);
}

void Actuators_SetLight(bool on)
{
    HAL_GPIO_WritePin(LIGHT_PORT, LIGHT_PIN, on ? GPIO_PIN_SET : GPIO_PIN_RESET);
    s_state.light = on;
}

void Actuators_SetFan(bool on)
{
    HAL_GPIO_WritePin(FAN_PORT, FAN_PIN, on ? GPIO_PIN_SET : GPIO_PIN_RESET);
    s_state.fan = on;
}

void Actuators_SetServo(int deg)
{
    if (deg < 0)   deg = 0;
    if (deg > 180) deg = 180;
    uint32_t pulse = SERVO_MIN_US + ((uint32_t)deg * (SERVO_MAX_US - SERVO_MIN_US)) / 180u;
    __HAL_TIM_SET_COMPARE(s_htim, TIM_CHANNEL_1, pulse);
    s_state.servo_deg = (uint8_t)deg;
}

const Actuator_State *Actuators_GetState(void)
{
    return &s_state;
}
