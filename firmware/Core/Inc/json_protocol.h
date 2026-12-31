/**
 * @file    json_protocol.h
 * @brief   Zero-malloc, newline-delimited JSON protocol between STM32 and host.
 *
 * Host -> MCU (one object per line):
 *   {"cmd":"set","light":1,"fan":0,"servo":90}   any subset of keys
 *   {"cmd":"get"}                                 request immediate telemetry
 *   {"cmd":"ping"}
 *
 * MCU -> Host:
 *   {"type":"telemetry","t":23.0,"h":45,"gas":812,"ldr":2011,"light":1,"fan":0,"servo":90,"dht_ok":1,"ms":123456}
 *   {"type":"ack","cmd":"set","ok":1}
 *   {"type":"error","msg":"..."}
 */
#ifndef JSON_PROTOCOL_H
#define JSON_PROTOCOL_H

#include <stdint.h>
#include <stddef.h>
#include <stdbool.h>

#define JSON_MAX_LINE 128

typedef enum {
    JCMD_UNKNOWN = 0,
    JCMD_SET,
    JCMD_GET,
    JCMD_PING
} JsonCmdType;

typedef struct {
    JsonCmdType type;
    bool has_light; bool light;
    bool has_fan;   bool fan;
    bool has_servo; int  servo;
} JsonCommand;

typedef struct {
    float    temp_c;
    uint8_t  humidity;
    uint16_t gas_raw;
    uint16_t ldr_raw;
    bool     light;
    bool     fan;
    uint8_t  servo;
    bool     dht_ok;
    uint8_t  dht_err;    /* 0 ok, 1 no response, 2 timeout, 3 checksum */
    uint32_t uptime_ms;
} JsonTelemetry;

/** Parse one NUL-terminated line. Returns true if it is a syntactically valid object with a known cmd. */
bool JSON_ParseCommand(const char *line, JsonCommand *out);

/** Serialize helpers. Return number of bytes written (excluding NUL), 0 on overflow. Output ends with '\n'. */
size_t JSON_SerializeTelemetry(const JsonTelemetry *t, char *buf, size_t len);
size_t JSON_SerializeAck(const char *cmd, bool ok, char *buf, size_t len);
size_t JSON_SerializeError(const char *msg, char *buf, size_t len);

#endif /* JSON_PROTOCOL_H */
