#ifndef MIN_LIBC_STDLIB_H
#define MIN_LIBC_STDLIB_H

#include <stddef.h>
#include <stdint.h>

#define EXIT_SUCCESS 0
#define EXIT_FAILURE 1

int abs(int j);
long labs(long j);

/* 裸机环境下不使用动态堆；声明仅用于满足基准源码头文件依赖 */
void *malloc(size_t size);
void *calloc(size_t nmemb, size_t size);
void *realloc(void *ptr, size_t size);
void free(void *ptr);
void abort(void);
void exit(int status);

#endif /* MIN_LIBC_STDLIB_H */
