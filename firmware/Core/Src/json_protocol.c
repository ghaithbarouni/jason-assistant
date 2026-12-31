/**
 * @file    json_protocol.c
 * @brief   Minimal flat-object JSON parser/serializer. No malloc, no recursion.
 *
 * Supports a single flat object of string / integer / boolean / null values,
 * which is all the protocol needs. Nested values are rejected.
 */
#include "json_protocol.h"
#include <string.h>
#include <stdio.h>

typedef struct { const char *p; } Cursor;

static void skip_ws(Cursor *c)
{
    while (*c->p == ' ' || *c->p == '\t' || *c->p == '\r' || *c->p == '\n') c->p++;
}

/* Parse a JSON string into dst (truncating safely). */
static bool parse_string(Cursor *c, char *dst, size_t dst_len)
{
    if (*c->p != '"') return false;
    c->p++;
    size_t n = 0;
    while (*c->p && *c->p != '"') {
        char ch = *c->p++;
        if (ch == '\\') {
            ch = *c->p++;
            if (ch == '\0') return false;
            if (ch == 'n') ch = '\n'; else if (ch == 't') ch = '\t';
        }
        if (n + 1 < dst_len) dst[n++] = ch;
    }
    if (*c->p != '"') return false;
    c->p++;
    if (dst_len) dst[n] = '\0';
    return true;
}

typedef enum { V_NONE, V_INT, V_BOOL, V_STR, V_NULL } VType;
typedef struct { VType t; long i; char s[16]; } Value;

static bool parse_value(Cursor *c, Value *v)
{
    skip_ws(c);
    if (*c->p == '"') { v->t = V_STR; return parse_string(c, v->s, sizeof v->s); }
    if (strncmp(c->p, "true", 4) == 0)  { v->t = V_BOOL; v->i = 1; c->p += 4; return true; }
    if (strncmp(c->p, "false", 5) == 0) { v->t = V_BOOL; v->i = 0; c->p += 5; return true; }
    if (strncmp(c->p, "null", 4) == 0)  { v->t = V_NULL; c->p += 4; return true; }
    if (*c->p == '-' || (*c->p >= '0' && *c->p <= '9')) {
        int sign = 1; long acc = 0; int digits = 0;
        if (*c->p == '-') { sign = -1; c->p++; }
        while (*c->p >= '0' && *c->p <= '9') {
            if (acc < 100000) acc = acc * 10 + (*c->p - '0');
            c->p++; digits++;
        }
        if (*c->p == '.') {               /* accept and truncate fractional part */
            c->p++;
            while (*c->p >= '0' && *c->p <= '9') c->p++;
        }
        if (!digits) return false;
        v->t = V_INT; v->i = sign * acc;
        return true;
    }
    return false;   /* objects/arrays not supported */
}

bool JSON_ParseCommand(const char *line, JsonCommand *out)
{
    memset(out, 0, sizeof *out);
    Cursor c = { line };
    skip_ws(&c);
    if (*c.p != '{') return false;
    c.p++;

    for (;;) {
        skip_ws(&c);
        if (*c.p == '}') { c.p++; break; }

        char key[12];
        if (!parse_string(&c, key, sizeof key)) return false;
        skip_ws(&c);
        if (*c.p != ':') return false;
        c.p++;
        Value v = { V_NONE, 0, {0} };
        if (!parse_value(&c, &v)) return false;

        if (strcmp(key, "cmd") == 0 && v.t == V_STR) {
            if      (strcmp(v.s, "set")  == 0) out->type = JCMD_SET;
            else if (strcmp(v.s, "get")  == 0) out->type = JCMD_GET;
            else if (strcmp(v.s, "ping") == 0) out->type = JCMD_PING;
        } else if (strcmp(key, "light") == 0 && (v.t == V_INT || v.t == V_BOOL)) {
            out->has_light = true; out->light = v.i != 0;
        } else if (strcmp(key, "fan") == 0 && (v.t == V_INT || v.t == V_BOOL)) {
            out->has_fan = true; out->fan = v.i != 0;
        } else if (strcmp(key, "servo") == 0 && v.t == V_INT) {
            out->has_servo = true; out->servo = (int)v.i;
        } /* unknown keys are ignored for forward compatibility */

        skip_ws(&c);
        if (*c.p == ',') { c.p++; continue; }
        if (*c.p == '}') { c.p++; break; }
        return false;
    }
    return out->type != JCMD_UNKNOWN;
}

static size_t finish(int n, size_t len)
{
    return (n > 0 && (size_t)n < len) ? (size_t)n : 0;
}

size_t JSON_SerializeTelemetry(const JsonTelemetry *t, char *buf, size_t len)
{
    /* Avoid %f (needs -u _printf_float); print temperature as fixed-point. */
    int t10 = (int)(t->temp_c * 10.0f);
    int n = snprintf(buf, len,
        "{\"type\":\"telemetry\",\"t\":%d.%d,\"h\":%u,\"gas\":%u,\"ldr\":%u,"
        "\"light\":%u,\"fan\":%u,\"servo\":%u,\"dht_ok\":%u,\"dht_err\":%u,\"ms\":%lu}\n",
        t10 / 10, (t10 < 0 ? -t10 : t10) % 10, t->humidity, t->gas_raw, t->ldr_raw,
        t->light, t->fan, t->servo, t->dht_ok, t->dht_err, (unsigned long)t->uptime_ms);
    return finish(n, len);
}

size_t JSON_SerializeAck(const char *cmd, bool ok, char *buf, size_t len)
{
    int n = snprintf(buf, len, "{\"type\":\"ack\",\"cmd\":\"%s\",\"ok\":%u}\n", cmd, ok ? 1u : 0u);
    return finish(n, len);
}

size_t JSON_SerializeError(const char *msg, char *buf, size_t len)
{
    int n = snprintf(buf, len, "{\"type\":\"error\",\"msg\":\"%s\"}\n", msg);
    return finish(n, len);
}
