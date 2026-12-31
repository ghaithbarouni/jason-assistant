cmake_minimum_required(VERSION 3.20)
set(CMAKE_TOOLCHAIN_FILE ${CMAKE_CURRENT_SOURCE_DIR}/cmake/arm-none-eabi.cmake)
project(jason_fw C ASM)

set(TOOLS ${CMAKE_CURRENT_SOURCE_DIR}/tools)
set(HAL   ${TOOLS}/stm32f4xx-hal-driver)
set(RTOS  ${TOOLS}/FreeRTOS-Kernel)

set(MCU_FLAGS -mcpu=cortex-m4 -mthumb -mfpu=fpv4-sp-d16 -mfloat-abi=hard)

add_executable(jason_fw.elf
  Core/Src/main.c
  Core/Src/dht11.c
  Core/Src/actuators.c
  Core/Src/json_protocol.c
  Core/Src/system_stm32f4xx.c
  Core/Startup/startup_stm32f439xx.s
  ${RTOS}/tasks.c
  ${RTOS}/queue.c
  ${RTOS}/list.c
  ${RTOS}/portable/GCC/ARM_CM4F/port.c
  ${RTOS}/portable/MemMang/heap_4.c
  ${HAL}/Src/stm32f4xx_hal.c
  ${HAL}/Src/stm32f4xx_hal_adc.c
  ${HAL}/Src/stm32f4xx_hal_adc_ex.c
  ${HAL}/Src/stm32f4xx_hal_cortex.c
  ${HAL}/Src/stm32f4xx_hal_dma.c
  ${HAL}/Src/stm32f4xx_hal_dma_ex.c
  ${HAL}/Src/stm32f4xx_hal_exti.c
  ${HAL}/Src/stm32f4xx_hal_flash.c
  ${HAL}/Src/stm32f4xx_hal_flash_ex.c
  ${HAL}/Src/stm32f4xx_hal_gpio.c
  ${HAL}/Src/stm32f4xx_hal_pwr.c
  ${HAL}/Src/stm32f4xx_hal_pwr_ex.c
  ${HAL}/Src/stm32f4xx_hal_rcc.c
  ${HAL}/Src/stm32f4xx_hal_rcc_ex.c
  ${HAL}/Src/stm32f4xx_hal_tim.c
  ${HAL}/Src/stm32f4xx_hal_tim_ex.c
  ${HAL}/Src/stm32f4xx_hal_uart.c
)

target_compile_definitions(jason_fw.elf PRIVATE STM32F439xx USE_HAL_DRIVER)
target_include_directories(jason_fw.elf PRIVATE
  Core/Inc
  ${HAL}/Inc
  ${RTOS}/include
  ${RTOS}/portable/GCC/ARM_CM4F
  ${TOOLS}/cmsis-device-f4/Include
  ${TOOLS}/CMSIS_5/CMSIS/Core/Include
)
target_compile_options(jason_fw.elf PRIVATE ${MCU_FLAGS} -Os -g3 -Wall -ffunction-sections -fdata-sections
  $<$<COMPILE_LANGUAGE:ASM>:-x assembler-with-cpp>)
target_link_options(jason_fw.elf PRIVATE ${MCU_FLAGS}
  -T${CMAKE_CURRENT_SOURCE_DIR}/STM32F439ZITx_FLASH.ld
  --specs=nano.specs --specs=nosys.specs
  -Wl,--gc-sections -Wl,-Map=jason_fw.map -Wl,--print-memory-usage -Wl,--no-warn-rwx-segments)

add_custom_command(TARGET jason_fw.elf POST_BUILD
  COMMAND ${CMAKE_OBJCOPY} -O binary jason_fw.elf jason_fw.bin
  COMMAND ${CMAKE_SIZE} jason_fw.elf)
