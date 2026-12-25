#ifndef MIN_LIBC_STDIO_H
#define MIN_LIBC_STDIO_H

#include <stddef.h>
#include <stdarg.h>

typedef struct _MIN_FILE FILE;
#define EOF (-1)

int printf(const char *fmt, ...);
int sprintf(char *str, const char *fmt, ...);
int snprintf(char *str, size_t size, const char *fmt, ...);
int puts(const char *s);
int putchar(int c);

#endif /* MIN_LIBC_STDIO_H */
